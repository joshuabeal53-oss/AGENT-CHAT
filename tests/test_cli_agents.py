"""Claude Code and Codex adapters, driven against stand-in executables."""

import json
import os
import stat
import sys
import tempfile
import threading
import time
import unittest

from agentchat.agents.base import AgentError
from agentchat.agents.cli_agents import ClaudeCodeAgent, CodexAgent, GenericCLIAgent
from agentchat.server import HubServer

from .helpers import FakeAgent, make_cfg, _HUBS
from agentchat.orchestrator import Hub

FAKE_CLAUDE = r'''#!/usr/bin/env python3
import json, os, sys
prompt = sys.stdin.read()
mode = os.environ.get("FAKE_MODE", "ok")
record = {"argv": sys.argv[1:], "prompt": prompt,
          "env": {k: os.environ.get(k) for k in
                  ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "AGENTCHAT_TOKEN",
                   "AGENTCHAT_TASK", "AGENTCHAT_AGENT", "AGENTCHAT_URL")}}
open(os.environ["FAKE_RECORD"], "w").write(json.dumps(record))
if mode == "error":
    print(json.dumps({"type": "result", "is_error": True, "result": "Not logged in. Please run /login"}))
    sys.exit(1)
if mode == "ratelimit":
    sys.stderr.write("API Error: 529 overloaded, try again\n"); sys.exit(1)
if mode == "plain":
    print("just text, no json"); sys.exit(0)
if mode == "sleep":
    import time; time.sleep(30)
print(json.dumps({"type": "result", "subtype": "success", "is_error": False,
                  "result": "claude code finished", "session_id": "abc",
                  "total_cost_usd": 0.01, "permission_denials": []}))
'''

FAKE_CODEX = r'''#!/usr/bin/env python3
import json, os, subprocess, sys
args = sys.argv[1:]
prompt = sys.stdin.read()
open(os.environ["FAKE_RECORD"], "w").write(json.dumps({"argv": args, "prompt": prompt}))
out = args[args.index("-o") + 1]
mode = os.environ.get("FAKE_MODE", "ok")
if mode == "fail":
    sys.stderr.write("stream error: unexpected status 401 Unauthorized\n"); sys.exit(1)
reply = "codex finished"
if mode == "ask":
    done = subprocess.run([os.environ["FAKE_PYTHON"], "-m", "agentchat", "ask", "grok",
                           "which node version?"], capture_output=True, text=True,
                          cwd=os.environ["FAKE_REPO"])
    reply = "grok told me: " + done.stdout.strip() + done.stderr.strip()
open(out, "w").write(reply)
print("noise on stdout that is not the answer")
'''


def make_exe(folder, name, source):
    path = os.path.join(folder, name)
    with open(path, "w") as handle:
        handle.write(source)
    os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC)
    return path


