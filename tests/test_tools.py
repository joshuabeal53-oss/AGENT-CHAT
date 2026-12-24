import os
import unittest
from pathlib import Path

from agentchat.tools import TOOL_SPECS, validate_args

from .helpers import answer_prompts, make_hub, run


def with_tools(fn, autonomy="full", cfg_over=None, agent="claude"):
    """Run fn(ctx, toolbox) inside a real task and return (hub, task, value)."""
    box = {}

    def behaviour(req):
        box["value"] = fn(req.ctx, req.ctx.hub.toolbox)
        return "done"

    over = {"autonomy": autonomy, "review": "never"}
    over.update(cfg_over or {})
    hub = make_hub({agent: behaviour}, cfg_over=over)
    task = run(hub, f"@{agent} go")
    assert task["status"] == "done", task
    return hub, task, box["value"]


class Shell(unittest.TestCase):
    def test_runs_and_reports_exit_code(self):
        hub, task, out = with_tools(lambda ctx, t: (
            t.call("run_shell", {"command": "echo hello && exit 3"}, ctx), ctx.actions))
        result, actions = out
        self.assertIn("hello", result.text)
        self.assertIn("exit code 3", result.text)
        self.assertTrue(result.is_error)
        self.assertEqual(actions, 1)
        log = hub.store.audit_log()
        self.assertEqual(log[0]["tool"], "run_shell")
        self.assertEqual(log[0]["decision"], "allowed")
        self.assertTrue(any(m["kind"] == "tool" and "echo hello" in m["text"]
                            for m in hub.store.messages(task_id=task["id"])))

    def test_read_only_command_is_not_counted_as_a_change(self):
        _, _, actions = with_tools(lambda ctx, t: (
            t.call("run_shell", {"command": "ls"}, ctx), ctx.actions)[1])
        self.assertEqual(actions, 0)

    def test_api_keys_are_hidden_from_commands(self):
        os.environ["OPENAI_API_KEY"] = "sk-test-secret"
        try:
            _, _, result = with_tools(lambda ctx, t: t.call(
                "run_shell", {"command": "echo key=[$OPENAI_API_KEY]"}, ctx))
        finally:
            del os.environ["OPENAI_API_KEY"]
        self.assertIn("key=[]", result.text)

    def test_timeout_stops_the_command(self):
        _, _, result = with_tools(lambda ctx, t: t.call(
            "run_shell", {"command": "sleep 20", "timeout_s": 1}, ctx))
        self.assertIn("time limit", result.text)

    def test_long_output_is_clipped_with_a_note(self):
        _, _, result = with_tools(
            lambda ctx, t: t.call("run_shell", {"command": "seq 1 20000"}, ctx),
            cfg_over={"limits": {"tool_output_chars": 2000}})
        self.assertIn("left out of the middle", result.text)
        self.assertIn("20000", result.text)           # the tail survives
        self.assertLess(len(result.text), 2400)


class Gating(unittest.TestCase):
    def test_full_mode_runs_risky_without_asking(self):
        def fn(ctx, t):
            path = os.path.join(ctx.hub.workdir, "victim.txt")
            Path(path).write_text("x")
            result = t.call("run_shell", {"command": f"rm {path}"}, ctx)
            return result, os.path.exists(path)
        hub, _, (result, exists) = with_tools(fn, autonomy="full")
        self.assertFalse(exists)
        self.assertEqual(hub.store.pending_prompts(), [])

    def test_full_mode_still_pauses_on_catastrophic(self):
        def fn(ctx, t):
            thread = answer_prompts(ctx.hub, "denied", "no way")
            result = t.call("run_shell", {"command": "csrutil status"}, ctx)
            thread.join(5)
            return result
        hub, _, result = with_tools(fn, autonomy="full")
        self.assertTrue(result.is_error)
        self.assertIn("declined", result.text)
        self.assertIn("no way", result.text)
        self.assertEqual(hub.store.audit_log()[0]["decision"], "user denied")

    def test_unrestricted_never_asks(self):
        hub, _, result = with_tools(
            lambda ctx, t: t.call("run_shell", {"command": "csrutil status"}, ctx),
            autonomy="unrestricted")
        self.assertIn("exit code", result.text)       # it ran (and was not found)
        self.assertEqual(hub.store.audit_log()[0]["decision"], "allowed")

    def test_guarded_asks_and_respects_the_answer(self):
        def fn(ctx, t):
            path = os.path.join(ctx.hub.workdir, "victim.txt")
            Path(path).write_text("x")
            thread = answer_prompts(ctx.hub, "denied")
            denied = t.call("run_shell", {"command": f"rm {path}"}, ctx)
            thread.join(5)
            still_there = os.path.exists(path)
            thread = answer_prompts(ctx.hub, "approved")
            approved = t.call("run_shell", {"command": f"rm {path}"}, ctx)
            thread.join(5)
            return denied, still_there, approved, os.path.exists(path)
        _, _, (denied, still_there, approved, exists) = with_tools(fn, autonomy="guarded")
        self.assertTrue(denied.is_error)
        self.assertTrue(still_there)
        self.assertFalse(approved.is_error)
        self.assertFalse(exists)

    def test_unanswered_approval_expires(self):
        _, _, result = with_tools(
            lambda ctx, t: t.call("run_shell", {"command": "rm nothing.txt"}, ctx),
            autonomy="guarded", cfg_over={"limits": {"approval_timeout_s": 0.4}})
        self.assertIn("did not answer", result.text)

    def test_readonly_blocks_changes_but_allows_looking(self):
        def fn(ctx, t):
            target = os.path.join(ctx.hub.workdir, "new.txt")
            write = t.call("write_file", {"path": target, "content": "x"}, ctx)
            shell = t.call("run_shell", {"command": "touch other.txt"}, ctx)
            look = t.call("run_shell", {"command": "ls"}, ctx)
            return write, shell, look, os.path.exists(target)
        _, _, (write, shell, look, exists) = with_tools(fn, autonomy="readonly")
        self.assertTrue(write.is_error and shell.is_error)
        self.assertFalse(look.is_error)
        self.assertFalse(exists)


