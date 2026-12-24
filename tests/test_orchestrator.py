import json
import threading
import time
import unittest

from agentchat.agents.base import AgentError, AgentResult

from .helpers import answer_prompts, fail, kinds, make_hub, run


class Routing(unittest.TestCase):
    def test_screen_work_goes_to_skydive_then_codex(self):
        hub = make_hub()
        text = "click the Export button in the Photoshop window"
        ranked = [n for n, _ in hub.router.rank(hub.router.skill_weights(text))]
        self.assertEqual(ranked[:2], ["skydive", "codex"])

    def test_terminal_work_goes_to_codex(self):
        hub = make_hub()
        self.assertEqual(hub.router.best("install ffmpeg with brew on my mac"), "codex")

    def test_skydive_never_gets_non_screen_work(self):
        hub = make_hub()
        for text in ("write an email to my landlord", "what is the latest news today?",
                     "fix the bug in the python function"):
            ranked = [n for n, _ in hub.router.rank(hub.router.skill_weights(text))]
            self.assertNotIn("skydive", ranked, text)

    def test_strengths_pick_the_right_specialist(self):
        hub = make_hub()
        self.assertEqual(hub.router.best("what's trending on X right now?"), "grok")
        self.assertEqual(hub.router.best("draft a proposal email for the client"), "claude")
        self.assertIn(hub.router.best("refactor the function and fix the bug in my repo"),
                      ("claude_code", "codex"))

    def test_unavailable_agents_are_skipped(self):
        hub = make_hub(agent_opts={"codex": {"ready": False}})
        self.assertEqual(hub.router.best("install ffmpeg with brew on my mac"), "claude_code")

    def test_mentions(self):
        hub = make_hub()
        names, everyone, cleaned = hub.router.parse_mentions("@Codex and @claude-code fix it")
        self.assertEqual(names, ["codex", "claude_code"])
        self.assertEqual(cleaned, "and fix it")
        names, everyone, cleaned = hub.router.parse_mentions("@claude_code @ChatGPT hello")
        self.assertEqual(names, ["claude_code", "chatgpt"])
        self.assertEqual(cleaned, "hello")
        self.assertTrue(hub.router.parse_mentions("@all thoughts?")[1])
        # An email address is not a mention.
        self.assertEqual(hub.router.parse_mentions("mail bob@codex.com")[0], [])


class SingleAgent(unittest.TestCase):
    def test_direct_mention_runs_that_agent(self):
        hub = make_hub()
        task = run(hub, "@grok hello there")
        self.assertEqual(task["status"], "done")
        self.assertEqual(task["lead"], "grok")
        self.assertEqual(task["result"], "grok did: hello there")
        self.assertEqual(len(hub.agents["grok"].calls), 1)

    def test_prompt_contains_request_team_and_autonomy(self):
        hub = make_hub()
        run(hub, "@codex tidy the downloads folder")
        req = hub.agents["codex"].calls[0]
        self.assertIn("tidy the downloads folder", req.prompt)
        self.assertIn("claude_code (Claude Code)", req.system)
        self.assertIn("without asking first", req.system)
        self.assertIn("Skydive", req.system)        # the standing preference
        self.assertIn("ask <name>", req.system)     # how a shell agent asks

    def test_follow_up_sees_earlier_exchange(self):
        hub = make_hub()
        run(hub, "@grok remember the code word is pineapple")
        run(hub, "@claude what was the code word?")
        self.assertIn("pineapple", hub.agents["claude"].calls[0].prompt)