class CLICase(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="agentchat-cli-")
        self.record = os.path.join(self.home, "record.json")
        os.environ["FAKE_RECORD"] = self.record
        os.environ["FAKE_MODE"] = "ok"
        os.environ["FAKE_PYTHON"] = sys.executable
        os.environ["FAKE_REPO"] = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        os.environ["OPENAI_API_KEY"] = "sk-should-not-leak"
        os.environ["ANTHROPIC_API_KEY"] = "sk-ant-should-not-leak"
        claude = make_exe(self.home, "claude", FAKE_CLAUDE)
        codex = make_exe(self.home, "codex", FAKE_CODEX)
        self.cfg = make_cfg(self.home, review="never", autonomy="full")
        self.cfg["agents"]["claude_code"]["command"] = claude
        self.cfg["agents"]["codex"]["command"] = codex
        agents = {
            "claude_code": ClaudeCodeAgent("claude_code", self.cfg["agents"]["claude_code"], self.cfg),
            "codex": CodexAgent("codex", self.cfg["agents"]["codex"], self.cfg),
            "grok": FakeAgent("grok", self.cfg["agents"]["grok"], self.cfg,
                              behaviour=lambda req: "v99", vendor="xai"),
            "claude": FakeAgent("claude", self.cfg["agents"]["claude"], self.cfg,
                                behaviour=lambda req: "VERDICT: APPROVE", vendor="anthropic"),
        }
        self.hub = Hub(self.cfg, agents=agents, store_path=":memory:")
        _HUBS.append(self.hub)

    def tearDown(self):
        for key in ("FAKE_RECORD", "FAKE_MODE", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
            os.environ.pop(key, None)

    def go(self, text, timeout=30):
        task = self.hub.submit(text)
        return self.hub.wait(task["id"], timeout)

    def recorded(self):
        with open(self.record) as handle:
            return json.load(handle)


class ClaudeCode(CLICase):
    def test_runs_and_parses_result(self):
        task = self.go("@claude_code fix the tests")
        self.assertEqual(task["status"], "done", task["error"])
        self.assertEqual(task["result"], "claude code finished")
        rec = self.recorded()
        self.assertIn("fix the tests", rec["prompt"])
        argv = rec["argv"]
        self.assertEqual(argv[:3], ["-p", "--output-format", "json"])
        self.assertIn("--append-system-prompt", argv)
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "bypassPermissions")

    def test_api_keys_are_not_passed_and_task_token_is(self):
        self.go("@claude_code fix the tests")
        env = self.recorded()["env"]
        self.assertIsNone(env["OPENAI_API_KEY"])
        self.assertIsNone(env["ANTHROPIC_API_KEY"])     # so it uses the subscription login
        self.assertTrue(env["AGENTCHAT_TOKEN"].startswith("tt_"))
        self.assertEqual(env["AGENTCHAT_AGENT"], "claude_code")

    def test_permission_flags_follow_autonomy_and_mode(self):
        self.hub.update_settings({"autonomy": "guarded"}, persist=False)
        self.go("@claude_code fix the tests")
        argv = self.recorded()["argv"]
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "auto")

        self.hub.update_settings({"autonomy": "readonly"}, persist=False)
        self.go("@claude_code fix the tests")
        argv = self.recorded()["argv"]
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "dontAsk")
        self.assertEqual(argv[argv.index("--allowedTools") + 1], "Read Glob Grep")

    def test_planner_mode_has_no_tools(self):
        result = self.hub._runs.setdefault("tplan", __import__("agentchat.orchestrator", fromlist=["TaskRun"]).TaskRun())
        self.hub.store._exec("INSERT INTO tasks VALUES(?,?,?,?,?,?,?,?,?)",
                             ("tplan", "x", "running", None, None, None, 0, 0, "{}"))
        self.hub.call_agent("claude_code", instruction="plan this", task_id="tplan",
                            mode="plan", raw_prompt=True)
        argv = self.recorded()["argv"]
        self.assertEqual(argv[argv.index("--tools") + 1], "")
        self.assertNotIn("--permission-mode", argv)

    def test_not_signed_in_gives_a_fix_hint(self):
        os.environ["FAKE_MODE"] = "error"
        task = self.go("@claude_code fix the tests")
        self.assertEqual(task["status"], "failed")
        self.assertIn("not signed in", task["error"])
        self.assertIn("/login", task["error"])

    def test_overload_is_retried(self):
        os.environ["FAKE_MODE"] = "ratelimit"
        task = self.go("@claude_code fix the tests")
        self.assertEqual(task["status"], "failed")
        self.assertEqual(self.hub.breakers["claude_code"].failures, 2)   # first try + 1 retry

    def test_plain_text_output_is_accepted(self):
        os.environ["FAKE_MODE"] = "plain"
        task = self.go("@claude_code fix the tests")
        self.assertEqual(task["result"], "just text, no json")

    def test_time_limit_and_cancel_kill_the_process(self):
        os.environ["FAKE_MODE"] = "sleep"
        self.cfg["agents"]["claude_code"]["timeout_s"] = 1
        started = time.monotonic()
        task = self.go("@claude_code fix the tests")
        self.assertEqual(task["status"], "failed")
        self.assertIn("stopped after 1s", task["error"])
        self.assertLess(time.monotonic() - started, 15)

        self.cfg["agents"]["claude_code"]["timeout_s"] = 60
        running = self.hub.submit("@claude_code fix the tests")
        time.sleep(1.0)
        self.hub.cancel(running["id"])
        self.assertEqual(self.hub.wait(running["id"], 15)["status"], "cancelled")


