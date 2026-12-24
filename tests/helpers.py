"""Shared test fixtures: a hub on a temp folder with scripted fake agents."""

from __future__ import annotations

import atexit
import copy
import os
import tempfile
import threading
import time

from agentchat import config as config_mod
from agentchat.agents.base import Agent, AgentError, AgentRequest, AgentResult
from agentchat.orchestrator import Hub


_HUBS: list = []


def _close_all():
    for hub in _HUBS:
        hub.shutdown()
        hub.store.close()


atexit.register(_close_all)


class FakeAgent(Agent):
    """An agent whose behaviour is a function (req) -> str."""

    type = "fake"

    def __init__(self, name, cfg, settings, behaviour=None, vendor=None,
                 ready=True, needs_human=False, uses_hub_tools=False,
                 acts_directly=False):
        super().__init__(name, cfg, settings)
        self.behaviour = behaviour or (lambda req: f"{name} did: {req.instruction}")
        self.vendor = vendor or name
        self.ready = ready
        self.needs_human = needs_human
        self.uses_hub_tools = uses_hub_tools
        self.acts_directly = acts_directly
        self.calls: list[AgentRequest] = []

    def available(self):
        return (True, "") if self.ready else (False, "switched off in this test")

    def run(self, req):
        self.calls.append(req)
        out = self.behaviour(req)
        return out if isinstance(out, AgentResult) else AgentResult(str(out))


def make_cfg(home: str, **over) -> dict:
    cfg = copy.deepcopy(config_mod.DEFAULTS)
    cfg["home"] = home
    cfg["workdir"] = home
    cfg["port"] = 0
    cfg["notifications"] = False
    cfg["reliability"]["retry_backoff_s"] = 0.01
    cfg["reliability"]["breaker_cooldown_s"] = 0.3
    cfg["limits"]["approval_timeout_s"] = 5
    cfg = config_mod.deep_merge(cfg, over)
    cfg["_path"] = os.path.join(home, "config.json")
    config_mod.validate(cfg)
    return cfg


def make_hub(behaviours: dict | None = None, *, cfg_over: dict | None = None,
             agent_opts: dict | None = None):
    """Hub whose six default agents are fakes. behaviours: name -> function."""
    home = tempfile.mkdtemp(prefix="agentchat-test-")
    cfg = make_cfg(home, **(cfg_over or {}))
    agents = {}
    for name, agent_cfg in cfg["agents"].items():
        opts = dict((agent_opts or {}).get(name, {}))
        if name == "skydive":
            opts.setdefault("needs_human", True)
        vendor = {"claude": "anthropic", "claude_code": "anthropic", "codex": "openai",
                  "chatgpt": "openai", "skydive": "openai", "grok": "xai"}[name]
        agents[name] = FakeAgent(name, agent_cfg, cfg,
                                 behaviour=(behaviours or {}).get(name),
                                 vendor=vendor, **opts)
    hub = Hub(cfg, agents=agents, store_path=":memory:")
    _HUBS.append(hub)
    return hub


def run(hub: Hub, text: str, timeout: float = 20) -> dict:
    task = hub.submit(text)
    return hub.wait(task["id"], timeout)


def kinds(hub: Hub, task_id: str) -> list[tuple[str, str, str | None]]:
    return [(m["kind"], m["sender"], m["recipient"])
            for m in hub.store.messages(task_id=task_id)]


def answer_prompts(hub: Hub, decision: str, answer: str = "", count: int = 1):
    """Background thread that answers the next `count` prompts."""
    def worker():
        done = 0
        deadline = time.time() + 15
        while done < count and time.time() < deadline:
            for prompt in hub.store.pending_prompts():
                hub.resolve_prompt(prompt["id"], decision, answer)
                done += 1
            time.sleep(0.02)
    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    return thread


def fail(message="boom", **kw):
    def behaviour(req):
        raise AgentError(message, **kw)
    return behaviour
