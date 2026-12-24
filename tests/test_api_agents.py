"""Claude, ChatGPT and Grok adapters against stand-in HTTP services.

The real SDKs make real HTTP requests; only the far end is fake. This checks
what is sent on the wire and how each kind of reply is handled."""

import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from agentchat.agents.claude_api import ClaudeAgent
from agentchat.agents.openai_api import OpenAICompatAgent
from agentchat.orchestrator import Hub

from .helpers import FakeAgent, _HUBS, make_cfg


class Script(ThreadingHTTPServer):
    """Answers each POST with the next scripted reply and records the request."""

    daemon_threads = True

    def __init__(self, replies):
        super().__init__(("127.0.0.1", 0), ScriptHandler)
        self.replies = list(replies)
        self.requests = []
        threading.Thread(target=self.serve_forever, kwargs={"poll_interval": 0.05},
                         daemon=True).start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server_address[1]}"


class ScriptHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_POST(self):
        size = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(size) or b"{}")
        self.server.requests.append({"path": self.path, "body": body,
                                     "headers": {k.lower(): v for k, v in self.headers.items()}})
        status, kind, payload = self.server.replies.pop(0)
        data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/event-stream" if kind == "sse"
                         else "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


# ----------------------------------------------------------- Anthropic
def sse(blocks, stop_reason, model="claude-opus-5-6"):
    events = [("message_start", {"type": "message_start", "message": {
        "id": "msg_1", "type": "message", "role": "assistant", "model": model,
        "content": [], "stop_reason": None, "stop_sequence": None,
        "usage": {"input_tokens": 10, "output_tokens": 0}}})]
    for index, block in enumerate(blocks):
        if block["type"] == "text":
            start = {"type": "text", "text": ""}
            delta = {"type": "text_delta", "text": block["text"]}
        else:
            start = {"type": "tool_use", "id": block["id"], "name": block["name"], "input": {}}
            delta = {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}
        events.append(("content_block_start", {"type": "content_block_start",
                                               "index": index, "content_block": start}))
        events.append(("content_block_delta", {"type": "content_block_delta",
                                               "index": index, "delta": delta}))
        events.append(("content_block_stop", {"type": "content_block_stop", "index": index}))
    events.append(("message_delta", {"type": "message_delta",
                                     "delta": {"stop_reason": stop_reason, "stop_sequence": None},
                                     "usage": {"output_tokens": 7}}))
    events.append(("message_stop", {"type": "message_stop"}))
    text = "".join(f"event: {name}\ndata: {json.dumps(data)}\n\n" for name, data in events)
    return (200, "sse", text.encode())


def api_error(status, kind, message):
    return (status, "json", {"type": "error", "error": {"type": kind, "message": message}})


class APICase(unittest.TestCase):
    agent_name = "claude"

    def start(self, replies, autonomy="full", **agent_over):
        self.server = Script(replies)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.server.server_close)
        home = tempfile.mkdtemp(prefix="agentchat-api-")
        self.home = home
        cfg = make_cfg(home, review="never", autonomy=autonomy, planning="never")
        agent_cfg = cfg["agents"][self.agent_name]
        agent_cfg.update({"base_url": self.server.url, "max_retries": 0})
        agent_cfg.update(agent_over)
        agents = {self.agent_name: self.build(agent_cfg, cfg)}
        for other in ("codex", "claude_code"):
            if other != self.agent_name:
                agents[other] = FakeAgent(other, cfg["agents"][other], cfg,
                                          behaviour=lambda req: "helper says 42")
        self.hub = Hub(cfg, agents=agents, store_path=":memory:")
        _HUBS.append(self.hub)

    def go(self, text):
        task = self.hub.submit(f"@{self.agent_name} {text}")
        return self.hub.wait(task["id"], 30)

    def setUp(self):
        self._saved = {k: os.environ.get(k) for k in
                       ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "XAI_API_KEY")}
        os.environ["ANTHROPIC_API_KEY"] = "sk-ant-test"
        os.environ["OPENAI_API_KEY"] = "sk-openai-test"
        os.environ["XAI_API_KEY"] = "xai-test"

    def tearDown(self):
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


