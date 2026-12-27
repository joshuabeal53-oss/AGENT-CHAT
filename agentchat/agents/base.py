"""What every agent adapter has in common."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any


class AgentError(Exception):
    """An agent could not do its turn.

    transient: worth trying the same agent again (rate limit, network blip).
    hint: one line telling the user how to fix it, when we know."""

    def __init__(self, message: str, *, transient: bool = False, hint: str = "",
                 blame: bool = True):
        super().__init__(message)
        self.transient = transient
        self.hint = hint
        # False when the agent itself is healthy (the user said no, say), so
        # the failure should not count towards resting it.
        self.blame = blame


class Cancelled(Exception):
    """The user stopped the task."""


@dataclass
class RunContext:
    hub: Any
    task_id: str
    agent: str
    autonomy: str
    cancel: threading.Event
    depth: int = 0
    mode: str = "work"                # work | plan | review
    deadline: float = 0.0             # time.monotonic() value; 0 = none
    actions: int = 0                  # things this run changed on the Mac

    def check(self) -> None:
        if self.cancel.is_set():
            raise Cancelled()
        if self.deadline and time.monotonic() > self.deadline:
            raise AgentError("ran out of time for this step", transient=False)


@dataclass
class AgentRequest:
    system: str            # who the agent is, the team, the rules
    prompt: str            # the request, context and assignment, as one text
    ctx: RunContext
    instruction: str = ""  # the bare assignment, without the surrounding context


@dataclass
class AgentResult:
    text: str
    meta: dict = field(default_factory=dict)


class Agent:
    """Adapter base class. Subclasses implement available() and run()."""

    type = "base"
    acts_directly = False      # has its own way to change the Mac (a CLI agent)
    uses_hub_tools = False     # acts through the hub's policy-checked tools
    needs_human = False        # cannot report back by itself (Skydive)
    via = None                 # set when reached through another tool's sign-in

    def __init__(self, name: str, cfg: dict, settings: dict):
        self.name = name
        self.cfg = cfg
        self.settings = settings
        self.label = cfg.get("label") or name
        self.strengths = cfg.get("strengths", "")
        self.skills: dict[str, float] = dict(cfg.get("skills", {}))

    def available(self) -> tuple[bool, str]:
        """(ready, reason-if-not). Cheap: no network calls."""
        raise NotImplementedError

    def run(self, req: AgentRequest) -> AgentResult:
        raise NotImplementedError

    def ping(self) -> str:
        """A real round trip, for `agentchat doctor --live`. Returns the reply."""
        raise NotImplementedError

    def describe(self) -> dict:
        ok, reason = self.available()
        return {"name": self.name, "label": self.label, "type": self.type,
                "strengths": self.strengths, "skills": self.skills,
                "available": ok, "reason": reason,
                "model": self.cfg.get("model"), "needs_human": self.needs_human,
                "via": self.via}

    def sign_in_option(self) -> str:
        """For "not set up" messages: the browser sign-in that also works."""
        route = self.cfg.get("login_via")
        if self.cfg.get("connect", "auto") == "api":
            return ""
        return {"claude_code": "install Claude Code and sign in (`claude`, then /login)",
                "codex": "install Codex and sign in (`codex login`)"}.get(route, "")
