"""Stand-in agents for `agentchat serve --demo`: no keys, no cost, no actions."""

from __future__ import annotations

import json
import re
import time

from .base import Agent, AgentRequest, AgentResult
from .skydive import SkydiveAgent

_SPLIT = re.compile(r"(?:,|;|\.)?\s+(?:and then|then|after that|afterwards)\s+", re.I)


class MockAgent(Agent):
    type = "mock"
    vendor = "demo"

    def __init__(self, name: str, cfg: dict, settings: dict):
        super().__init__(name, cfg, settings)
        self.vendor = cfg.get("vendor") or f"demo-{name}"
        # Keep the real agent's routing behaviour in the demo.
        self.needs_human = cfg.get("type") == "skydive"

    def available(self) -> tuple[bool, str]:
        return True, ""

    def run(self, req: AgentRequest) -> AgentResult:
        ctx = req.ctx
        for _ in range(int(float(self.cfg.get("delay_s", 1.2)) * 10)):
            ctx.check()
            time.sleep(0.1)
        task = (req.instruction or req.prompt).strip().splitlines()[0][:160]
        if ctx.mode == "review":
            return AgentResult("VERDICT: APPROVE\nDemo review: nothing to check, "
                               "no real work was done.")
        if ctx.mode == "plan" and "## The request" in req.prompt:
            return AgentResult(self._demo_plan(req))
        if ctx.mode == "plan":
            return AgentResult(f"Demo summary by {self.label}: the steps above "
                               "were simulated; nothing was changed on this Mac.")
        return AgentResult(f"Demo reply from {self.label}. With real credentials "
                           f"I would now handle: \"{task}\"")

    def _demo_plan(self, req: AgentRequest) -> str:
        """A simple stand-in for a real planner: split on "then", pick by strengths."""
        router = req.ctx.hub.router
        request = req.prompt.rsplit("## The request", 1)[1].strip()
        parts = [p.strip() for p in _SPLIT.split(request) if p.strip()][:4] or [request]
        steps = []
        for index, part in enumerate(parts):
            steps.append({"id": f"s{index + 1}", "agent": router.best(part) or self.name,
                          "task": part, "needs": [f"s{index}"] if index else []})
        return json.dumps({"summary": "demo plan: one step per part of the request",
                           "steps": steps, "review": True, "reviewer": None})

    def ping(self) -> str:
        return "ready (demo)"


class DemoSkydive(SkydiveAgent):
    """The real hand-off flow, minus touching the clipboard or the ChatGPT app."""

    type = "mock"

    def available(self) -> tuple[bool, str]:
        return True, ""

    def _hand_over(self, task_text: str, ctx) -> str:
        return ("Demo: nothing was sent to ChatGPT. On your Mac the task would "
                "now be pasted into ChatGPT for Skydive to carry out.")

    def ping(self) -> str:
        return "ready (demo)"