class Claude(APICase):
    def build(self, agent_cfg, cfg):
        return ClaudeAgent("claude", agent_cfg, cfg)

    def test_tool_loop_end_to_end(self):
        self.start([
            sse([{"type": "text", "text": "Checking."},
                 {"type": "tool_use", "id": "toolu_1", "name": "run_shell",
                  "input": {"command": "echo hello-from-tool"}}], "tool_use"),
            sse([{"type": "text", "text": "The command printed hello-from-tool."}], "end_turn"),
        ])
        task = self.go("run the check")
        self.assertEqual(task["status"], "done", task["error"])
        self.assertEqual(task["result"], "The command printed hello-from-tool.")

        first, second = self.server.requests
        self.assertTrue(first["path"].startswith("/v1/messages"))
        sent_key = first["headers"].get("x-api-key") or first["headers"]["authorization"]
        self.assertIn("sk-ant-test", sent_key)       # how it is sent is the SDK's business
        self.assertIn("server-side-fallback-2026-07-01", first["headers"]["anthropic-beta"])
        body = first["body"]
        self.assertEqual(body["model"], "claude-opus-5-6")
        self.assertEqual(body["thinking"], {"type": "adaptive"})
        self.assertEqual(body["output_config"], {"effort": "high"})
        self.assertEqual(body["fallbacks"], "default")
        self.assertEqual(body["cache_control"], {"type": "ephemeral"})
        self.assertTrue(body["stream"])
        self.assertNotIn("temperature", body)
        names = [t["name"] for t in body["tools"]]
        self.assertIn("run_shell", names)
        self.assertIn("ask_agent", names)
        self.assertTrue(all(t["eager_input_streaming"] for t in body["tools"]))
        self.assertIn("run the check", json.dumps(body["messages"]))

        # Second request: the assistant turn is replayed, then one user
        # message carrying the tool result.
        messages = second["body"]["messages"]
        self.assertEqual([m["role"] for m in messages], ["user", "assistant", "user"])
        self.assertEqual(messages[1]["content"][1]["type"], "tool_use")
        result = messages[2]["content"][0]
        self.assertEqual(result["type"], "tool_result")
        self.assertEqual(result["tool_use_id"], "toolu_1")
        self.assertIn("hello-from-tool", json.dumps(result["content"]))
        self.assertFalse(result["is_error"])
        # The system prompt and tools are byte-identical, so the cache holds.
        self.assertEqual(first["body"]["system"], second["body"]["system"])
        self.assertEqual(first["body"]["tools"], second["body"]["tools"])

    def test_two_tools_in_one_turn_go_back_in_one_message(self):
        self.start([
            sse([{"type": "tool_use", "id": "toolu_a", "name": "run_shell",
                  "input": {"command": "echo one"}},
                 {"type": "tool_use", "id": "toolu_b", "name": "ask_agent",
                  "input": {"agent": "codex", "message": "what is the answer?"}}], "tool_use"),
            sse([{"type": "text", "text": "done"}], "end_turn"),
        ])
        task = self.go("do two things")
        self.assertEqual(task["status"], "done", task["error"])
        results = self.server.requests[1]["body"]["messages"][2]["content"]
        self.assertEqual([r["tool_use_id"] for r in results], ["toolu_a", "toolu_b"])
        self.assertIn("helper says 42", json.dumps(results[1]["content"]))

    def test_bad_tool_input_is_reported_back_not_run(self):
        self.start([
            sse([{"type": "tool_use", "id": "toolu_1", "name": "run_shell",
                  "input": {"cmd": "echo should-not-run"}}], "tool_use"),
            sse([{"type": "text", "text": "ok"}], "end_turn"),
        ])
        self.go("x")
        result = self.server.requests[1]["body"]["messages"][2]["content"][0]
        self.assertTrue(result["is_error"])
        self.assertNotIn("should-not-run\n", json.dumps(result["content"]))
        self.assertEqual(self.hub.store.audit_log(), [])

    def test_read_only_level_blocks_a_write(self):
        target = os.path.join(tempfile.mkdtemp(), "x.txt")
        self.start([
            sse([{"type": "tool_use", "id": "toolu_1", "name": "write_file",
                  "input": {"path": target, "content": "hi"}}], "tool_use"),
            sse([{"type": "text", "text": "could not write"}], "end_turn"),
        ], autonomy="readonly")
        self.go("write it")
        self.assertFalse(os.path.exists(target))
        result = self.server.requests[1]["body"]["messages"][2]["content"][0]
        self.assertTrue(result["is_error"])

    def test_refusal_is_reported(self):
        self.start([sse([], "refusal")])
        task = self.go("x")
        self.assertEqual(task["status"], "failed")
        self.assertIn("declined", task["error"])

    def test_cut_off_reply_is_an_error_not_an_answer(self):
        self.start([sse([{"type": "text", "text": "half an ans"}], "max_tokens")])
        task = self.go("x")
        self.assertEqual(task["status"], "failed")
        self.assertIn("cut off", task["error"])

    def test_bad_credentials_give_a_fix_hint_and_no_retry(self):
        self.start([api_error(401, "authentication_error", "invalid x-api-key")])
        task = self.go("x")
        self.assertEqual(task["status"], "failed")
        self.assertIn("ant auth login", task["error"])
        self.assertEqual(len(self.server.requests), 1)

    def test_server_trouble_is_retried_then_succeeds(self):
        self.start([api_error(529, "overloaded_error", "Overloaded"),
                    sse([{"type": "text", "text": "back"}], "end_turn")])
        task = self.go("x")
        self.assertEqual(task["status"], "done", task["error"])
        self.assertEqual(task["result"], "back")
        self.assertEqual(len(self.server.requests), 2)

    def test_fallbacks_can_be_switched_off(self):
        self.start([sse([{"type": "text", "text": "ok"}], "end_turn")], fallbacks=False)
        self.go("x")
        request = self.server.requests[0]
        self.assertNotIn("fallbacks", request["body"])
        self.assertNotIn("server-side-fallback", request["headers"].get("anthropic-beta", ""))


