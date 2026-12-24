"""The tools API agents (Claude, ChatGPT, Grok) use to act on the Mac.

Every call is validated, given a risk by policy.py, approved by the user when
the autonomy level says so, written to the audit log and shown in the room.
The coding CLIs (Claude Code, Codex) have their own tools and do not come
through here."""

from __future__ import annotations

import os
import platform
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import config as config_mod
from . import policy, proc
from .agents.base import RunContext

IS_MAC = platform.system() == "Darwin"


@dataclass
class ToolResult:
    text: str
    is_error: bool = False
    image: bytes | None = None
    image_type: str = "image/jpeg"


def _schema(properties: dict, required: list[str]) -> dict:
    return {"type": "object", "properties": properties, "required": required,
            "additionalProperties": False}


TOOL_SPECS: list[dict] = [
    {
        "name": "run_shell",
        "description": (
            "Run a command in the Mac's shell (zsh) and get its output and exit "
            "code. Use it for anything the terminal can do: files, git, builds, "
            "installs, `open -a App`, `mdfind`, scripts. Each call is a fresh "
            "shell, so `cd` and exported variables do not carry over; pass cwd "
            "instead. Commands that are risky pause until the user approves."),
        "parameters": _schema({
            "command": {"type": "string", "description": "The command line."},
            "cwd": {"type": "string", "description": "Folder to run in. Defaults to the user's work folder."},
            "timeout_s": {"type": "integer", "description": "Seconds before it is stopped (default 120, max 1800)."},
        }, ["command"]),
    },
    {
        "name": "read_file",
        "description": "Read a text file from the Mac. Long files come back in "
                       "parts; pass offset to continue from where the last part ended.",
        "parameters": _schema({
            "path": {"type": "string"},
            "offset": {"type": "integer", "description": "Character to start from (default 0)."},
        }, ["path"]),
    },
    {
        "name": "write_file",
        "description": "Create or replace a text file on the Mac with the given "
                       "content (folders are created as needed). Set append to "
                       "add to the end instead of replacing.",
        "parameters": _schema({
            "path": {"type": "string"},
            "content": {"type": "string"},
            "append": {"type": "boolean"},
        }, ["path", "content"]),
    },
    {
        "name": "applescript",
        "description": (
            "Run AppleScript (or JavaScript for Automation) to control Mac apps: "
            "Finder, Mail, Calendar, Safari, Notes, Music, System Events and any "
            "scriptable app. Returns the script's result. Prefer this over "
            "clicking; scripts that send, delete, type or click pause for the "
            "user's approval."),
        "parameters": _schema({
            "script": {"type": "string"},
            "language": {"type": "string", "enum": ["applescript", "javascript"]},
        }, ["script"]),
    },
    {
        "name": "screenshot",
        "description": "Take a picture of the Mac's screen and look at it. Use it "
                       "to see what an app is showing or to check that an action worked.",
        "parameters": _schema({}, []),
    },
    {
        "name": "ask_agent",
        "description": (
            "Send a message to another agent on the team and get their reply. Use "
            "it to hand over a part of the job they are better at, or to get a "
            "second opinion or a check of your work. They do not see your "
            "private reasoning: include everything they need."),
        "parameters": _schema({
            "agent": {"type": "string", "description": "The agent's name from the team list."},
            "message": {"type": "string"},
        }, ["agent", "message"]),
    },
]

_TYPES = {"string": str, "integer": int, "boolean": bool, "number": (int, float)}


def validate_args(spec: dict, args: Any) -> str | None:
    """Return a problem description, or None when args fit the schema.

    Tool input is streamed without server-side checking, so it is checked here
    before anything runs."""
    if not isinstance(args, dict):
        return "the input must be a JSON object"
    props = spec["parameters"]["properties"]
    for key in spec["parameters"]["required"]:
        if key not in args:
            return f"missing required field {key!r}"
    for key, value in args.items():
        if key not in props:
            return f"unknown field {key!r}"
        expected = props[key]["type"]
        if isinstance(value, bool) and expected != "boolean":
            return f"field {key!r} must be a {expected}"
        if not isinstance(value, _TYPES[expected]):
            return f"field {key!r} must be a {expected}"
        if "enum" in props[key] and value not in props[key]["enum"]:
            return f"field {key!r} must be one of {props[key]['enum']}"
    return None


