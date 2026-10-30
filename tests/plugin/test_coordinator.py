import io
import json
import os

from tests.plugin.helpers import IsolatedTestCase, fake_handler, ROOT

from agent_workflow.hooks import coordinator


def run(event_name, event, modules, failures=()):
    if event_name == "PreToolUse":
        event = dict({"tool_name": "Bash", "tool_input": {"command": "echo ok"}}, **event)
    out = io.StringIO()
    coordinator.main(["coordinator.py", event_name], stdin=io.StringIO(json.dumps(event)), stdout=out,
                     discover_handlers=lambda: (list(modules), list(failures)))
    text = out.getvalue().strip()
    return text


class MergeTest(IsolatedTestCase):
    def test_deny_beats_ask_and_reasons_are_joined(self):
        modules = [
            fake_handler("ask_one", ["PreToolUse"], order=10, answer={"decision": "ask", "reason": "спитай"}),
            fake_handler("deny_one", ["PreToolUse"], order=20, answer={"decision": "deny", "reason": "ні"}),
        ]
        output = json.loads(run("PreToolUse", {"tool_name": "Bash"}, modules))["hookSpecificOutput"]
        self.assertEqual(output["permissionDecision"], "deny")
        self.assertEqual(output["permissionDecisionReason"], "ні")

    def test_ask_alone_is_ask(self):
        modules = [fake_handler("ask_one", ["PreToolUse"], answer={"decision": "ask", "reason": "спитай"})]
        output = json.loads(run("PreToolUse", {}, modules))["hookSpecificOutput"]
        self.assertEqual(output["permissionDecision"], "ask")

    def test_silence_prints_nothing(self):
        modules = [fake_handler("quiet", ["PreToolUse", "Stop"], answer=None)]
        self.assertEqual(run("PreToolUse", {}, modules), "")
        self.assertEqual(run("Stop", {}, modules), "")

    def test_handler_not_registered_for_event_is_skipped(self):
        modules = [fake_handler("stop_only", ["Stop"], answer={"decision": "deny", "reason": "x"})]
        self.assertEqual(run("PreToolUse", {}, modules), "")

    def test_stop_takes_only_first_block_by_order(self):
        modules = [
            fake_handler("late", ["Stop"], order=60, answer={"decision": "block", "reason": "друге"}),
            fake_handler("early", ["Stop"], order=30, answer={"decision": "block", "reason": "перше"}),
        ]
        modules.sort(key=lambda m: m.ORDER)
        output = json.loads(run("Stop", {"stop_hook_active": False}, modules))
        self.assertEqual(output["hookSpecificOutput"]["additionalContext"], "перше")
        self.assertNotIn("decision", output)

    def test_stop_continuation_is_journaled_as_block(self):
        modules = [fake_handler("early", ["Stop"], answer={"decision": "block", "reason": "перше"})]
        run("Stop", {"stop_hook_active": False, "session_id": "s9"}, modules)
        journal = next((self.tmp / "state" / "logs").glob("hooks-*.jsonl")).read_text(encoding="utf-8")
        self.assertEqual(json.loads(journal.splitlines()[-1])["output"], "block")

    def test_stop_never_blocks_while_stop_hook_active(self):
        modules = [fake_handler("early", ["Stop"], answer={"decision": "block", "reason": "перше"})]
        self.assertEqual(run("Stop", {"stop_hook_active": True}, modules), "")

    def test_stop_context_without_block_does_not_continue_the_turn(self):
        modules = [fake_handler("note", ["Stop"], answer={"context": "лише довідка"})]
        self.assertEqual(run("Stop", {"stop_hook_active": False}, modules), "")

    def test_contexts_join_in_order_under_shared_cap(self):
        os.environ["CLAUDE_PLUGIN_OPTION_CONTEXT_CAP_CHARS"] = "600"
        modules = [
            fake_handler("a", ["SessionStart"], order=10, answer={"context": "А" * 300}),
            fake_handler("b", ["SessionStart"], order=20, answer={"context": "Б" * 400}),
            fake_handler("c", ["SessionStart"], order=30, answer={"context": "В" * 50}),
        ]
        context = json.loads(run("SessionStart", {}, modules))["hookSpecificOutput"]["additionalContext"]
        self.assertTrue(context.startswith("А" * 300))
        self.assertIn("обрізано", context)
        self.assertLessEqual(len(context), 600)
        self.assertNotIn("В", context)

    def test_precompact_context_is_plain_text(self):
        modules = [fake_handler("brief", ["PreCompact"], answer={"context": "Пиши підсумок мовою людини."})]
        self.assertEqual(run("PreCompact", {}, modules), "Пиши підсумок мовою людини.")

    def test_user_prompt_block(self):
        modules = [fake_handler("gate", ["UserPromptSubmit"], answer={"decision": "block", "reason": "стоп"})]
        self.assertEqual(json.loads(run("UserPromptSubmit", {}, modules)), {"decision": "block", "reason": "стоп"})