# ------------------------------------------------- OpenAI-compatible
def chat_reply(content=None, tool_calls=None, finish="stop", model="grok-test"):
    message = {"role": "assistant", "content": content}
    if tool_calls:
        message["tool_calls"] = [{"id": cid, "type": "function",
                                  "function": {"name": name, "arguments": json.dumps(args)}}
                                 for cid, name, args in tool_calls]
    return (200, "json", {"id": "chatcmpl-1", "object": "chat.completion", "created": 1,
                          "model": model, "choices": [{"index": 0, "message": message,
                                                       "finish_reason": finish}],
                          "usage": {"prompt_tokens": 1, "completion_tokens": 1,
                                    "total_tokens": 2}})


def responses_reply(rid, text=None, calls=None, status="completed", model="gpt-test"):
    output = []
    for call_id, name, args in calls or []:
        output.append({"type": "function_call", "id": "fc_" + call_id, "call_id": call_id,
                       "name": name, "arguments": json.dumps(args), "status": "completed"})
    if text is not None:
        output.append({"type": "message", "id": "msg_1", "role": "assistant",
                       "status": "completed",
                       "content": [{"type": "output_text", "text": text, "annotations": []}]})
    return (200, "json", {"id": rid, "object": "response", "created_at": 1, "status": status,
                          "model": model, "output": output, "parallel_tool_calls": True,
                          "tool_choice": "auto", "tools": []})