class Reliability(unittest.TestCase):
    def test_failure_hands_over_to_next_best(self):
        hub = make_hub({"codex": fail("codex is down")})
        task = run(hub, "install ffmpeg with brew on my mac")
        self.assertEqual(task["status"], "done")
        self.assertEqual(task["lead"], "claude_code")
        notes = [m["text"] for m in hub.store.messages(task_id=task["id"])
                 if m["kind"] == "system"]
        self.assertTrue(any("Codex could not do this" in n and "Claude Code" in n
                            for n in notes), notes)

    def test_transient_error_is_retried_on_same_agent(self):
        attempts = []

        def flaky(req):
            attempts.append(1)
            if len(attempts) == 1:
                raise AgentError("rate limited", transient=True)
            return "second time lucky"

        hub = make_hub({"grok": flaky})
        task = run(hub, "@grok ping")
        self.assertEqual(task["result"], "second time lucky")
        self.assertEqual(len(attempts), 2)

    def test_direct_mention_does_not_silently_switch_agent(self):
        hub = make_hub({"grok": fail("no key", hint="add the key")})
        task = run(hub, "@grok ping")
        self.assertEqual(task["status"], "failed")
        self.assertIn("no key", task["error"])
        self.assertIn("add the key", task["error"])
        self.assertEqual(len(hub.agents["claude"].calls), 0)

    def test_all_agents_failing_reports_failure(self):
        hub = make_hub({n: fail(f"{n} down") for n in
                        ("codex", "claude_code", "claude", "chatgpt", "grok", "skydive")})
        task = run(hub, "install ffmpeg with brew on my mac")
        self.assertEqual(task["status"], "failed")
        self.assertIn("all failed", task["error"])

    def test_breaker_rests_agent_then_lets_it_back(self):
        hub = make_hub({"grok": fail("down")})
        for _ in range(3):
            run(hub, "@grok ping")
        self.assertFalse(hub.router.usable("grok"))
        self.assertGreaterEqual(hub.breakers["grok"].resting_for(), 0)
        self.assertNotEqual(hub.router.best("what's trending on X right now?"), "grok")
        time.sleep(0.4)                              # cooldown in tests is 0.3s
        self.assertTrue(hub.router.usable("grok"))

    def test_agent_crash_is_contained(self):
        def crash(req):
            raise RuntimeError("adapter bug")
        hub = make_hub({"grok": crash})
        task = run(hub, "@grok ping")
        self.assertEqual(task["status"], "failed")
        self.assertIn("adapter bug", task["error"])

    def test_restart_marks_running_tasks_interrupted(self):
        hub = make_hub()
        task = hub.store.create_task("left running")
        hub.store.update_task(task["id"], status="running")
        self.assertEqual(hub.store.interrupt_stale(), 1)
        self.assertEqual(hub.store.get_task(task["id"])["status"], "interrupted")


class Collaboration(unittest.TestCase):
    def test_agent_asks_teammate(self):
        def codex(req):
            reply = req.ctx.hub.ask(caller="codex", target="Grok",
                                    message="what is the latest node version?",
                                    task_id=req.ctx.task_id, depth=req.ctx.depth)
            return f"used grok's answer: {reply}"

        hub = make_hub({"codex": codex, "grok": lambda req: "v99"})
        task = run(hub, "@codex set up node")
        self.assertEqual(task["result"], "used grok's answer: v99")
        self.assertIn(("ask", "codex", "grok"), kinds(hub, task["id"]))
        self.assertIn(("reply", "grok", "codex"), kinds(hub, task["id"]))
        asked = hub.agents["grok"].calls[0]
        self.assertIn("Message for you from Codex", asked.prompt)
        self.assertEqual(asked.ctx.depth, 1)

    def test_ask_limits(self):
        seen = {}

        def codex(req):
            hub = req.ctx.hub
            for target, key in (("codex", "self"), ("nobody", "unknown")):
                try:
                    hub.ask(caller="codex", target=target, message="x",
                            task_id=req.ctx.task_id, depth=req.ctx.depth)
                except ValueError as exc:
                    seen[key] = str(exc)
            try:
                hub.ask(caller="codex", target="grok", message="x",
                        task_id=req.ctx.task_id, depth=3)
            except ValueError as exc:
                seen["deep"] = str(exc)
            return "ok"

        hub = make_hub({"codex": codex})
        run(hub, "@codex go")
        self.assertIn("yourself", seen["self"])
        self.assertIn("no agent named", seen["unknown"])
        self.assertIn("deep", seen["deep"])

    def test_runaway_delegation_is_capped(self):
        def chatty(req):
            hub = req.ctx.hub
            for _ in range(50):
                hub.ask(caller="codex", target="grok", message="again",
                        task_id=req.ctx.task_id, depth=0)
            return "never"

        hub = make_hub({"codex": chatty}, cfg_over={"limits": {"max_agent_calls_per_task": 6}})
        task = run(hub, "@codex go")
        self.assertLessEqual(len(hub.agents["grok"].calls), 6)
        self.assertEqual(task["status"], "failed")

    def test_roundtable_merges_everyone(self):
        hub = make_hub({"claude": lambda req: "MERGED" if req.ctx.mode == "plan"
                        else "claude's view"})
        task = run(hub, "@all should I use sqlite?")
        self.assertEqual(task["status"], "done")
        self.assertEqual(task["result"], "MERGED")
        self.assertEqual(len(hub.agents["skydive"].calls), 0)   # needs a human
        for name in ("codex", "claude_code", "chatgpt", "grok"):
            self.assertEqual(len(hub.agents[name].calls), 1, name)
        merge = hub.agents["claude"].calls[-1]
        self.assertIn("grok did:", merge.prompt)

    def test_roundtable_survives_one_agent_failing(self):
        hub = make_hub({"grok": fail("down"),
                        "claude": lambda req: "MERGED" if req.ctx.mode == "plan" else "ok"})
        task = run(hub, "@all thoughts?")
        self.assertEqual(task["status"], "done")
        self.assertIn("could not do this", hub.agents["claude"].calls[-1].prompt)


