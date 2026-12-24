"""Claude Code and Codex: coding agents that run as commands on the Mac.

They bring their own tools and their own sign-in (the user's Claude and
ChatGPT subscriptions), so API keys are removed from their environment."""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

from .. import config as config_mod
from .. import proc
from .base import Agent, AgentError, AgentRequest, AgentResult, Cancelled

# launchd starts the hub with a bare PATH; these are where the CLIs live.
EXTRA_PATH = ["/opt/homebrew/bin", "/usr/local/bin", "~/.local/bin",
              "~/.claude/local", "~/.npm-global/bin", "~/.bun/bin",
              "~/.volta/bin", "/opt/local/bin"]

_TRANSIENT = re.compile(
    r"rate.?limit|overloaded|temporarily|timed? ?out|ECONNRESET|ETIMEDOUT|"
    r"EAI_AGAIN|network|\b(?:429|500|502|503|504|529)\b|try again", re.IGNORECASE)
_AUTH = re.compile(r"not logged in|log ?in required|please (?:run )?.{0,20}login|"
                   r"unauthorized|\b401\b|invalid api key|authentication",
                   re.IGNORECASE)


def search_path() -> str:
    own = str(Path(sys.executable).parent)
    extra = [os.path.expanduser(p) for p in EXTRA_PATH]
    parts = [own] + os.environ.get("PATH", "").split(os.pathsep) + extra
    seen: list[str] = []
    for part in parts:
        if part and part not in seen:
            seen.append(part)
    return os.pathsep.join(seen)


def ask_command() -> str:
    """How an agent in a shell reaches the hub."""
    if shutil.which("agentchat", path=search_path()):
        return "agentchat"
    return f"{sys.executable} -m agentchat"


class CLIAgent(Agent):
    acts_directly = True
    login_hint = ""

    def binary(self) -> str | None:
        command = os.path.expanduser(self.cfg.get("command") or self.type)
        return shutil.which(command, path=search_path())

    def available(self) -> tuple[bool, str]:
        if self.binary():
            return True, ""
        return False, f"`{self.cfg.get('command') or self.type}` is not installed"

    def _env(self, req: AgentRequest) -> dict[str, str]:
        ctx = req.ctx
        hub = ctx.hub
        return config_mod.scrubbed_env(hub.cfg, {
            "PATH": search_path(),
            "AGENTCHAT_URL": hub.url,
            # A token that can only ask other agents, only inside this task.
            "AGENTCHAT_TOKEN": hub.issue_task_token(ctx.task_id, ctx.agent, ctx.depth),
            "AGENTCHAT_TASK": ctx.task_id,
            "AGENTCHAT_AGENT": ctx.agent,
            "NO_COLOR": "1",
        })

    def _timeout(self, req: AgentRequest) -> float:
        return float(self.cfg.get("timeout_s")
                     or req.ctx.hub.cfg["limits"]["step_timeout_s"])

    def _execute(self, argv: list[str], stdin: str, req: AgentRequest) -> proc.ProcResult:
        ctx = req.ctx
        ctx.check()
        cwd = os.path.expanduser(self.cfg.get("workdir") or ctx.hub.workdir)
        timeout = self._timeout(req)
        result = proc.run(argv, input=stdin, cwd=cwd, env=self._env(req),
                          timeout=timeout, cancel=ctx.cancel)
        if result.cancelled:
            raise Cancelled()
        if result.timed_out:
            raise AgentError(f"{self.label} was stopped after {int(timeout)}s "
                             "without finishing")
        if ctx.mode == "work":
            ctx.actions += 1
        return result

    def _fail(self, result: proc.ProcResult, detail: str = "") -> AgentError:
        text = (detail or result.stderr or result.stdout).strip()
        short = proc.clip(text, 600) or f"exit code {result.code}"
        if _AUTH.search(text):
            return AgentError(f"{self.label} is not signed in: {short}",
                              hint=self.login_hint)
        return AgentError(f"{self.label} failed: {short}",
                          transient=bool(_TRANSIENT.search(text)))

    def ping(self) -> str:
        raise NotImplementedError


