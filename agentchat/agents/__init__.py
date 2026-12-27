"""Agent adapters, one per way of reaching an AI."""

from __future__ import annotations

from .base import Agent, AgentError, AgentRequest, AgentResult, Cancelled, RunContext


def _types() -> dict:
    from .claude_api import ClaudeAgent
    from .cli_agents import ClaudeCodeAgent, CodexAgent, GenericCLIAgent
    from .mock import MockAgent
    from .openai_api import OpenAICompatAgent
    from .skydive import SkydiveAgent
    return {"anthropic": ClaudeAgent, "openai": OpenAICompatAgent,
            "claude_code": ClaudeCodeAgent, "codex": CodexAgent,
            "cli": GenericCLIAgent, "skydive": SkydiveAgent, "mock": MockAgent}


# The command behind each sign-in route, and what to call it on screen.
LOGIN_ROUTES = {"claude_code": ("claude", "Claude Code sign-in"),
                "codex": ("codex", "Codex sign-in")}


def _build(name: str, agent_cfg: dict, cfg: dict, types: dict) -> Agent:
    """Build one agent, choosing between its API key and a browser sign-in.

    Claude and ChatGPT can each be reached two ways: their pay-per-use API
    (needs a key), or the Claude Code / Codex command, which uses the
    subscription the user signed in to in a browser. `"connect"` picks:
    auto (the API when it has credentials, otherwise the sign-in), api, login."""
    api_agent = types[agent_cfg["type"]](name, agent_cfg, cfg)
    route = agent_cfg.get("login_via")
    connect = agent_cfg.get("connect", "auto")
    if route not in LOGIN_ROUTES or connect == "api":
        return api_agent
    if connect == "auto" and api_agent.available()[0]:
        return api_agent
    command, label = LOGIN_ROUTES[route]
    login_cfg = dict(agent_cfg, type=route,
                     command=agent_cfg.get("login_command") or command,
                     # API model names are not always valid for the sign-in
                     # route, so it uses that command's own default model.
                     model=agent_cfg.get("login_model"))
    login_agent = types[route](name, login_cfg, cfg)
    login_agent.via = label
    if connect == "login" or login_agent.available()[0]:
        return login_agent
    return api_agent      # neither is set up: its message names both options


def build_agents(cfg: dict, demo: bool = False) -> dict[str, Agent]:
    types = _types()
    agents: dict[str, Agent] = {}
    for name, agent_cfg in cfg["agents"].items():
        if not agent_cfg.get("enabled", True):
            continue
        kind = "mock" if demo else agent_cfg["type"]
        if demo and agent_cfg["type"] == "skydive":
            from .mock import DemoSkydive
            agents[name] = DemoSkydive(name, agent_cfg, cfg)
            continue
        if kind not in types:
            raise ValueError(f"agent {name}: unknown type {kind!r} "
                             f"(known: {', '.join(sorted(types))})")
        agents[name] = (types[kind](name, agent_cfg, cfg) if demo
                        else _build(name, agent_cfg, cfg, types))
    return agents


__all__ = ["Agent", "AgentError", "AgentRequest", "AgentResult", "Cancelled",
           "RunContext", "build_agents"]