class FailureTest(IsolatedTestCase):
    def test_guard_exception_denies_tool_call(self):
        modules = [fake_handler("boom", ["PreToolUse"], kind="guard", error=RuntimeError("зламано"))]
        output = json.loads(run("PreToolUse", {}, modules))["hookSpecificOutput"]
        self.assertEqual(output["permissionDecision"], "deny")
        self.assertIn("boom", output["permissionDecisionReason"])
        self.assertIn("agent-workflow doctor", output["permissionDecisionReason"])

    def test_guard_exception_blocks_stop_once(self):
        modules = [fake_handler("boom", ["Stop"], kind="guard", error=RuntimeError("x"))]
        self.assertIn("boom", run("Stop", {"stop_hook_active": False}, modules))
        self.assertEqual(run("Stop", {"stop_hook_active": True}, modules), "")

    def test_advisory_exception_is_only_logged(self):
        modules = [
            fake_handler("boom", ["PreToolUse"], kind="advisory", error=RuntimeError("x")),
            fake_handler("ok", ["PreToolUse"], order=60, answer={"context": "далі працює"}),
        ]
        output = json.loads(run("PreToolUse", {"session_id": "s1"}, modules))["hookSpecificOutput"]
        self.assertNotIn("permissionDecision", output)
        self.assertEqual(output["additionalContext"], "далі працює")
        journal = next((self.tmp / "state" / "logs").glob("hooks-*.jsonl")).read_text(encoding="utf-8")
        self.assertIn("RuntimeError", journal)

    def test_broken_guard_module_denies_only_role_sessions(self):
        failures = [("broken", "guard", "SyntaxError: bad")]
        self.assertEqual(run("PreToolUse", {}, [], failures), "")
        self.set_role("executor")
        output = json.loads(run("PreToolUse", {}, [], failures))["hookSpecificOutput"]
        self.assertEqual(output["permissionDecision"], "deny")
        self.assertEqual(run("Stop", {}, [], failures), "")

    def test_broken_advisory_module_never_denies(self):
        self.set_role("manager")
        self.assertEqual(run("PreToolUse", {}, [], [("broken", "advisory", "ImportError")]), "")

    def test_declared_kind_is_read_from_source(self):
        directory = self.tmp / "handlers"
        directory.mkdir()
        (directory / "a.py").write_text('KIND = "advisory"\nsyntax error here\n', encoding="utf-8")
        (directory / "b.py").write_text("this does not even parse\n", encoding="utf-8")
        self.assertEqual(coordinator.declared_kind(directory / "a.py"), "advisory")
        self.assertEqual(coordinator.declared_kind(directory / "b.py"), "guard")

    def test_coordinator_failure_denies_role_tool_call(self):
        out = io.StringIO()
        coordinator.fail_closed(["c", "PreToolUse"], RuntimeError("x"), stdout=out)
        self.assertEqual(out.getvalue(), "")
        self.set_role("researcher")
        coordinator.fail_closed(["c", "PreToolUse"], RuntimeError("x"), stdout=out)
        self.assertEqual(json.loads(out.getvalue())["hookSpecificOutput"]["permissionDecision"], "deny")


class ContextTest(IsolatedTestCase):
    def test_role_variables_reach_handlers(self):
        topic = self.make_topic(task="report-3")
        self.set_role("executor", topic, "report-3")
        os.environ["AW_PROFILE"] = "executor@abc"
        ctx = coordinator.Context({"session_id": "11111111-1111-4111-8111-111111111111"})
        self.assertEqual((ctx.role, ctx.task, ctx.profile), ("executor", "report-3", "executor@abc"))
        self.assertEqual(ctx.workdir, topic / "work" / "report-3")
        self.assertFalse(ctx.nested)
        self.assertEqual(ctx.config["subagent_limit"], 5)

    def test_unknown_role_has_no_privileges(self):
        os.environ["AW_ROLE"] = "admin"
        ctx = coordinator.Context({})
        self.assertIsNone(ctx.role)
        self.assertEqual(ctx.unknown_role, "admin")

    def test_session_without_role_leaves_no_trace_unless_the_plugin_acted(self):
        run("PreToolUse", {"session_id": "s1", "tool_name": "Read"}, [fake_handler("quiet", ["PreToolUse"])])
        self.assertFalse((self.tmp / "state" / "logs").exists())
        run("SessionStart", {"session_id": "s1"}, [fake_handler("hint", ["SessionStart"], answer={"context": "x"})])
        self.assertEqual(len(next((self.tmp / "state" / "logs").glob("hooks-*.jsonl")).read_text().splitlines()), 1)

    def test_nested_session_keeps_its_own_id(self):
        self.set_role("executor", session="aaaa")
        ctx = coordinator.Context({"session_id": "bbbb"})
        self.assertEqual(ctx.session_id, "bbbb")
        self.assertTrue(ctx.nested)

    def test_journal_has_no_prompt_or_command(self):
        self.set_role("manager")
        modules = [fake_handler("ok", ["UserPromptSubmit"], answer=None)]
        run("UserPromptSubmit", {"session_id": "s1", "prompt": "секретний текст"}, modules)
        run("PreToolUse", {"session_id": "s1", "tool_name": "Bash", "tool_input": {"command": "echo секрет"}}, modules)
        journal = next((self.tmp / "state" / "logs").glob("hooks-*.jsonl")).read_text(encoding="utf-8")
        self.assertNotIn("секрет", journal)
        self.assertEqual(len(journal.strip().splitlines()), 2)


class DiscoveryTest(IsolatedTestCase):
    def test_shipped_handlers_import_and_declare_contract(self):
        modules, failures = coordinator.discover()
        self.assertEqual(failures, [])
        for module in modules:
            self.assertIn(module.KIND, ("guard", "advisory"))
            self.assertTrue(set(module.EVENTS) <= set(coordinator_events()))


def coordinator_events():
    hooks = json.loads((ROOT / "hooks" / "hooks.json").read_text(encoding="utf-8"))["hooks"]
    return list(hooks)
