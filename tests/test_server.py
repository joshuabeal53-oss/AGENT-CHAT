import json
import threading
import time
import unittest
import urllib.error
import urllib.request

from agentchat.server import HubServer

from .helpers import make_hub


class ServerCase(unittest.TestCase):
    behaviours = None
    cfg_over = None

    def setUp(self):
        self.hub = make_hub(self.behaviours, cfg_over=self.cfg_over)
        self.token = "test-token-123"
        self.server = HubServer(self.hub, self.token)
        self.base = self.hub.url
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def call(self, path, body=None, token="", headers=None, raw=False):
        token = self.token if token == "" else token
        hdrs = {"Content-Type": "application/json"}
        if token:
            hdrs["Authorization"] = f"Bearer {token}"
        hdrs.update(headers or {})
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(self.base + path, data=data, headers=hdrs,
                                         method="POST" if data is not None else "GET")
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                payload = response.read()
                return response.status, (payload if raw else json.loads(payload)), response.headers
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read() or b"{}"), exc.headers


class Security(ServerCase):
    def test_api_needs_the_token(self):
        self.assertEqual(self.call("/api/state", token=None)[0], 401)
        self.assertEqual(self.call("/api/state", token="wrong")[0], 401)
        self.assertEqual(self.call("/api/send", {"text": "hi"}, token=None)[0], 401)
        self.assertEqual(self.call("/api/state")[0], 200)
        self.assertEqual(len(self.hub.store.list_tasks()), 0)

    def test_foreign_host_header_is_refused(self):
        # A website that points its own domain at 127.0.0.1 sends its own Host.
        status, body, _ = self.call("/api/state", headers={"Host": "evil.example.com"})
        self.assertEqual(status, 403)
        status, _, _ = self.call("/", headers={"Host": "evil.example.com"}, raw=False)
        self.assertEqual(status, 403)

    def test_cross_site_origin_is_refused(self):
        status, _, _ = self.call("/api/send", {"text": "hi"},
                                 headers={"Origin": "https://evil.example.com"})
        self.assertEqual(status, 403)
        status, _, _ = self.call("/api/state", headers={"Origin": self.base})
        self.assertEqual(status, 200)

    def test_page_is_served_with_a_strict_content_policy(self):
        status, body, headers = self.call("/", token=None, raw=True)
        self.assertEqual(status, 200)
        self.assertIn(b"Agent Chat", body)
        self.assertNotIn(self.token.encode(), body)
        policy = headers["Content-Security-Policy"]
        self.assertIn("script-src 'self'", policy)
        self.assertNotIn("unsafe-inline", policy)
        for asset in ("/app.js", "/style.css"):
            self.assertEqual(self.call(asset, token=None, raw=True)[0], 200)
        self.assertEqual(self.call("/../config.py", token=None)[0], 404)
        self.assertEqual(self.call("/api/health", token=None)[0], 200)

    def test_owner_token_cannot_use_the_agent_ask_route_and_vice_versa(self):
        self.assertEqual(self.call("/api/ask", {"agent": "grok", "message": "x"})[0], 401)
        task_token = self.hub.issue_task_token("t123", "codex", 0)
        self.assertEqual(self.call("/api/state", token=task_token)[0], 401)
        self.assertEqual(self.call("/api/settings", {"autonomy": "unrestricted"},
                                   token=task_token)[0], 401)

    def test_bad_requests(self):
        self.assertEqual(self.call("/api/send", {"text": "  "})[0], 400)
        self.assertEqual(self.call("/api/prompts/p00000000", {"decision": "maybe"})[0], 400)
        self.assertEqual(self.call("/api/nope")[0], 404)
        self.assertEqual(self.call("/api/messages?after=abc")[0], 400)