class ToolBox:
    def __init__(self, hub: Any):
        self.hub = hub
        self._specs = {spec["name"]: spec for spec in TOOL_SPECS}

    # ------------------------------------------------------------- specs
    def specs_for(self, ctx: RunContext) -> list[dict]:
        if ctx.mode == "plan":
            return []
        names = ["run_shell", "read_file", "write_file", "applescript",
                 "screenshot", "ask_agent"]
        if ctx.mode == "review":
            names.remove("ask_agent")
        if ctx.depth >= self.hub.cfg["limits"]["max_depth"]:
            names = [n for n in names if n != "ask_agent"]
        return [self._specs[n] for n in names]

    # -------------------------------------------------------------- call
    def call(self, name: str, args: Any, ctx: RunContext) -> ToolResult:
        ctx.check()
        spec = self._specs.get(name)
        if spec is None:
            return ToolResult(f"There is no tool named {name!r}.", is_error=True)
        problem = validate_args(spec, args)
        if problem:
            return ToolResult(f"Invalid input for {name}: {problem}.", is_error=True)
        handler = getattr(self, "_" + name)
        try:
            return handler(args, ctx)
        except OSError as exc:
            return ToolResult(f"{name} failed: {exc}", is_error=True)

    # ----------------------------------------------------------- gating
    def _gate(self, ctx: RunContext, tool: str, shown: str, risk: str,
              reason: str) -> ToolResult | None:
        """None when the action may run; otherwise the refusal to return."""
        decision = policy.decide(ctx.autonomy, risk)
        store = self.hub.store
        if decision == "allow":
            store.audit(task_id=ctx.task_id, agent=ctx.agent, tool=tool,
                        input=shown, decision="allowed")
            return None
        if decision == "deny":
            store.audit(task_id=ctx.task_id, agent=ctx.agent, tool=tool,
                        input=shown, decision="denied by mode")
            why = "this is a review, which may only look" if ctx.mode == "review" \
                else f"the hub is in {ctx.autonomy} mode"
            return ToolResult(
                f"Not run: {why}, and this action would change something"
                f"{' (' + reason + ')' if reason else ''}. Report what you would "
                "have done instead.", is_error=True)
        title = f"{self.hub.label(ctx.agent)} wants to: {reason or 'run an action'}"
        status, answer = self.hub.request_prompt(
            kind="approval", task_id=ctx.task_id, agent=ctx.agent, title=title,
            detail=f"{tool}\n\n{shown}", cancel=ctx.cancel)
        store.audit(task_id=ctx.task_id, agent=ctx.agent, tool=tool, input=shown,
                    decision=f"user {status}")
        if status == "approved":
            return None
        if status == "expired":
            return ToolResult(
                "Not run: the user did not answer the approval request in time. "
                "Carry on with whatever does not need it and say this is pending.",
                is_error=True)
        note = f" They said: {answer}" if answer else ""
        return ToolResult(
            "Not run: the user declined this action." + note + " Do not try to "
            "get the same result another way; continue without it or report back.",
            is_error=True)

    def _log(self, ctx: RunContext, text: str, **meta: Any) -> None:
        self.hub.post(sender=ctx.agent, kind="tool", text=text,
                      task_id=ctx.task_id, meta=meta)

    def _policy_lists(self) -> tuple[list[str], list[str]]:
        pol = self.hub.cfg["policy"]
        return pol["always_ask"], pol["always_allow"]

    # -------------------------------------------------------------- tools
    def _run_shell(self, args: dict, ctx: RunContext) -> ToolResult:
        command = args["command"]
        cwd = os.path.expanduser(args.get("cwd") or self.hub.workdir)
        timeout = max(1, min(int(args.get("timeout_s") or 120), 1800))
        risk, reason = policy.classify_shell(command, *self._policy_lists())
        refused = self._gate(ctx, "run_shell", command, risk, reason)
        if refused:
            self._log(ctx, f"$ {command}\n(not run)", risk=risk, ran=False)
            return refused
        if not os.path.isdir(cwd):
            return ToolResult(f"The folder {cwd} does not exist.", is_error=True)
        shell = ["/bin/zsh", "-lc"] if os.path.exists("/bin/zsh") else ["/bin/sh", "-c"]
        result = proc.run(shell + [command], cwd=cwd, timeout=timeout,
                          env=config_mod.scrubbed_env(self.hub.cfg),
                          cancel=ctx.cancel)
        if risk != "read":
            ctx.actions += 1
        output = result.stdout
        if result.stderr.strip():
            output += ("\n" if output and not output.endswith("\n") else "") + \
                "[stderr]\n" + result.stderr
        output = proc.clip(output, self.hub.cfg["limits"]["tool_output_chars"])
        if result.cancelled:
            status = "stopped because the task was cancelled"
        elif result.timed_out:
            status = f"stopped after the {timeout}s time limit"
        else:
            status = f"exit code {result.code}"
        self._log(ctx, f"$ {command}\n{status}", risk=risk, ran=True,
                  code=result.code)
        ctx.check()
        return ToolResult(f"{output}\n[{status}]".lstrip("\n"),
                          is_error=result.code != 0)

    def _read_file(self, args: dict, ctx: RunContext) -> ToolResult:
        path = os.path.expanduser(args["path"])
        if not os.path.isabs(path):
            path = os.path.join(os.path.expanduser(self.hub.workdir), path)
        risk, reason = policy.classify_read(path)
        refused = self._gate(ctx, "read_file", path, risk, reason)
        if refused:
            return refused
        if os.path.isdir(path):
            return ToolResult(f"{path} is a folder. Use run_shell with `ls`.",
                              is_error=True)
        with open(path, "r", errors="replace") as handle:
            text = handle.read()
        offset = max(0, int(args.get("offset") or 0))
        limit = self.hub.cfg["limits"]["tool_output_chars"]
        part = text[offset:offset + limit]
        note = ""
        if offset + limit < len(text):
            note = (f"\n[showing characters {offset}-{offset + len(part)} of "
                    f"{len(text)}; call again with offset={offset + len(part)} "
                    "for the rest]")
        self._log(ctx, f"read {path}", risk="read", ran=True)
        return ToolResult(part + note)

    def _write_file(self, args: dict, ctx: RunContext) -> ToolResult:
        path = os.path.expanduser(args["path"])
        if not os.path.isabs(path):
            path = os.path.join(os.path.expanduser(self.hub.workdir), path)
        content = args["content"]
        append = bool(args.get("append"))
        risk, reason = policy.classify_write(path)
        existed = os.path.exists(path)
        shown = (f"{'append to' if append else 'replace' if existed else 'create'} "
                 f"{path} ({len(content)} characters)\n\n{proc.clip(content, 1500)}")
        refused = self._gate(ctx, "write_file", shown, risk, reason)
        if refused:
            return refused
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a" if append else "w") as handle:
            handle.write(content)
        ctx.actions += 1
        verb = "appended to" if append else "replaced" if existed else "created"
        self._log(ctx, f"{verb} {path}", risk=risk, ran=True)
        return ToolResult(f"{verb.capitalize()} {path} ({len(content)} characters).")

    def _applescript(self, args: dict, ctx: RunContext) -> ToolResult:
        script = args["script"]
        language = "JavaScript" if args.get("language") == "javascript" else "AppleScript"
        risk, reason = policy.classify_script(script, *self._policy_lists())
        refused = self._gate(ctx, "applescript", script, risk, reason)
        if refused:
            self._log(ctx, f"AppleScript (not run)\n{proc.clip(script, 400)}",
                      risk=risk, ran=False)
            return refused
        if not IS_MAC:
            return ToolResult("AppleScript only works on macOS.", is_error=True)
        with self.hub.gui_lock:
            result = proc.run(["osascript", "-l", language, "-e", script],
                              timeout=120, cancel=ctx.cancel,
                              env=config_mod.scrubbed_env(self.hub.cfg))
        ctx.actions += 1
        self._log(ctx, f"AppleScript\n{proc.clip(script, 400)}", risk=risk,
                  ran=True, code=result.code)
        ctx.check()
        if result.timed_out:
            return ToolResult("The script was stopped after 120 seconds.", is_error=True)
        if result.code != 0:
            hint = ""
            if "-1743" in result.stderr or "not allowed" in result.stderr.lower():
                hint = (" The Mac blocked it: the user has to allow Agent Chat's "
                        "terminal under System Settings > Privacy & Security > "
                        "Automation (and Accessibility for keystrokes and clicks).")
            return ToolResult(f"The script failed: {result.stderr.strip()}{hint}",
                              is_error=True)
        return ToolResult(result.stdout.strip() or "(the script returned nothing)")

    def _screenshot(self, args: dict, ctx: RunContext) -> ToolResult:
        refused = self._gate(ctx, "screenshot", "capture the screen", "read", "")
        if refused:
            return refused
        if not IS_MAC:
            return ToolResult("Screenshots only work on macOS.", is_error=True)
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "screen.jpg")
            with self.hub.gui_lock:
                shot = proc.run(["screencapture", "-x", "-t", "jpg", path],
                                timeout=30, cancel=ctx.cancel)
            if shot.code != 0 or not os.path.exists(path):
                return ToolResult(
                    "Could not capture the screen. The user has to allow it under "
                    "System Settings > Privacy & Security > Screen & System Audio "
                    f"Recording. {shot.stderr.strip()}", is_error=True)
            # Keep the long edge at a size vision models read well.
            proc.run(["sips", "-Z", "1568", path], timeout=30)
            data = Path(path).read_bytes()
        self._log(ctx, "took a screenshot", risk="read", ran=True)
        return ToolResult("Screenshot of the main display.", image=data)

    def _ask_agent(self, args: dict, ctx: RunContext) -> ToolResult:
        try:
            reply = self.hub.ask(caller=ctx.agent, target=args["agent"],
                                 message=args["message"], task_id=ctx.task_id,
                                 depth=ctx.depth)
        except ValueError as exc:
            return ToolResult(str(exc), is_error=True)
        return ToolResult(reply)
