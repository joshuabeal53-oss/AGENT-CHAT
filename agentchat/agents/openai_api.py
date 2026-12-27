"""ChatGPT (OpenAI) and Grok (xAI) through the OpenAI SDK.

Both vendors speak the same two wire formats. `"api": "responses"` uses the
Responses API; `"api": "chat"` uses Chat Completions. Pick per agent in
config.json. Tool calls go through the hub's approval and audit step."""

from __future__ import annotations

import base64
import json
import os

import openai

from .base import Agent, AgentError, AgentRequest, AgentResult


class OpenAICompatAgent(Agent):
    type = "openai"
    uses_hub_tools = True

    def __init__(self, name: str, cfg: dict, settings: dict):
        super().__init__(name, cfg, settings)
        self.key_env = cfg.get("api_key_env") or "OPENAI_API_KEY"
        base = (cfg.get("base_url") or "").lower()
        self.vendor = cfg.get("vendor") or ("xai" if "x.ai" in base else
                                            "openai" if not base else base)
        self.api = cfg.get("api") or "responses"

    def available(self) -> tuple[bool, str]:
        if os.environ.get(self.key_env):
            return True, ""
        other = self.sign_in_option()
        return False, ("no API key: " + (f"{other}, or " if other else "")
                       + f"run `agentchat keys set {self.key_env}`")

    def _client(self) -> openai.OpenAI:
        return openai.OpenAI(api_key=os.environ.get(self.key_env),
                             base_url=self.cfg.get("base_url") or None,
                             timeout=float(self.cfg.get("request_timeout_s") or 900),
                             max_retries=int(self.cfg.get("max_retries", 2)))

    def _call(self, fn, **kwargs):
        who = self.label
        try:
            return fn(**kwargs)
        except openai.AuthenticationError as exc:
            raise AgentError(f"{who}: the API key was rejected",
                             hint=f"run `agentchat keys set {self.key_env}`") from exc
        except openai.PermissionDeniedError as exc:
            raise AgentError(f"{who}: access denied: {exc.message}") from exc
        except openai.NotFoundError as exc:
            raise AgentError(
                f"{who}: model {kwargs.get('model')!r} or the {self.api} API was "
                f"not found: {exc.message}",
                hint=f"fix agents.{self.name}.model (or .api) in config.json") from exc
        except openai.RateLimitError as exc:
            raise AgentError(f"{who}: rate limit or quota reached: {exc.message}",
                             transient=True) from exc
        except openai.BadRequestError as exc:
            raise AgentError(f"{who}: request rejected: {exc.message}") from exc
        except openai.APITimeoutError as exc:
            raise AgentError(f"{who}: the request timed out", transient=True) from exc
        except openai.APIStatusError as exc:
            raise AgentError(f"{who}: error {exc.status_code}: {exc.message}",
                             transient=exc.status_code >= 500) from exc
        except openai.APIConnectionError as exc:
            raise AgentError(f"{who}: could not connect: {exc}", transient=True) from exc

    @staticmethod
    def _parse_args(raw: str | None):
        try:
            return json.loads(raw or "{}")
        except json.JSONDecodeError:
            return None

    @staticmethod
    def _data_url(outcome) -> str:
        return (f"data:{outcome.image_type};base64,"
                + base64.standard_b64encode(outcome.image).decode())

    def run(self, req: AgentRequest) -> AgentResult:
        if self.api == "chat":
            return self._run_chat(req)
        return self._run_responses(req)

    # ------------------------------------------------- Chat Completions
    def _run_chat(self, req: AgentRequest) -> AgentResult:
        ctx = req.ctx
        toolbox = ctx.hub.toolbox
        tools = [{"type": "function", "function": {
            "name": s["name"], "description": s["description"],
            "parameters": s["parameters"]}} for s in toolbox.specs_for(ctx)]
        client = self._client()
        messages: list = [{"role": "system", "content": req.system},
                          {"role": "user", "content": req.prompt}]
        limit = ctx.hub.cfg["limits"]["max_tool_iterations"]
        for _ in range(limit):
            ctx.check()
            kwargs: dict = {"model": self.cfg["model"], "messages": messages}
            if tools:
                kwargs["tools"] = tools
            response = self._call(client.chat.completions.create, **kwargs)
            choice = response.choices[0]
            message = choice.message
            if not message.tool_calls:
                if choice.finish_reason == "length":
                    raise AgentError(f"{self.label}'s reply was cut off at the output limit")
                if choice.finish_reason == "content_filter":
                    raise AgentError(f"{self.label} declined this request")
                text = (message.content or getattr(message, "refusal", None) or "").strip()
                return AgentResult(text or "(no reply)", {"model": response.model})
            messages.append({
                "role": "assistant", "content": message.content or "",
                "tool_calls": [{"id": c.id, "type": "function",
                                "function": {"name": c.function.name,
                                             "arguments": c.function.arguments}}
                               for c in message.tool_calls]})
            pictures = []
            for call in message.tool_calls:
                args = self._parse_args(call.function.arguments)
                if args is None:
                    text = "Invalid input: the arguments were not valid JSON."
                else:
                    outcome = toolbox.call(call.function.name, args, ctx)
                    text = outcome.text
                    if outcome.image:
                        pictures.append(outcome)
                messages.append({"role": "tool", "tool_call_id": call.id,
                                 "content": text})
            for outcome in pictures:
                # Tool messages cannot carry images, so the picture follows.
                messages.append({"role": "user", "content": [
                    {"type": "text", "text": "The screenshot you just took:"},
                    {"type": "image_url", "image_url": {"url": self._data_url(outcome)}}]})
        raise AgentError(f"{self.label} used all {limit} tool rounds without finishing")

    # ------------------------------------------------------- Responses
    def _run_responses(self, req: AgentRequest) -> AgentResult:
        ctx = req.ctx
        toolbox = ctx.hub.toolbox
        tools = [{"type": "function", "name": s["name"],
                  "description": s["description"], "parameters": s["parameters"],
                  "strict": False} for s in toolbox.specs_for(ctx)]
        client = self._client()
        next_input: list = [{"role": "user", "content": req.prompt}]
        previous = None
        limit = ctx.hub.cfg["limits"]["max_tool_iterations"]
        for _ in range(limit):
            ctx.check()
            kwargs: dict = {"model": self.cfg["model"], "instructions": req.system,
                            "input": next_input}
            if tools:
                kwargs["tools"] = tools
            if previous:
                # The API keeps the conversation; only new items are sent.
                kwargs["previous_response_id"] = previous
            if self.cfg.get("effort"):
                kwargs["reasoning"] = {"effort": self.cfg["effort"]}
            response = self._call(client.responses.create, **kwargs)
            previous = response.id
            calls = [item for item in response.output if item.type == "function_call"]
            if not calls:
                if response.status == "incomplete":
                    why = getattr(response.incomplete_details, "reason", "unknown")
                    raise AgentError(f"{self.label}'s reply was incomplete ({why})")
                text = (response.output_text or "").strip()
                if not text:
                    for item in response.output:
                        for part in getattr(item, "content", None) or []:
                            if getattr(part, "type", "") == "refusal":
                                raise AgentError(f"{self.label} declined: {part.refusal}")
                return AgentResult(text or "(no reply)", {"model": response.model})
            next_input = []
            pictures = []
            for call in calls:
                args = self._parse_args(call.arguments)
                if args is None:
                    text = "Invalid input: the arguments were not valid JSON."
                else:
                    outcome = toolbox.call(call.name, args, ctx)
                    text = outcome.text
                    if outcome.image:
                        pictures.append(outcome)
                next_input.append({"type": "function_call_output",
                                   "call_id": call.call_id, "output": text})
            for outcome in pictures:
                next_input.append({"role": "user", "content": [
                    {"type": "input_text", "text": "The screenshot you just took:"},
                    {"type": "input_image", "image_url": self._data_url(outcome)}]})
        raise AgentError(f"{self.label} used all {limit} tool rounds without finishing")

    def ping(self) -> str:
        client = self._client()
        ask = "Reply with the single word: ready"
        if self.api == "chat":
            response = self._call(client.chat.completions.create,
                                  model=self.cfg["model"],
                                  messages=[{"role": "user", "content": ask}])
            return (response.choices[0].message.content or "").strip()
        response = self._call(client.responses.create, model=self.cfg["model"],
                              input=ask)
        return (response.output_text or "").strip()

    def list_models(self) -> list[str]:
        client = self._client()
        return sorted(m.id for m in self._call(client.models.list))
