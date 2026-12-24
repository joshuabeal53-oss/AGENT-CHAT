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
        agents[name] = types[kind](name, agent_cfg, cfg)
    return agents


__all__ = ["Agent", "AgentError", "AgentRequest", "AgentResult", "Cancelled",
           "RunContext", "build_agents"]