class Flow(ServerCase):
    def test_send_then_read_messages_and_task(self):
        status, task, _ = self.call("/api/send", {"text": "@grok hello"})
        self.assertEqual(status, 200)
        final = self.hub.wait(task["id"], 10)
        self.assertEqual(final["status"], "done")
        _, body, _ = self.call(f"/api/messages?after=0&task={task['id']}")
        texts = [m["text"] for m in body["messages"]]
        self.assertIn("grok did: hello", texts)
        _, one, _ = self.call(f"/api/tasks/{task['id']}")
        self.assertEqual(one["result"], "grok did: hello")
        _, state, _ = self.call("/api/state")
        self.assertEqual(len(state["agents"]), 6)
        self.assertEqual(state["settings"]["autonomy"], "full")

    def test_live_stream_delivers_events(self):
        request = urllib.request.Request(self.base + "/api/events",
                                         headers={"Authorization": f"Bearer {self.token}"})
        seen = []

        def reader():
            with urllib.request.urlopen(request, timeout=10) as stream:
                for raw in stream:
                    line = raw.decode().strip()
                    if line.startswith("data: "):
                        event = json.loads(line[6:])
                        seen.append(event)
                        if event["type"] == "task" and event["task"]["status"] == "done":
                            return

        thread = threading.Thread(target=reader, daemon=True)
        thread.start()
        time.sleep(0.3)
        self.call("/api/send", {"text": "@grok hello"})
        thread.join(10)
        self.assertFalse(thread.is_alive())
        types = {e["type"] for e in seen}
        self.assertTrue({"message", "task", "agent"} <= types, types)

    def test_settings_and_cancel_over_http(self):
        _, settings, _ = self.call("/api/settings", {"autonomy": "guarded"})
        self.assertEqual(settings["autonomy"], "guarded")
        self.assertEqual(self.hub.autonomy, "guarded")
        _, result, _ = self.call("/api/tasks/t00000000/cancel", {})
        self.assertFalse(result["cancelled"])


class AgentAsk(ServerCase):
    """An agent running in a shell asks a teammate through the HTTP route."""

    def setUp(self):
        test = self

        def codex(req):
            token = req.ctx.hub.issue_task_token(req.ctx.task_id, "codex", req.ctx.depth)
            # The request claims to be someone else; the token decides.
            status, body, _ = test.call("/api/ask", {"agent": "grok", "message": "node version?",
                                                     "caller": "claude", "task_id": "t999"},
                                        token=token)
            test.ask_status = status
            bad = test.call("/api/ask", {"agent": "nobody", "message": "x"}, token=token)
            test.bad = bad
            return f"grok said: {body.get('reply')}"

        self.behaviours = {"codex": codex, "grok": lambda req: "v99"}
        super().setUp()

    def test_ask_over_http_with_task_token(self):
        _, task, _ = self.call("/api/send", {"text": "@codex set up node"})
        final = self.hub.wait(task["id"], 15)
        self.assertEqual(final["result"], "grok said: v99")
        self.assertEqual(self.ask_status, 200)
        self.assertEqual(self.bad[0], 409)
        asks = [m for m in self.hub.store.messages(task_id=task["id"]) if m["kind"] == "ask"]
        self.assertEqual((asks[0]["sender"], asks[0]["recipient"]), ("codex", "grok"))
        # Tokens die with the task.
        self.assertEqual(self.hub._task_tokens, {})


class Approvals(ServerCase):
    cfg_over = {"autonomy": "guarded", "review": "never"}

    def setUp(self):
        def claude(req):
            result = req.ctx.hub.toolbox.call("run_shell", {"command": "rm nothing-here.txt"}, req.ctx)
            return result.text
        self.behaviours = {"claude": claude}
        super().setUp()

    def test_approve_over_http(self):
        _, task, _ = self.call("/api/send", {"text": "@claude clean up"})
        prompt = None
        for _ in range(100):
            prompts = self.call("/api/state")[1]["prompts"]
            if prompts:
                prompt = prompts[0]
                break
            time.sleep(0.05)
        self.assertIsNotNone(prompt)
        self.assertIn("deletes files", prompt["title"])
        self.assertIn("rm nothing-here.txt", prompt["detail"])
        status, resolved, _ = self.call(f"/api/prompts/{prompt['id']}",
                                        {"decision": "approved", "answer": ""})
        self.assertEqual(resolved["status"], "approved")
        final = self.hub.wait(task["id"], 10)
        self.assertIn("exit code", final["result"])


if __name__ == "__main__":
    unittest.main()
