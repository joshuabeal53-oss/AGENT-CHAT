"""Claude through the Anthropic API, acting on the Mac with the hub's tools.

The loop is written by hand (not the SDK tool runner) because every tool call
goes through the hub's approval and audit step before it runs."""

from __future__ import annotations

import base64
import os
from pathlib import Path

import anthropic

from .base import Agent, AgentError, AgentRequest, AgentResult

FALLBACK_BETA = "server-side-fallback-2026-07-01"


class ClaudeAgent(Agent):
    type = "anthropic"
    vendor = "anthropic"
    uses_hub_tools = True

    def _client(self) -> anthropic.Anthropic:
        kwargs = {}
        if self.cfg.get("base_url"):
            kwargs["base_url"] = self.cfg["base_url"]
        if self.cfg.get("max_retries") is not None:
            kwargs["max_retries"] = int(self.cfg["max_retries"])
        # No key is passed: the SDK picks up ANTHROPIC_API_KEY,
        # ANTHROPIC_AUTH_TOKEN or an `ant auth login` profile.
        return anthropic.Anthropic(**kwargs)

    def available(self) -> tuple[bool, str]:
        if os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"):
            return True, ""
        if (Path.home() / ".config" / "anthropic").exists():
            return True, ""
        other = self.sign_in_option()
        return False, ("no Anthropic credentials: " + (f"{other}, or " if other else "")
                       + "run `ant auth login`, or "
                       "`agentchat keys set ANTHROPIC_API_KEY`")

    def _request_kwargs(self, system: str, messages: list, tools: list) -> dict:
        kwargs: dict = {
            "model": self.cfg.get("model") or "claude-opus-5-6",
            "max_tokens": int(self.cfg.get("max_tokens") or 64000),
            "system": system,
            "messages": messages,
            # Cache the growing conversation between tool-loop requests.
            "cache_control": {"type": "ephemeral"},
        }
        if tools:
            kwargs["tools"] = tools
        if self.cfg.get("thinking", True):
            kwargs["thinking"] = {"type": "adaptive"}
        if self.cfg.get("effort"):
            kwargs["output_config"] = {"effort": self.cfg["effort"]}
        if self.cfg.get("fallbacks", True):
            # If a safety classifier declines the request, the API re-runs it
            # on a fallback model inside the same call.
            kwargs["betas"] = [FALLBACK_BETA]
            kwargs["fallbacks"] = "default"
        return kwargs

    def _send(self, client: anthropic.Anthropic, kwargs: dict):
        try:
            with client.beta.messages.stream(**kwargs) as stream:
                return stream.get_final_message()
        except anthropic.AuthenticationError as exc:
            raise AgentError(f"Anthropic rejected the credentials: {exc.message}",
                             hint="run `ant auth login` or set ANTHROPIC_API_KEY") from exc
        except anthropic.PermissionDeniedError as exc:
            raise AgentError(f"Anthropic denied access: {exc.message}") from exc
        except anthropic.NotFoundError as exc:
            raise AgentError(f"Anthropic does not know model {kwargs['model']!r}: "
                             f"{exc.message}",
                             hint="fix agents.claude.model in config.json") from exc
        except anthropic.RateLimitError as exc:
            raise AgentError("Anthropic rate limit, still limited after retries",
                             transient=True) from exc
        except anthropic.BadRequestError as exc:
            raise AgentError(f"Anthropic rejected the request: {exc.message}") from exc
        except anthropic.APIStatusError as exc:
            raise AgentError(f"Anthropic error {exc.status_code}: {exc.message}",
                             transient=exc.status_code >= 500) from exc
        except anthropic.APIConnectionError as exc:
            raise AgentError(f"could not reach Anthropic: {exc}", transient=True) from exc

    def run(self, req: AgentRequest) -> AgentResult:
        ctx = req.ctx
        toolbox = ctx.hub.toolbox
        tools = [{"name": spec["name"], "description": spec["description"],
                  "input_schema": spec["parameters"],
                  # Large inputs (file contents) stream as they are written;
                  # ToolBox.call validates the input before running anything.
                  "eager_input_streaming": True}
                 for spec in toolbox.specs_for(ctx)]
        client = self._client()
        messages: list = [{"role": "user", "content": req.prompt}]
        limit = ctx.hub.cfg["limits"]["max_tool_iterations"]
        served_by = None
        for _ in range(limit):
            ctx.check()
            response = self._send(client, self._request_kwargs(req.system, messages, tools))
            served_by = response.model
            reason = response.stop_reason
            text = "".join(b.text for b in response.content if b.type == "text").strip()
            if reason == "end_turn":
                return AgentResult(text or "(no reply)", {"model": served_by})
            if reason == "pause_turn":
                messages.append({"role": "assistant", "content": response.content})
                continue
            if reason == "refusal":
                raise AgentError("Claude declined this request"
                                 + (f": {text}" if text else ""))
            if reason == "max_tokens":
                raise AgentError("Claude's reply was cut off at the output limit")
            if reason != "tool_use":
                raise AgentError(f"Claude stopped unexpectedly ({reason})")
            # Thinking blocks go back unchanged; the history is append-only.
            messages.append({"role": "assistant", "content": response.content})
            results = []
            for block in response.content:
                if block.type != "tool_use":
                    continue
                outcome = toolbox.call(block.name, block.input, ctx)
                content: list | str = outcome.text
                if outcome.image:
                    content = [
                        {"type": "text", "text": outcome.text},
                        {"type": "image", "source": {
                            "type": "base64", "media_type": outcome.image_type,
                            "data": base64.standard_b64encode(outcome.image).decode()}},
                    ]
                results.append({"type": "tool_result", "tool_use_id": block.id,
                                "content": content, "is_error": outcome.is_error})
            # All results for one assistant turn go back in a single message.
            messages.append({"role": "user", "content": results})
        raise AgentError(f"Claude used all {limit} tool rounds without finishing")

    def ping(self) -> str:
        client = self._client()
        kwargs = self._request_kwargs("", [{"role": "user", "content":
                                            "Reply with the single word: ready"}], [])
        kwargs.pop("system")
        kwargs["max_tokens"] = 2000
        kwargs["output_config"] = {"effort": "low"}
        response = self._send(client, kwargs)
        return "".join(b.text for b in response.content if b.type == "text").strip()
