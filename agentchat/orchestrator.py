"""The hub: one room, one task queue, and the rules for how agents cooperate."""

from __future__ import annotations

import json
import logging
import platform
import re
import secrets
import socket
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import config as config_mod
from .agents import (Agent, AgentError, AgentRequest, AgentResult, Cancelled,
                     RunContext, build_agents)
from .agents.cli_agents import ask_command
from .events import EventBus
from .router import Plan, Router, Step
from .store import Store
from .tools import ToolBox

log = logging.getLogger("agentchat")
IS_MAC = platform.system() == "Darwin"

AUTONOMY_TEXT = {
    "full": "The user has authorized the team to act on this Mac, its files and "
            "its browsers without asking first. Do the work; do not stop to ask "
            "permission for ordinary steps.",
    "unrestricted": "The user has authorized the team to act on this Mac, its "
                    "files and its browsers without asking first. Nothing pauses "
                    "for approval, so take particular care with anything that "
                    "cannot be undone.",
    "guarded": "Ordinary actions run straight away. Risky ones (deleting, "
               "sending, changing system settings) pause until the user "
               "approves; if they decline, do not look for another route to "
               "the same result.",
    "ask": "Every action that changes something pauses until the user approves it.",
    "readonly": "You may look at anything on this Mac but must not change anything.",
}


class TaskFailed(Exception):
    pass


class Breaker:
    """Rests an agent after repeated failures so the team routes around it."""

    def __init__(self, threshold: int, cooldown: float):
        self.threshold, self.cooldown = threshold, cooldown
        self.failures = 0
        self.opened_at = 0.0
        self.last_error = ""
        self._lock = threading.Lock()

    def allow(self, peek: bool = False) -> bool:
        with self._lock:
            if self.failures < self.threshold:
                return True
            return time.monotonic() - self.opened_at >= self.cooldown

    def success(self) -> None:
        with self._lock:
            self.failures = 0
            self.last_error = ""

    def failure(self, error: str = "") -> None:
        with self._lock:
            self.failures += 1
            self.last_error = error
            if self.failures >= self.threshold:
                self.opened_at = time.monotonic()

    def resting_for(self) -> int:
        with self._lock:
            if self.failures < self.threshold:
                return 0
            return max(0, int(self.cooldown - (time.monotonic() - self.opened_at)))


@dataclass
class TaskRun:
    cancel: threading.Event = field(default_factory=threading.Event)
    calls: int = 0
    actions: int = 0
    used: list = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)


@dataclass
class CallResult:
    text: str
    agent: str
    actions: int = 0
    meta: dict = field(default_factory=dict)


@dataclass
class StepOutcome:
    step: Step
    agent: str
    text: str
    ok: bool = True
    actions: int = 0