class ClaudeCodeAgent(CLIAgent):
    type = "claude_code"
    vendor = "anthropic"
    login_hint = "open Terminal, run `claude`, and sign in with /login"

    def _mode_flags(self, req: AgentRequest) -> list[str]:
        mode, autonomy = req.ctx.mode, req.ctx.autonomy
        if mode == "plan":
            return ["--tools", ""]
        if mode == "review" or autonomy == "readonly":
            # Anything not on the allow list is refused instead of asked.
            return ["--permission-mode", "dontAsk",
                    "--allowedTools", "Read Glob Grep"]
        if autonomy in ("full", "unrestricted"):
            return ["--permission-mode", "bypassPermissions"]
        # guarded / ask: Claude Code's own classifier approves safe actions.
        return ["--permission-mode", "auto"]

    def run(self, req: AgentRequest) -> AgentResult:
        argv = [self.binary() or "claude", "-p", "--output-format", "json",
                "--append-system-prompt", req.system] + self._mode_flags(req)
        if self.cfg.get("model"):
            argv += ["--model", self.cfg["model"]]
        argv += list(self.cfg.get("extra_args") or [])
        result = self._execute(argv, req.prompt, req)
        data = None
        try:
            data = json.loads(result.stdout)
        except json.JSONDecodeError:
            # Not the JSON envelope: take the last JSON line, else the raw text.
            for line in reversed(result.stdout.strip().splitlines()):
                try:
                    data = json.loads(line)
                    break
                except json.JSONDecodeError:
                    continue
        if isinstance(data, dict) and "result" in data:
            text = str(data.get("result") or "").strip()
            if data.get("is_error") or result.code != 0:
                raise self._fail(result, text)
            return AgentResult(text or "(no reply)", {
                "cost_usd": data.get("total_cost_usd"),
                "session_id": data.get("session_id"),
                "denied": len(data.get("permission_denials") or [])})
        if result.code != 0:
            raise self._fail(result)
        return AgentResult(result.stdout.strip() or "(no reply)")


class CodexAgent(CLIAgent):
    type = "codex"
    vendor = "openai"
    login_hint = "open Terminal and run `codex login`"

    def _mode_flags(self, req: AgentRequest) -> list[str]:
        mode, autonomy = req.ctx.mode, req.ctx.autonomy
        if mode in ("plan", "review") or autonomy == "readonly":
            return ["--sandbox", "read-only"]
        if autonomy in ("full", "unrestricted"):
            return ["--dangerously-bypass-approvals-and-sandbox"]
        return ["--sandbox", "workspace-write"]

    def run(self, req: AgentRequest) -> AgentResult:
        cwd = os.path.expanduser(self.cfg.get("workdir") or req.ctx.hub.workdir)
        with tempfile.TemporaryDirectory() as folder:
            last = os.path.join(folder, "last-message.txt")
            argv = [self.binary() or "codex", "exec", "--skip-git-repo-check",
                    "--color", "never", "-C", cwd, "-o", last] + self._mode_flags(req)
            if self.cfg.get("model"):
                argv += ["-m", self.cfg["model"]]
            argv += list(self.cfg.get("extra_args") or [])
            argv.append("-")          # the prompt comes on stdin
            result = self._execute(argv, f"{req.system}\n\n---\n\n{req.prompt}", req)
            text = ""
            if os.path.exists(last):
                text = Path(last).read_text(errors="replace").strip()
        if result.code != 0:
            raise self._fail(result)
        return AgentResult(text or result.stdout.strip() or "(no reply)")


class GenericCLIAgent(CLIAgent):
    """Any other command-line agent: `"type": "cli", "argv": ["tool", "--flag"]`.

    The prompt is written to its stdin, or replaces "{prompt}" in argv."""

    type = "cli"
    vendor = "other"

    def binary(self) -> str | None:
        argv = self.cfg.get("argv") or []
        return shutil.which(os.path.expanduser(argv[0]), path=search_path()) if argv else None

    def available(self) -> tuple[bool, str]:
        if not self.cfg.get("argv"):
            return False, "no \"argv\" in its config"
        if self.binary():
            return True, ""
        return False, f"`{self.cfg['argv'][0]}` is not installed"

    def run(self, req: AgentRequest) -> AgentResult:
        full = f"{req.system}\n\n---\n\n{req.prompt}"
        template = list(self.cfg["argv"])
        inline = any("{prompt}" in part for part in template)
        argv = [self.binary() or template[0]] + \
            [part.replace("{prompt}", full) for part in template[1:]]
        result = self._execute(argv, "" if inline else full, req)
        if result.code != 0:
            raise self._fail(result)
        return AgentResult(result.stdout.strip() or "(no reply)")


def _ping(agent: CLIAgent, hub) -> str:
    """One tiny real run, used by `agentchat doctor --live`."""
    import threading
    from .base import RunContext
    ctx = RunContext(hub=hub, task_id="doctor", agent=agent.name,
                     autonomy="readonly", cancel=threading.Event(), mode="plan")
    request = AgentRequest(system="This is a connection test.",
                           prompt="Reply with the single word: ready", ctx=ctx)
    return agent.run(request).text