class Planning(unittest.TestCase):
    PLAN = {"summary": "research then build",
            "steps": [
                {"id": "s1", "agent": "grok", "task": "find the latest API version", "needs": []},
                {"id": "s2", "agent": "chatgpt", "task": "outline the design", "needs": []},
                {"id": "s3", "agent": "codex", "task": "implement it", "needs": ["s1", "s2"]}],
            "review": True, "reviewer": "claude_code"}

    def _hub(self, plan=None, **over):
        plan_text = json.dumps(plan or self.PLAN)

        def claude(req):
            if "Reply with only a JSON object" in req.prompt:
                return "Here is the plan:\n```json\n" + plan_text + "\n```"
            return "claude output"
        behaviours = {"claude": claude,
                      "claude_code": lambda req: "VERDICT: APPROVE\nlooks right"
                      if req.ctx.mode == "review" else "cc output"}
        behaviours.update(over)
        return make_hub(behaviours, cfg_over={"planning": "always"})

    def test_plan_runs_in_order_with_parallel_start(self):
        started = {}

        def slow(name):
            def behaviour(req):
                started[name] = time.monotonic()
                time.sleep(0.3)
                return f"{name} result"
            return behaviour

        hub = self._hub(grok=slow("grok"), chatgpt=slow("chatgpt"))
        task = run(hub, "build an integration with the newest API and document the design")
        self.assertEqual(task["status"], "done", task["error"])
        # s1 and s2 overlapped instead of running one after the other.
        self.assertLess(abs(started["grok"] - started["chatgpt"]), 0.25)
        codex_req = hub.agents["codex"].calls[0]
        self.assertIn("grok result", codex_req.prompt)
        self.assertIn("chatgpt result", codex_req.prompt)
        self.assertEqual(task["result"], "codex did: implement it")
        self.assertEqual(task["meta"]["review"]["by"], "claude_code")
        self.assertEqual(task["meta"]["review"]["verdict"], "approve")

    def test_bad_plan_falls_back_to_scorer(self):
        hub = self._hub(claude=lambda req: "I cannot produce JSON today")
        task = run(hub, "install ffmpeg with brew on my mac and then check the version")
        self.assertEqual(task["status"], "done")
        self.assertEqual(task["lead"], "codex")
        self.assertEqual(task["meta"]["plan"]["source"], "scorer")

    def test_plan_with_unknown_agent_is_repaired(self):
        hub = self._hub(plan={"steps": [{"id": "s1", "agent": "gemini",
                                         "task": "install ffmpeg with brew", "needs": []}]})
        plan = hub.router.parse_plan(json.dumps(
            {"steps": [{"id": "s1", "agent": "gemini", "task": "install ffmpeg with brew"}]}), "x")
        self.assertEqual(plan.steps[0].agent, "codex")

    def test_plan_rejects_forward_references_and_too_many_steps(self):
        hub = self._hub()
        with self.assertRaises(ValueError):
            hub.router.parse_plan(json.dumps({"steps": [
                {"id": "a", "agent": "codex", "task": "x", "needs": ["b"]},
                {"id": "b", "agent": "grok", "task": "y"}]}), "x")
        with self.assertRaises(ValueError):
            hub.router.parse_plan(json.dumps({"steps": [
                {"id": f"s{i}", "agent": "codex", "task": "x"} for i in range(9)]}), "x")

    def test_short_request_skips_the_planner_in_auto_mode(self):
        hub = make_hub(cfg_over={"planning": "auto"})
        run(hub, "what is the capital of France?")
        self.assertFalse(any("Reply with only a JSON object" in c.prompt
                             for c in hub.agents["claude"].calls))