class Files(unittest.TestCase):
    def test_write_read_append_and_paging(self):
        def fn(ctx, t):
            a = t.call("write_file", {"path": "sub/dir/note.txt", "content": "abc" * 1000}, ctx)
            b = t.call("write_file", {"path": "sub/dir/note.txt", "content": "END", "append": True}, ctx)
            first = t.call("read_file", {"path": "sub/dir/note.txt"}, ctx)
            rest = t.call("read_file", {"path": "sub/dir/note.txt", "offset": 2000}, ctx)
            missing = t.call("read_file", {"path": "nope.txt"}, ctx)
            return a, b, first, rest, missing, ctx.actions
        _, _, (a, b, first, rest, missing, actions) = with_tools(
            fn, cfg_over={"limits": {"tool_output_chars": 2000}})
        self.assertIn("Created", a.text)
        self.assertIn("Appended", b.text)
        self.assertIn("offset=2000", first.text)
        self.assertTrue(rest.text.endswith("END"))
        self.assertTrue(missing.is_error)
        self.assertEqual(actions, 2)


class Validation(unittest.TestCase):
    def test_bad_input_is_refused_before_anything_runs(self):
        spec = {s["name"]: s for s in TOOL_SPECS}
        self.assertIsNone(validate_args(spec["run_shell"], {"command": "ls", "timeout_s": 5}))
        self.assertIn("missing", validate_args(spec["run_shell"], {}))
        self.assertIn("unknown", validate_args(spec["run_shell"], {"command": "ls", "x": 1}))
        self.assertIn("string", validate_args(spec["run_shell"], {"command": 5}))
        self.assertIn("integer", validate_args(spec["run_shell"], {"command": "ls", "timeout_s": True}))
        self.assertIn("one of", validate_args(spec["applescript"], {"script": "x", "language": "perl"}))
        self.assertIn("object", validate_args(spec["run_shell"], "ls"))
        _, _, (truncated, unknown) = with_tools(lambda ctx, t: (
            t.call("write_file", {"path": "x.txt"}, ctx), t.call("nope", {}, ctx)))
        self.assertTrue(truncated.is_error and unknown.is_error)

    def test_tool_list_depends_on_mode(self):
        def fn(ctx, t):
            work = [s["name"] for s in t.specs_for(ctx)]
            ctx.mode = "review"
            review = [s["name"] for s in t.specs_for(ctx)]
            ctx.mode = "plan"
            plan = t.specs_for(ctx)
            ctx.mode = "work"
            return work, review, plan
        _, _, (work, review, plan) = with_tools(fn)
        self.assertIn("ask_agent", work)
        self.assertNotIn("ask_agent", review)
        self.assertEqual(plan, [])

    def test_ask_agent_tool(self):
        hub, _, result = with_tools(lambda ctx, t: t.call(
            "ask_agent", {"agent": "grok", "message": "status?"}, ctx))
        self.assertEqual(result.text, "grok did: status?")
        _, _, bad = with_tools(lambda ctx, t: t.call(
            "ask_agent", {"agent": "nobody", "message": "x"}, ctx))
        self.assertTrue(bad.is_error)

    def test_mac_only_tools_say_so_elsewhere(self):
        import platform
        if platform.system() == "Darwin":
            self.skipTest("runs the real thing on a Mac")
        _, _, (script, shot) = with_tools(lambda ctx, t: (
            t.call("applescript", {"script": 'tell application "Finder" to get name'}, ctx),
            t.call("screenshot", {}, ctx)))
        self.assertIn("macOS", script.text)
        self.assertIn("macOS", shot.text)


if __name__ == "__main__":
    unittest.main()