class GrokChat(APICase):
    agent_name = "grok"

    def build(self, agent_cfg, cfg):
        return OpenAICompatAgent("grok", agent_cfg, cfg)

    def test_defaults_point_at_xai(self):
        cfg = make_cfg(tempfile.mkdtemp())
        agent = OpenAICompatAgent("grok", cfg["agents"]["grok"], cfg)
        self.assertEqual(agent.vendor, "xai")
        self.assertEqual(agent.api, "chat")
        self.assertEqual(agent.key_env, "XAI_API_KEY")
        self.assertEqual(str(agent._client().base_url), "https://api.x.ai/v1/")

    def test_tool_loop(self):
        self.start([
            chat_reply(tool_calls=[("call_1", "run_shell", {"command": "echo from-grok"})],
                       finish="tool_calls"),
            chat_reply("It printed from-grok."),
        ], vendor="xai")
        task = self.go("what's trending")
        self.assertEqual(task["status"], "done", task["error"])
        self.assertEqual(task["result"], "It printed from-grok.")
        first, second = self.server.requests
        self.assertEqual(first["path"], "/chat/completions")
        self.assertEqual(first["headers"]["authorization"], "Bearer xai-test")
        self.assertEqual(first["body"]["model"], self.hub.cfg["agents"]["grok"]["model"])
        self.assertEqual(first["body"]["messages"][0]["role"], "system")
        self.assertEqual(first["body"]["tools"][0]["type"], "function")
        roles = [m["role"] for m in second["body"]["messages"]]
        self.assertEqual(roles, ["system", "user", "assistant", "tool"])
        tool_message = second["body"]["messages"][3]
        self.assertEqual(tool_message["tool_call_id"], "call_1")
        self.assertIn("from-grok", tool_message["content"])

    def test_arguments_that_are_not_json(self):
        bad = chat_reply(tool_calls=[("call_1", "run_shell", {})], finish="tool_calls")
        bad[2]["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"] = "{oops"
        self.start([bad, chat_reply("ok")], vendor="xai")
        self.go("x")
        self.assertIn("not valid JSON",
                      self.server.requests[1]["body"]["messages"][3]["content"])

    def test_wrong_key(self):
        self.start([(401, "json", {"error": {"message": "bad key", "type": "invalid"}})],
                   vendor="xai")
        task = self.go("x")
        self.assertEqual(task["status"], "failed")
        self.assertIn("agentchat keys set XAI_API_KEY", task["error"])

    def test_unknown_model_points_at_the_config_setting(self):
        self.start([(404, "json", {"error": {"message": "model not found", "type": "x"}})],
                   vendor="xai")
        task = self.go("x")
        self.assertIn("agents.grok.model", task["error"])
        self.assertEqual(len(self.server.requests), 1)

    def test_cut_off_reply(self):
        self.start([chat_reply("half", finish="length")], vendor="xai")
        task = self.go("x")
        self.assertIn("cut off", task["error"])


class ChatGPTResponses(APICase):
    agent_name = "chatgpt"

    def build(self, agent_cfg, cfg):
        return OpenAICompatAgent("chatgpt", agent_cfg, cfg)

    def test_tool_loop_uses_previous_response_id(self):
        self.start([
            responses_reply("resp_1", calls=[("call_9", "run_shell",
                                              {"command": "echo from-chatgpt"})]),
            responses_reply("resp_2", text="It printed from-chatgpt."),
        ])
        task = self.go("look this up")
        self.assertEqual(task["status"], "done", task["error"])
        self.assertEqual(task["result"], "It printed from-chatgpt.")
        first, second = self.server.requests
        self.assertEqual(first["path"], "/responses")
        self.assertEqual(first["headers"]["authorization"], "Bearer sk-openai-test")
        self.assertIn("instructions", first["body"])
        self.assertEqual(first["body"]["tools"][0]["type"], "function")
        self.assertNotIn("previous_response_id", first["body"])
        self.assertEqual(second["body"]["previous_response_id"], "resp_1")
        item = second["body"]["input"][0]
        self.assertEqual(item["type"], "function_call_output")
        self.assertEqual(item["call_id"], "call_9")
        self.assertIn("from-chatgpt", item["output"])

    def test_incomplete_reply_is_an_error(self):
        reply = responses_reply("resp_1", text="half", status="incomplete")
        reply[2]["incomplete_details"] = {"reason": "max_output_tokens"}
        self.start([reply])
        task = self.go("x")
        self.assertEqual(task["status"], "failed")
        self.assertIn("incomplete", task["error"])

    def test_rate_limit_is_retried(self):
        self.start([(429, "json", {"error": {"message": "slow down", "type": "rate"}}),
                    responses_reply("resp_1", text="ok now")])
        task = self.go("x")
        self.assertEqual(task["result"], "ok now")

    def test_missing_key_means_not_set_up(self):
        self.start([])
        del os.environ["OPENAI_API_KEY"]
        ok, reason = self.hub.agents["chatgpt"].available()
        self.assertFalse(ok)
        self.assertIn("agentchat keys set OPENAI_API_KEY", reason)
        task = self.go("x")
        self.assertEqual(task["status"], "failed")
        self.assertEqual(self.server.requests, [])


if __name__ == "__main__":
    unittest.main()