class Review(unittest.TestCase):
    def _acting(self, text="built it"):
        def behaviour(req):
            req.ctx.actions += 1
            return text
        return behaviour

    def test_work_that_changed_something_is_reviewed_by_another_vendor(self):
        hub = make_hub({"codex": self._acting(),
                        "claude": lambda req: "VERDICT: APPROVE\nchecked the files"})
        task = run(hub, "@codex build the thing")
        review = task["meta"]["review"]
        self.assertEqual(review["verdict"], "approve")
        self.assertEqual(review["by"], "claude")     # not openai's chatgpt
        self.assertEqual(hub.agents["claude"].calls[0].ctx.mode, "review")
        self.assertEqual(hub.agents["claude"].calls[0].ctx.autonomy, "readonly")

    def test_pure_answer_is_not_reviewed(self):
        hub = make_hub()
        task = run(hub, "@grok what's new?")
        self.assertIsNone(task["meta"]["review"])
        self.assertEqual(len(hub.agents["claude"].calls), 0)

    def test_revise_sends_work_back_once(self):
        rounds = []

        def codex(req):
            req.ctx.actions += 1
            rounds.append(req.instruction)
            return "v1" if len(rounds) == 1 else "v2 with the fix"

        verdicts = iter(["VERDICT: REVISE\nthe config file is missing",
                         "VERDICT: APPROVE\nnow complete"])
        hub = make_hub({"codex": codex, "claude": lambda req: next(verdicts)})
        task = run(hub, "@codex build the thing")
        self.assertEqual(task["result"], "v2 with the fix")
        self.assertIn("config file is missing", rounds[1])
        self.assertEqual(task["meta"]["review"]["verdict"], "approve")
        self.assertEqual(task["meta"]["review"]["rounds"], 2)

    def test_unresolved_review_is_recorded_not_hidden(self):
        hub = make_hub({"codex": self._acting(),
                        "claude": lambda req: "VERDICT: REVISE\nstill wrong"},
                       cfg_over={"max_review_rounds": 0})
        task = run(hub, "@codex build the thing")
        self.assertEqual(task["status"], "done")
        self.assertEqual(task["meta"]["review"]["verdict"], "revise")

    def test_failed_review_does_not_fail_the_task(self):
        hub = make_hub({"codex": self._acting(), "claude": fail("claude down")})
        task = run(hub, "@codex build the thing")
        self.assertEqual(task["status"], "done")
        self.assertEqual(task["result"], "built it")
        self.assertEqual(task["meta"]["review"]["verdict"], "not reviewed")

    def test_review_never_setting(self):
        hub = make_hub({"codex": self._acting()}, cfg_over={"review": "never"})
        task = run(hub, "@codex build the thing")
        self.assertIsNone(task["meta"]["review"])