class Codex(CLICase):
    def test_runs_reads_last_message_and_sets_flags(self):
        task = self.go("@codex install ffmpeg")
        self.assertEqual(task["result"], "codex finished")       # not the stdout noise
        argv = self.recorded()["argv"]
        self.assertEqual(argv[0], "exec")
        self.assertIn("--skip-git-repo-check", argv)
        self.assertIn("--dangerously-bypass-approvals-and-sandbox", argv)
        self.assertEqual(argv[argv.index("-C") + 1], self.home)
        self.assertEqual(argv[-1], "-")
        self.assertIn("install ffmpeg", self.recorded()["prompt"])
        self.assertIn("You are Codex", self.recorded()["prompt"])

    def test_sandbox_follows_autonomy(self):
        self.hub.update_settings({"autonomy": "guarded"}, persist=False)
        self.go("@codex install ffmpeg")
        argv = self.recorded()["argv"]
        self.assertEqual(argv[argv.index("--sandbox") + 1], "workspace-write")
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", argv)
        self.hub.update_settings({"autonomy": "readonly"}, persist=False)
        self.go("@codex install ffmpeg")
        argv = self.recorded()["argv"]
        self.assertEqual(argv[argv.index("--sandbox") + 1], "read-only")

    def test_auth_failure(self):
        os.environ["FAKE_MODE"] = "fail"
        task = self.go("@codex install ffmpeg")
        self.assertEqual(task["status"], "failed")
        self.assertIn("codex login", task["error"])

    def test_missing_binary_is_reported_as_not_set_up(self):
        self.cfg["agents"]["codex"]["command"] = "/nonexistent/codex"
        ok, reason = self.hub.agents["codex"].available()
        self.assertFalse(ok)
        self.assertIn("not installed", reason)
        self.assertFalse(self.hub.router.usable("codex"))

    def test_codex_asks_grok_through_the_real_command_line(self):
        """codex (a process) -> `agentchat ask grok` -> HTTP -> hub -> grok."""
        server = HubServer(self.hub, "owner-token")
        thread = threading.Thread(target=server.serve_forever,
                                  kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        try:
            os.environ["FAKE_MODE"] = "ask"
            task = self.go("@codex set up node", timeout=60)
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(task["status"], "done", task["error"])
        self.assertEqual(task["result"], "grok told me: v99")
        trail = [(m["kind"], m["sender"], m["recipient"])
                 for m in self.hub.store.messages(task_id=task["id"])]
        self.assertIn(("ask", "codex", "grok"), trail)
        self.assertIn(("reply", "grok", "codex"), trail)


class SignInRoute(CLICase):
    """Claude and ChatGPT reached through the Claude Code / Codex sign-ins."""

    def setUp(self):
        super().setUp()
        # No API keys, and no `ant auth login` profile either.
        for key in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
            self._old = getattr(self, "_old", {})
            self._old[key] = os.environ.pop(key, None)
        self._old["HOME"] = os.environ.get("HOME")
        os.environ["HOME"] = self.home
        for name, command in (("claude", "claude"), ("chatgpt", "codex")):
            self.cfg["agents"][name]["login_command"] = os.path.join(self.home, command)

    def tearDown(self):
        super().tearDown()
        for key, value in self._old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def build(self):
        from agentchat.agents import build_agents
        return build_agents(self.cfg)

    def test_without_keys_both_use_the_sign_ins(self):
        agents = self.build()
        self.assertIsInstance(agents["claude"], ClaudeCodeAgent)
        self.assertIsInstance(agents["chatgpt"], CodexAgent)
        self.assertEqual(agents["claude"].via, "Claude Code sign-in")
        self.assertEqual(agents["chatgpt"].via, "Codex sign-in")
        self.assertEqual(agents["chatgpt"].label, "ChatGPT")
        self.assertEqual(agents["chatgpt"].available(), (True, ""))
        self.assertEqual(agents["chatgpt"].describe()["via"], "Codex sign-in")
        # The agents that were always command-line tools are unchanged.
        self.assertIsNone(agents["codex"].via)

    def test_a_stored_key_wins_in_auto_mode(self):
        from agentchat.agents.openai_api import OpenAICompatAgent
        from agentchat.agents.claude_api import ClaudeAgent
        os.environ["OPENAI_API_KEY"] = "sk-test"
        os.environ["ANTHROPIC_API_KEY"] = "sk-ant-test"
        agents = self.build()
        self.assertIsInstance(agents["chatgpt"], OpenAICompatAgent)
        self.assertIsInstance(agents["claude"], ClaudeAgent)
        self.assertIsNone(agents["chatgpt"].via)

    def test_connect_setting_forces_either_route(self):
        from agentchat.agents.openai_api import OpenAICompatAgent
        os.environ["OPENAI_API_KEY"] = "sk-test"
        self.cfg["agents"]["chatgpt"]["connect"] = "login"
        self.assertIsInstance(self.build()["chatgpt"], CodexAgent)
        del os.environ["OPENAI_API_KEY"]
        self.cfg["agents"]["chatgpt"]["connect"] = "api"
        agent = self.build()["chatgpt"]
        self.assertIsInstance(agent, OpenAICompatAgent)
        self.assertEqual(agent.available()[1],
                         "no API key: run `agentchat keys set OPENAI_API_KEY`")

    def test_neither_set_up_names_both_ways_to_fix_it(self):
        self.cfg["agents"]["chatgpt"]["login_command"] = "/nonexistent/codex"
        self.cfg["agents"]["claude"]["login_command"] = "/nonexistent/claude"
        agents = self.build()
        ok, reason = agents["chatgpt"].available()
        self.assertFalse(ok)
        self.assertIn("codex login", reason)
        self.assertIn("agentchat keys set OPENAI_API_KEY", reason)
        ok, reason = agents["claude"].available()
        self.assertFalse(ok)
        self.assertIn("/login", reason)
        self.assertIn("ant auth login", reason)

    def test_grok_has_no_sign_in_route(self):
        os.environ.pop("XAI_API_KEY", None)
        agent = self.build()["grok"]
        self.assertIsNone(agent.via)
        self.assertEqual(agent.available()[1],
                         "no API key: run `agentchat keys set XAI_API_KEY`")

    def test_bad_connect_value_is_rejected(self):
        from agentchat import config as config_mod
        self.cfg["agents"]["chatgpt"]["connect"] = "browser"
        with self.assertRaises(config_mod.ConfigError):
            config_mod.validate(self.cfg)

    def test_chatgpt_answers_through_codex_as_itself(self):
        agents = self.build()
        hub = Hub(self.cfg, agents={"chatgpt": agents["chatgpt"],
                                    "claude": agents["claude"]}, store_path=":memory:")
        _HUBS.append(hub)
        task = hub.submit("@chatgpt compare these two plans")
        task = hub.wait(task["id"], 30)
        self.assertEqual(task["status"], "done", task["error"])
        self.assertEqual(task["result"], "codex finished")
        rec = self.recorded()
        self.assertEqual(rec["argv"][0], "exec")
        self.assertNotIn("-m", rec["argv"])        # not the API's model name
        self.assertIn("You are ChatGPT", rec["prompt"])
        self.assertIn("compare these two plans", rec["prompt"])

    def test_claude_plans_and_answers_through_claude_code(self):
        agents = self.build()
        self.cfg["planning"] = "always"
        hub = Hub(self.cfg, agents={"claude": agents["claude"]}, store_path=":memory:")
        _HUBS.append(hub)
        task = hub.submit("write a short welcome note")
        task = hub.wait(task["id"], 30)
        self.assertEqual(task["status"], "done", task["error"])
        self.assertEqual(task["result"], "claude code finished")
        argv = self.recorded()["argv"]
        self.assertNotIn("--model", argv)
        self.assertEqual(self.recorded()["env"]["AGENTCHAT_AGENT"], "claude")


class Generic(CLICase):
    def test_custom_command_agent(self):
        cfg = {"type": "cli", "label": "Echo", "argv": ["/bin/cat"], "skills": {"quick": 1}}
        agent = GenericCLIAgent("echo", cfg, self.cfg)
        self.hub.agents["echo"] = agent
        self.hub.breakers["echo"] = self.hub.breakers["grok"].__class__(3, 1)
        self.hub._busy["echo"] = 0
        task = self.go("@echo repeat after me")
        self.assertIn("repeat after me", task["result"])
        self.assertEqual(GenericCLIAgent("x", {"type": "cli"}, self.cfg).available()[0], False)


if __name__ == "__main__":
    unittest.main()