class Hub:
    def __init__(self, cfg: dict, agents: dict[str, Agent] | None = None,
                 demo: bool = False, store_path: str | None = None):
        self.cfg = cfg
        self.demo = demo
        self.home = config_mod.home_dir(cfg)
        self.store = Store(store_path or self.home / "hub.db")
        self.store.interrupt_stale()
        self.bus = EventBus()
        self.agents = agents if agents is not None else build_agents(cfg, demo)
        self.workdir = cfg["workdir"]
        self.url = f"http://{cfg['host']}:{cfg['port']}"
        self.gui_lock = threading.Lock()
        rel = cfg["reliability"]
        self.breakers = {name: Breaker(rel["breaker_failures"], rel["breaker_cooldown_s"])
                         for name in self.agents}
        self.toolbox = ToolBox(self)
        self.router = Router(self)
        self._runs: dict[str, TaskRun] = {}
        self._prompt_events: dict[str, threading.Event] = {}
        self._task_tokens: dict[str, tuple[str, str, int]] = {}
        self._busy: dict[str, int] = {name: 0 for name in self.agents}
        self._lock = threading.Lock()
        self._pool = ThreadPoolExecutor(
            max_workers=cfg["limits"]["max_parallel_tasks"],
            thread_name_prefix="task")
        self._load_runtime_settings()

    # ------------------------------------------------- runtime settings
    @property
    def autonomy(self) -> str:
        return self.cfg["autonomy"]

    def _settings_path(self) -> Path:
        return self.home / "settings.json"

    def _load_runtime_settings(self) -> None:
        """Choices made in the web page outlive a restart."""
        path = self._settings_path()
        if not path.exists() or self.store.path == ":memory:":
            return
        try:
            saved = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            return
        self.update_settings(saved, persist=False)

    def update_settings(self, changes: dict, persist: bool = True) -> dict:
        allowed = {"autonomy": config_mod.AUTONOMY_LEVELS,
                   "review": ("auto", "always", "never"),
                   "planning": ("auto", "always", "never")}
        for key, value in changes.items():
            if key in allowed and value in allowed[key]:
                self.cfg[key] = value
        current = {key: self.cfg[key] for key in allowed}
        if persist and self.store.path != ":memory:":
            try:
                self._settings_path().write_text(json.dumps(current, indent=2))
            except OSError as exc:
                log.warning("could not save settings: %s", exc)
        self.bus.publish({"type": "settings", "settings": current})
        return current

    # ------------------------------------------------------------- room
    def label(self, name: str) -> str:
        if name in self.agents:
            return self.agents[name].label
        return {"user": "You", "coordinator": "Coordinator"}.get(name, name)

    def post(self, *, sender: str, kind: str, text: str, task_id: str | None = None,
             recipient: str | None = None, meta: dict | None = None) -> dict:
        message = self.store.add_message(sender=sender, kind=kind, text=text,
                                         task_id=task_id, recipient=recipient,
                                         meta=meta)
        self.bus.publish({"type": "message", "message": message})
        return message

    def _set_task(self, task_id: str, **fields: Any) -> dict:
        task = self.store.update_task(task_id, **fields)
        self.bus.publish({"type": "task", "task": task})
        return task

    def _mark_busy(self, name: str, delta: int) -> None:
        with self._lock:
            self._busy[name] = max(0, self._busy.get(name, 0) + delta)
            busy = self._busy[name]
        self.bus.publish({"type": "agent", "name": name, "busy": busy})

    def history_block(self) -> str:
        """Earlier requests and their answers, so follow-ups make sense."""
        limits = self.cfg["limits"]
        tasks = [t for t in self.store.list_tasks(limits["history_messages"])
                 if t["status"] == "done" and t["result"]]
        if not tasks:
            return ""
        budget = limits["history_chars"]
        lines: list[str] = []
        dropped = False
        for task in tasks:                       # newest first
            entry = f"User: {task['prompt']}\n{self.label(task['lead'] or 'team')}: {task['result']}"
            if len(entry) > budget:
                if not lines:
                    entry = entry[:budget] + " [... cut]"
                else:
                    dropped = True
                    break
            lines.append(entry)
            budget -= len(entry)
        if len(lines) < len(tasks):
            dropped = True
        head = "## Earlier in this room (oldest first"
        head += "; older exchanges are not shown)\n" if dropped else ")\n"
        return head + "\n\n".join(reversed(lines)) + "\n\n"

    # ------------------------------------------------------------ tasks
    def submit(self, text: str) -> dict:
        text = text.strip()
        if not text:
            raise ValueError("empty message")
        task = self.store.create_task(text)
        with self._lock:
            self._runs[task["id"]] = TaskRun()
        self.post(sender="user", kind="user", text=text, task_id=task["id"])
        self.bus.publish({"type": "task", "task": task})
        self._pool.submit(self._run_task, task["id"])
        return task

    def cancel(self, task_id: str) -> bool:
        run = self._runs.get(task_id)
        if run is None:
            return False
        run.cancel.set()
        return True

    def wait(self, task_id: str, timeout: float = 600) -> dict:
        """Block until the task is finished (used by tests and `agentchat send`)."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            task = self.store.get_task(task_id)
            if task and task["status"] in ("done", "failed", "cancelled", "interrupted"):
                return task
            time.sleep(0.05)
        raise TimeoutError(f"task {task_id} still running after {timeout}s")

    def _run_task(self, task_id: str) -> None:
        run = self._runs[task_id]
        task = self.store.get_task(task_id)
        try:
            self._set_task(task_id, status="planning")
            plan = self.router.plan(task["prompt"], task_id)
            if run.cancel.is_set():
                raise Cancelled()
            self.post(sender="coordinator", kind="plan", task_id=task_id,
                      text=self._describe_plan(plan), meta={"plan": plan.to_dict()})
            self._set_task(task_id, status="running", lead=plan.steps[0].agent)
            outcomes = self._execute_plan(task, plan)
            final, final_agent = self._finalize(task, plan, outcomes)
            final, review = self._review(task, plan, final, final_agent)
            self._set_task(task_id, status="done", result=final, lead=final_agent,
                           meta={"plan": plan.to_dict(), "agents": list(run.used),
                                 "review": review, "agent_calls": run.calls})
            self._notify("Finished", task["prompt"][:120])
        except Cancelled:
            self.post(sender="coordinator", kind="system", task_id=task_id,
                      text="Stopped at your request.")
            self._set_task(task_id, status="cancelled")
        except (TaskFailed, AgentError) as exc:
            text = str(exc)
            hint = getattr(exc, "hint", "")
            if hint:
                text += f" To fix: {hint}."
            self.post(sender="coordinator", kind="system", task_id=task_id,
                      text=f"This could not be completed. {text}", meta={"error": True})
            self._set_task(task_id, status="failed", error=text)
        except Exception as exc:                       # a bug in the hub itself
            log.exception("task %s crashed", task_id)
            self.post(sender="coordinator", kind="system", task_id=task_id,
                      text=f"The hub hit an internal error: {type(exc).__name__}: "
                           f"{exc}. Details are in {self.home / 'hub.log'}.",
                      meta={"error": True})
            self._set_task(task_id, status="failed", error=f"internal error: {exc}")
        finally:
            with self._lock:
                self._runs.pop(task_id, None)
                for token in [t for t, rec in self._task_tokens.items()
                              if rec[0] == task_id]:
                    del self._task_tokens[token]

    def _describe_plan(self, plan: Plan) -> str:
        if len(plan.steps) == 1:
            line = f"{self.label(plan.steps[0].agent)} takes this."
            return f"{line} {plan.summary}".strip() if plan.source != "scorer" \
                else f"{line} ({plan.summary}.)"
        lines = [plan.summary or "Plan:"]
        for step in plan.steps:
            after = f" (after {', '.join(step.needs)})" if step.needs else ""
            task = step.task if len(step.task) <= 200 else step.task[:200] + "..."
            lines.append(f"{step.id}. {self.label(step.agent)}{after}: {task}")
        return "\n".join(lines)

    # ---------------------------------------------------- plan execution
    def _execute_plan(self, task: dict, plan: Plan) -> dict[str, StepOutcome]:
        outcomes: dict[str, StepOutcome] = {}
        remaining = list(plan.steps)
        failure: Exception | None = None
        workers = self.cfg["limits"]["max_parallel_steps"]
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="step") as pool:
            while remaining and failure is None:
                ready = [s for s in remaining if all(n in outcomes for n in s.needs)]
                if not ready:
                    raise TaskFailed("the plan's steps wait on each other")
                futures = {pool.submit(self._run_step, task, plan, s, dict(outcomes)): s
                           for s in ready}
                for future in as_completed(futures):
                    step = futures[future]
                    remaining.remove(step)
                    try:
                        outcomes[step.id] = future.result()
                    except Cancelled as exc:
                        failure = exc
                    except (TaskFailed, AgentError) as exc:
                        if step.optional:
                            outcomes[step.id] = StepOutcome(
                                step, step.agent, f"(could not do this: {exc})", ok=False)
                        elif failure is None:
                            failure = exc
        if failure is not None:
            raise failure
        if not any(o.ok for o in outcomes.values()):
            raise TaskFailed("none of the agents could do this")
        return outcomes

    def _run_step(self, task: dict, plan: Plan, step: Step,
                  done: dict[str, StepOutcome]) -> StepOutcome:
        task_id = task["id"]
        multi = len(plan.steps) > 1
        if multi or plan.source != "scorer":
            self.post(sender="coordinator", recipient=step.agent, kind="assign",
                      task_id=task_id, text=step.task, meta={"step": step.id})
        context = ""
        if step.needs:
            blocks = [f"### {n}, by {self.label(done[n].agent)}\n{done[n].text}"
                      for n in step.needs]
            context = "## Results from the steps before yours\n" + "\n\n".join(blocks)
        result = self.call_agent(step.agent, instruction=step.task, task_id=task_id,
                                 mode="work", context=context, fallback=step.fallback)
        self.post(sender=result.agent, kind="reply", task_id=task_id, text=result.text,
                  meta={"step": step.id, **result.meta})
        return StepOutcome(step, result.agent, result.text, actions=result.actions)

    def _finalize(self, task: dict, plan: Plan,
                  outcomes: dict[str, StepOutcome]) -> tuple[str, str]:
        good = [o for o in outcomes.values() if o.ok]
        if len(outcomes) == 1 or len(good) == 1 and plan.source == "direct":
            return good[0].text, good[0].agent
        if plan.source == "planner":
            needed = {n for s in plan.steps for n in s.needs}
            sinks = [s for s in plan.steps if s.id not in needed]
            if len(sinks) == 1 and self._reaches_all(plan, sinks[0]) \
                    and outcomes[sinks[0].id].ok:
                return outcomes[sinks[0].id].text, outcomes[sinks[0].id].agent
        blocks = "\n\n".join(f"### {self.label(o.agent)} ({o.step.id})\n{o.text}"
                             for o in outcomes.values())
        prompt = (f"## What the user asked\n{task['prompt']}\n\n"
                  f"## What each agent reported\n{blocks}\n\n"
                  "## Your job\nWrite the one answer the user should read. Combine "
                  "the reports, and where agents disagree say so and which you "
                  "trust and why. Do not claim work that the reports do not show "
                  "was done, and say plainly if a part failed.")
        merger = plan.planner if plan.planner and self.router.usable(plan.planner) \
            else self.router.planner_agent() or good[0].agent
        try:
            merged = self.call_agent(merger, instruction=prompt, task_id=task["id"],
                                     mode="plan", fallback=True, raw_prompt=True,
                                     quiet=True)
        except (TaskFailed, AgentError):
            return blocks, good[0].agent
        self.post(sender=merged.agent, kind="reply", task_id=task["id"],
                  text=merged.text, meta={"merged": True})
        return merged.text, merged.agent

    @staticmethod
    def _reaches_all(plan: Plan, sink: Step) -> bool:
        by_id = {s.id: s for s in plan.steps}
        seen: set[str] = set()
        stack = [sink.id]
        while stack:
            current = stack.pop()
            if current in seen:
                continue
            seen.add(current)
            stack.extend(by_id[current].needs)
        return len(seen) == len(plan.steps)

    # ------------------------------------------------------------ review
    def _review(self, task: dict, plan: Plan, final: str,
                final_agent: str) -> tuple[str, dict | None]:
        run = self._runs[task["id"]]
        mode = self.cfg["review"]
        wanted = plan.review if plan.review is not None else run.actions > 0
        if mode == "never" or (mode == "auto" and not wanted):
            return final, None
        reviewer = plan.reviewer if plan.reviewer and plan.reviewer not in run.used \
            and self.router.usable(plan.reviewer) else \
            self.router.reviewer_for(list(run.used), lead=final_agent)
        if reviewer is None:
            return final, None
        task_id = task["id"]
        record: dict = {"by": reviewer, "verdict": None, "rounds": 0}
        for round_no in range(self.cfg["max_review_rounds"] + 1):
            self._set_task(task_id, status="reviewing")
            ask = (f"## What the user asked\n{task['prompt']}\n\n"
                   f"## What was done\n{self.label(final_agent)} reported:\n\n{final}\n\n"
                   "## Your job\nCheck this against what the user asked. Where you "
                   "can, look at the real files or state instead of trusting the "
                   "report; you may look but not change anything. Make the first "
                   "line of your reply `VERDICT: APPROVE` if it does what was "
                   "asked, or `VERDICT: REVISE` if something is wrong or missing. "
                   "Then say briefly what you checked and, for REVISE, exactly "
                   "what has to be fixed.")
            try:
                checked = self.call_agent(reviewer, instruction=ask, task_id=task_id,
                                          mode="review", fallback=False,
                                          raw_prompt=True, quiet=True)
            except (TaskFailed, AgentError) as exc:
                self.post(sender="coordinator", kind="system", task_id=task_id,
                          text=f"The review by {self.label(reviewer)} did not "
                               f"happen ({exc}); the work stands unreviewed.")
                record["verdict"] = record["verdict"] or "not reviewed"
                return final, record
            match = re.search(r"VERDICT:\s*(APPROVE|REVISE)", checked.text, re.I)
            verdict = match.group(1).lower() if match else "approve"
            record.update(verdict=verdict, rounds=round_no + 1)
            self.post(sender=reviewer, recipient=final_agent, kind="review",
                      task_id=task_id, text=checked.text, meta={"verdict": verdict})
            if verdict == "approve" or round_no >= self.cfg["max_review_rounds"]:
                return final, record
            self._set_task(task_id, status="running")
            fix = (f"{self.label(reviewer)} reviewed your work and asked for "
                   f"changes:\n\n{checked.text}\n\nMake the fixes that are "
                   "right, say so if you disagree with any, and report what "
                   "changed.")
            context = f"## Your earlier report\n{final}"
            revised = self.call_agent(final_agent, instruction=fix, task_id=task_id,
                                      mode="work", context=context, fallback=False)
            self.post(sender=revised.agent, kind="reply", task_id=task_id,
                      text=revised.text, meta={"revision": round_no + 1})
            final = revised.text
        return final, record

    # ------------------------------------------------------ agent calls
    def effective_autonomy(self, agent: Agent, mode: str) -> str:
        if mode in ("plan", "review"):
            return "readonly"
        return agent.cfg.get("autonomy") or self.autonomy

    def system_prompt(self, agent: Agent, ctx: RunContext) -> str:
        team = []
        for name, other in self.agents.items():
            if name == agent.name or not self.router.usable(name):
                continue
            note = " Needs the user to confirm when it finishes." if other.needs_human else ""
            team.append(f"- {name} ({other.label}): {other.strengths}{note}")
        roster = "\n".join(team) or "- (no teammates are available right now)"
        lines = [
            f"You are {agent.label} (\"{agent.name}\"), one of a team of AI agents "
            f"working for the same person on their Mac ({socket.gethostname()}). "
            "Everyone shares one chat room. The user gives direction; a "
            "coordinator hands each piece of work to the agent best suited to "
            "it, and agents can message each other directly.",
            "",
            "Your teammates right now:",
            roster,
            "",
        ]
        if ctx.mode == "plan":
            lines.append("In this turn you are only asked to think and answer. "
                         "You have no tools and nothing should be changed.")
        elif ctx.mode == "review":
            lines.append("In this turn you are reviewing a teammate's work. You "
                         "may look at anything but must not change anything.")
        else:
            can_ask = ctx.depth < self.cfg["limits"]["max_depth"] and team
            if agent.uses_hub_tools:
                how = "call the ask_agent tool with their name and your message"
            else:
                how = (f"run `{ask_command()} ask <name> \"<message>\"` in your "
                       "shell; it prints their reply and can take a few minutes, "
                       "so give the command a long timeout")
            lines += [
                "Working with the team:",
                "- Do your assignment yourself when it is within your strengths.",
            ]
            if can_ask:
                lines.append(
                    "- When part of it clearly suits a teammate better, or you "
                    f"want a check on something that matters, message them: {how}. "
                    "They see only what you send, so include what they need.")
            for pref in self.cfg.get("preferences") or []:
                lines.append(f"- The user's standing preference: {pref}")
            lines.append("- " + AUTONOMY_TEXT[ctx.autonomy])
            if agent.uses_hub_tools and ctx.autonomy == "full":
                lines.append("- A very small set of destructive commands (erasing "
                             "a disk, deleting a whole home or system folder, "
                             "shutting down) still pauses for the user.")
            lines.append(
                "- When you finish, report plainly: what you did, what you "
                "found, and anything left undone or uncertain. Only say "
                "something happened if you saw it happen. Your report is read "
                "by the user and by teammates who did not watch you work.")
        return "\n".join(lines)

    def _build_prompt(self, task: dict | None, instruction: str, context: str,
                      asked_by: str | None) -> str:
        parts = [self.history_block()]
        request = task["prompt"] if task else ""
        if request:
            parts.append(f"## What the user asked\n{request}\n")
        if context:
            parts.append(context + "\n")
        if asked_by:
            parts.append(f"## Message for you from {self.label(asked_by)}\n{instruction}")
        elif request and instruction.strip() in (request.strip(),
                                                 self.router.parse_mentions(request)[2]):
            parts.append("## Your assignment\nHandle the user's request above.")
        else:
            parts.append(f"## Your assignment\n{instruction}")
        return "\n".join(p for p in parts if p)

    def call_agent(self, name: str, *, instruction: str, task_id: str,
                   mode: str = "work", depth: int = 0, context: str = "",
                   fallback: bool = True, raw_prompt: bool = False,
                   quiet: bool = False, asked_by: str | None = None) -> CallResult:
        """Run one agent turn, retrying and handing over to another agent on failure."""
        weights = self.router.skill_weights(instruction if not raw_prompt else
                                            (self.store.get_task(task_id) or {}).get("prompt", ""))
        if mode == "review":
            weights = {"review": 1.0}
        elif mode == "plan":
            weights = {"planning": 1.0, "writing": 0.5}
        tried: list[str] = []
        current: str | None = name
        last: AgentError | None = None
        max_fallbacks = self.cfg["reliability"]["max_fallbacks"] if fallback else 0
        while current is not None:
            tried.append(current)
            try:
                return self._invoke(current, instruction=instruction, task_id=task_id,
                                    mode=mode, depth=depth, context=context,
                                    raw_prompt=raw_prompt, asked_by=asked_by)
            except AgentError as exc:
                last = exc
                log.warning("agent %s failed: %s", current, exc)
                if len(tried) > max_fallbacks:
                    break
                options = self.router.alternatives(weights, tried, mode)
                nxt = options[0] if options else None
                if not quiet:
                    hint = f" To fix: {exc.hint}." if exc.hint else ""
                    handover = (f" Handing this to {self.label(nxt)}."
                                if nxt else "")
                    self.post(sender="coordinator", kind="system", task_id=task_id,
                              text=f"{self.label(current)} could not do this: "
                                   f"{exc}.{hint}{handover}")
                current = nxt
        assert last is not None
        if len(tried) > 1:
            raise TaskFailed(f"{', '.join(self.label(t) for t in tried)} all "
                             f"failed; the last error was: {last}")
        raise last

    def _invoke(self, name: str, *, instruction: str, task_id: str, mode: str,
                depth: int, context: str, raw_prompt: bool,
                asked_by: str | None) -> CallResult:
        agent = self.agents.get(name)
        if agent is None:
            raise AgentError(f"there is no agent named {name!r}")
        ok, reason = agent.available()
        if not ok:
            raise AgentError(f"not set up ({reason})", blame=False)
        breaker = self.breakers[name]
        if not breaker.allow():
            raise AgentError(f"resting for {breaker.resting_for()}s after repeated "
                             f"failures (last: {breaker.last_error})", blame=False)
        run = self._runs.get(task_id)
        if run is None:
            raise AgentError("that task is no longer running", blame=False)
        limits = self.cfg["limits"]
        with run.lock:
            if run.calls >= limits["max_agent_calls_per_task"]:
                raise AgentError(f"this task has used its limit of "
                                 f"{limits['max_agent_calls_per_task']} agent calls",
                                 blame=False)
            run.calls += 1
            if name not in run.used and mode == "work":
                run.used.append(name)
        ctx = RunContext(hub=self, task_id=task_id, agent=name,
                         autonomy=self.effective_autonomy(agent, mode),
                         cancel=run.cancel, depth=depth, mode=mode,
                         deadline=time.monotonic() + limits["step_timeout_s"])
        ctx.check()
        if ctx.autonomy == "ask" and agent.acts_directly and mode == "work":
            status, _ = self.request_prompt(
                kind="approval", task_id=task_id, agent=name,
                title=f"Let {agent.label} start working?",
                detail=f"{agent.label} uses its own tools, so the hub cannot ask "
                       f"about each action. Its assignment:\n\n{instruction}",
                cancel=run.cancel)
            if status != "approved":
                raise AgentError("you did not approve it starting", blame=False)
        task = self.store.get_task(task_id)
        prompt = instruction if raw_prompt else \
            self._build_prompt(task, instruction, context, asked_by)
        request = AgentRequest(system=self.system_prompt(agent, ctx), prompt=prompt,
                               ctx=ctx, instruction=instruction)
        rel = self.cfg["reliability"]
        attempts = 1 + rel["retries"]
        for attempt in range(attempts):
            self._mark_busy(name, +1)
            try:
                result: AgentResult = agent.run(request)
                breaker.success()
                with run.lock:
                    run.actions += ctx.actions
                return CallResult(result.text, name, ctx.actions, result.meta)
            except Cancelled:
                raise
            except AgentError as exc:
                if exc.blame:
                    breaker.failure(str(exc))
                if exc.transient and attempt + 1 < attempts:
                    wait = rel["retry_backoff_s"] * (2 ** attempt)
                    if run.cancel.wait(wait):
                        raise Cancelled() from exc
                    continue
                raise
            except Exception as exc:
                log.exception("agent %s crashed", name)
                breaker.failure(str(exc))
                raise AgentError(f"unexpected {type(exc).__name__}: {exc}") from exc
            finally:
                self._mark_busy(name, -1)
        raise AgentError("retries exhausted")       # not reached

    def ask(self, *, caller: str, target: str, message: str, task_id: str,
            depth: int) -> str:
        """One agent messages another and waits for the reply."""
        name = self.router.resolve_name(target)
        team = ", ".join(n for n in self.agents if n != caller and self.router.usable(n))
        if name is None:
            raise ValueError(f"There is no agent named {target!r}. Available: {team}.")
        if name == caller:
            raise ValueError("You cannot message yourself.")
        if depth + 1 > self.cfg["limits"]["max_depth"]:
            raise ValueError("This conversation is already as deep as allowed; "
                             "finish the work yourself and report.")
        if task_id not in self._runs:
            raise ValueError("That task is no longer running.")
        if not message.strip():
            raise ValueError("The message is empty.")
        self.post(sender=caller, recipient=name, kind="ask", task_id=task_id,
                  text=message)
        try:
            result = self.call_agent(name, instruction=message, task_id=task_id,
                                     mode="work", depth=depth + 1, fallback=False,
                                     quiet=True, asked_by=caller)
        except (AgentError, TaskFailed) as exc:
            self.post(sender="coordinator", kind="system", task_id=task_id,
                      text=f"{self.label(name)} could not answer "
                           f"{self.label(caller)}: {exc}")
            raise ValueError(f"{self.label(name)} could not answer: {exc}. "
                             f"Others available: {team}.") from exc
        self.post(sender=name, recipient=caller, kind="reply", task_id=task_id,
                  text=result.text)
        return result.text

    # ------------------------------------------------------ task tokens
    def issue_task_token(self, task_id: str, agent: str, depth: int) -> str:
        token = "tt_" + secrets.token_urlsafe(24)
        with self._lock:
            self._task_tokens[token] = (task_id, agent, depth)
        return token

    def task_token(self, token: str) -> tuple[str, str, int] | None:
        with self._lock:
            return self._task_tokens.get(token)

    # ---------------------------------------------------------- prompts
    def request_prompt(self, *, kind: str, task_id: str | None, agent: str,
                       title: str, detail: str, timeout: float | None = None,
                       cancel: threading.Event | None = None) -> tuple[str, str]:
        """Ask the user something and wait. Returns (status, their note).

        status: approved | denied | expired"""
        prompt = self.store.create_prompt(task_id=task_id, agent=agent, kind=kind,
                                          title=title, detail=detail)
        event = threading.Event()
        with self._lock:
            self._prompt_events[prompt["id"]] = event
        self.bus.publish({"type": "prompt", "prompt": prompt})
        self._notify("Needs you", title)
        deadline = time.monotonic() + (timeout or self.cfg["limits"]["approval_timeout_s"])
        try:
            while not event.wait(0.25):
                if (cancel is not None and cancel.is_set()) or time.monotonic() > deadline:
                    self.store.resolve_prompt(prompt["id"], "expired")
                    break
        finally:
            with self._lock:
                self._prompt_events.pop(prompt["id"], None)
        final = self.store.get_prompt(prompt["id"])
        self.bus.publish({"type": "prompt", "prompt": final})
        return final["status"], final["answer"] or ""

    def resolve_prompt(self, prompt_id: str, decision: str, answer: str = "") -> dict | None:
        if decision not in ("approved", "denied"):
            raise ValueError("decision must be approved or denied")
        prompt = self.store.resolve_prompt(prompt_id, decision, answer)
        event = self._prompt_events.get(prompt_id)
        if event:
            event.set()
        return prompt

    def _notify(self, title: str, text: str) -> None:
        if not IS_MAC or not self.cfg.get("notifications", True) or self.demo:
            return
        safe = text.replace("\\", " ").replace('"', "'").replace("\n", " ")[:180]
        try:
            subprocess.Popen(
                ["osascript", "-e",
                 f'display notification "{safe}" with title "Agent Chat: {title}"'],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            pass

    # ------------------------------------------------------------ state
    def agents_state(self) -> list[dict]:
        out = []
        for name, agent in self.agents.items():
            info = agent.describe()
            breaker = self.breakers[name]
            info["busy"] = self._busy.get(name, 0)
            info["resting_s"] = breaker.resting_for()
            info["last_error"] = breaker.last_error
            out.append(info)
        return out

    def state(self) -> dict:
        return {
            "agents": self.agents_state(),
            "tasks": self.store.list_tasks(40),
            "prompts": self.store.pending_prompts(),
            "settings": {k: self.cfg[k] for k in ("autonomy", "review", "planning")},
            "demo": self.demo,
            "running": list(self._runs),
        }

    def shutdown(self) -> None:
        for run in list(self._runs.values()):
            run.cancel.set()
        self._pool.shutdown(wait=False, cancel_futures=True)