class Control(unittest.TestCase):
    def test_cancel_stops_a_running_task(self):
        entered = threading.Event()

        def slow(req):
            entered.set()
            for _ in range(200):
                req.ctx.check()
                time.sleep(0.02)
            return "finished anyway"

        hub = make_hub({"grok": slow})
        task = hub.submit("@grok take your time")
        self.assertTrue(entered.wait(5))
        self.assertTrue(hub.cancel(task["id"]))
        final = hub.wait(task["id"], 10)
        self.assertEqual(final["status"], "cancelled")

    def test_ask_mode_gates_agents_with_their_own_tools(self):
        hub = make_hub(cfg_over={"autonomy": "ask"},
                       agent_opts={"codex": {"acts_directly": True}})
        thread = answer_prompts(hub, "denied")
        task = run(hub, "@codex delete things")
        thread.join(5)
        self.assertEqual(task["status"], "failed")
        self.assertEqual(len(hub.agents["codex"].calls), 0)

        thread = answer_prompts(hub, "approved")
        task = run(hub, "@codex build things")
        thread.join(5)
        self.assertEqual(task["status"], "done")

    def test_settings_change_and_validate(self):
        hub = make_hub()
        out = hub.update_settings({"autonomy": "guarded", "review": "bogus",
                                   "port": 1}, persist=False)
        self.assertEqual(out["autonomy"], "guarded")
        self.assertEqual(out["review"], "auto")
        self.assertEqual(hub.autonomy, "guarded")

    def test_skydive_handoff_result_via_agent_result(self):
        hub = make_hub({"skydive": lambda req: AgentResult("clicked it")})
        task = run(hub, "click the Export button in the Photoshop window")
        self.assertEqual(task["lead"], "skydive")
        self.assertEqual(task["result"], "clicked it")


if __name__ == "__main__":
    unittest.main()


class SkydiveHandOff(unittest.TestCase):
    """The real hand-off flow, with the Mac-only clipboard step replaced."""

    def make(self, timeout_s=5):
        from agentchat.agents.skydive import SkydiveAgent

        handed = []

        class Stub(SkydiveAgent):
            def available(self):
                return True, ""

            def _hand_over(self, task_text, ctx):
                handed.append(task_text)
                return "I pasted the task into ChatGPT and pressed Return."

        hub = make_hub(cfg_over={"review": "never"})
        cfg = hub.cfg["agents"]["skydive"]
        cfg["timeout_s"] = timeout_s
        hub.agents["skydive"] = Stub("skydive", cfg, hub.cfg)
        return hub, handed

    def test_user_confirms_it_finished(self):
        hub, handed = self.make()
        answer_prompts(hub, "approved", "dark mode is on now")
        task = run(hub, "@skydive turn on dark mode in System Settings")
        self.assertEqual(task["status"], "done", task["error"])
        self.assertIn("dark mode is on now", task["result"])
        self.assertEqual(handed, ["turn on dark mode in System Settings"])

    def test_user_says_it_failed(self):
        hub, _ = self.make()
        answer_prompts(hub, "denied", "it clicked the wrong thing")
        task = run(hub, "@skydive turn on dark mode")
        self.assertEqual(task["status"], "failed")
        self.assertIn("it clicked the wrong thing", task["error"])
        # The user said so, which is not Skydive being broken.
        self.assertEqual(hub.breakers["skydive"].failures, 0)

    def test_nobody_answers(self):
        hub, _ = self.make(timeout_s=0.5)
        task = run(hub, "@skydive turn on dark mode")
        self.assertEqual(task["status"], "failed")
        self.assertIn("nobody confirmed", task["error"])

    def test_screen_work_goes_to_skydive_by_default(self):
        hub, handed = self.make()
        answer_prompts(hub, "approved", "done")
        task = run(hub, "Click through System Settings and turn on Dark Mode")
        self.assertEqual(task["status"], "done", task["error"])
        self.assertEqual(len(handed), 1)
