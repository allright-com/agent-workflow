import io
import json
import os
from contextlib import redirect_stdout
from datetime import datetime, timezone
from unittest import mock

from tests.plugin.test_transcript import async_agent, handback, launch, notification, result, user_prompt
from tests.registry.helpers import ROOT, MANAGER, RegistryTestCase, ev, tool
from tests.registry.test_registry import alive, role_env

from agent_workflow import cli
from agent_workflow.commands import doctor, wait
from agent_workflow.hooks import coordinator
from agent_workflow.registry import process, recorder, store, view

FIXTURE = ROOT / "tests/plugin/fixtures/hooks-claude-346.jsonl"
SESSION = "executor-session"
PROMPT = "executor-prompt"
NOW = datetime(2027, 1, 15, 12, tzinfo=timezone.utc).timestamp()
RESET = "2027-01-15T17:00:00.000Z"


class ClaudeHookRegistryTest(RegistryTestCase):
    def setUp(self):
        super().setUp()
        self.events = {}
        for line in FIXTURE.read_text(encoding="utf-8").splitlines():
            event = json.loads(line)
            self.events[event.pop("case")] = event
        self.topic = self.make_topic()
        self.env = role_env("executor", SESSION, MANAGER, "report-3", self.topic)
        self.now = NOW
        self.dispatch(ev("UserPromptSubmit", PROMPT, prompt="Review the report."))

    def dispatch(self, event):
        if isinstance(event, str):
            event = self.events[event]
        event = dict(event, session_id=SESSION, cwd=str(self.topic))
        output = io.StringIO()
        with mock.patch.dict(os.environ, self.env), mock.patch.object(wait.time, "time", lambda: self.now):
            code = coordinator.main(["coordinator.py", event["hook_event_name"]],
                                    stdin=io.StringIO(json.dumps(event)), stdout=output)
        self.assertEqual(code, 0)
        return output.getvalue()

    def cli(self, *args):
        output = io.StringIO()
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": MANAGER}), \
                mock.patch.object(process, "statuses", alive), \
                mock.patch.object(wait.time, "time", lambda: self.now), redirect_stdout(output):
            code = cli.main(list(args))
        self.assertEqual(code, 0)
        return output.getvalue()

    def wait(self):
        return json.loads(self.cli("wait", "--children", "--timeout", "0.003", "--json"))

    def agent(self):
        sessions = json.loads(self.cli("agents", "--mine", "--json"))["sessions"]
        self.assertEqual([session["session_id"] for session in sessions], [SESSION])
        return sessions[0]

    def test_interrupt_is_registered_and_wakes_a_running_wait(self):
        manifest = json.loads((ROOT / "hooks/hooks.json").read_text(encoding="utf-8"))["hooks"]
        self.assertTrue(doctor.registered_coordinator(manifest, "Interrupt", ROOT))
        self.assertEqual(self.agent()["state"], "working")
        with mock.patch.object(wait.time, "sleep", side_effect=lambda _: self.dispatch("interrupt-tool")):
            result = self.wait()
        self.assertEqual(result["result"], "event")
        self.assertEqual(result["events"][0]["state"], "interrupted")
        self.assertEqual(self.agent()["label"], "хід перервано людиною")
        self.assertIn("хід перервано людиною", self.cli("agents", "--mine"))

    def test_interrupt_replaces_announced_permission_dialog_and_ignores_late_events(self):
        self.dispatch("permission-notice")
        dialog = self.wait()["events"][0]
        self.assertEqual(dialog["detail"], "dialog:permission_prompt")
        self.dispatch("interrupt-dialog")
        interrupted = self.wait()["events"][0]
        self.assertEqual((interrupted["state"], interrupted["detail"], interrupted["wake"]),
                         ("interrupted", "permission_denied", dialog["wake"] + 1))
        for event in ("interrupt-dialog", "permission-notice", tool("PostToolUseFailure", PROMPT, "late"),
                      ev("Stop", PROMPT), ev("Notification", PROMPT, notification_type="idle_prompt"),
                      ev("UserPromptSubmit", PROMPT)):
            self.dispatch(event)
        self.assertEqual(self.wait()["result"], "idle")
        self.assertEqual(self.agent()["state"], "interrupted")
        self.dispatch(ev("UserPromptSubmit", "next", prompt="Continue."))
        self.dispatch("interrupt-dialog")
        self.assertEqual(self.agent()["state"], "working")

    def test_limit_wakes_without_stop_summary_and_only_a_new_prompt_resumes(self):
        self.dispatch("limit-failure")
        result = self.wait()
        self.assertEqual(result["result"], "event")
        end = result["events"][0]
        self.assertEqual((end["state"], end["confirmed"], end["quota_reset_at"]), ("turn_ended", True, RESET))
        self.assertIn("очікуваний час скидання ліміту", end["note"])
        self.dispatch(ev("Notification", PROMPT, notification_type="idle_prompt"))
        self.dispatch(tool("PostToolUseFailure", PROMPT, "late"))
        self.dispatch(ev("UserPromptSubmit", PROMPT, prompt="Repeat."))
        self.assertEqual(self.agent()["quota_reset_at"], RESET)
        self.assertEqual(self.wait()["result"], "idle")
        self.now += 5 * 3600
        expired = self.agent()
        self.assertEqual((expired["state"], expired["quota_reset_at"]), ("turn_ended", None))
        self.assertIn("ліміт запитів", expired["note"])
        self.dispatch(ev("UserPromptSubmit", "continue", prompt="Continue."))
        resumed = self.agent()
        self.assertEqual((resumed["state"], resumed["quota_reset_at"], resumed["wake"]), ("working", None, None))
        self.assertNotIn("ліміт", resumed["note"] or "")

    def test_disabled_auto_resume_removes_the_forecast_with_no_followup_wait(self):
        self.dispatch("limit-failure")
        self.assertEqual(self.agent()["quota_reset_at"], RESET)
        first = self.wait()["events"][0]
        self.dispatch("limit-disabled")
        cancelled = self.agent()
        self.assertEqual((cancelled["state"], cancelled["detail"], cancelled["wake"], cancelled["quota_reset_at"]),
                         ("needs_human", "quota_disabled", first["wake"], None))
        self.assertIn("автопродовження вимкнено", cancelled["note"])
        self.assertNotIn("скинувся", cancelled["note"])
        self.assertEqual(self.wait()["result"], "idle")

    def test_disabled_notification_can_arrive_before_stop_failure(self):
        self.dispatch("limit-disabled")
        announced = self.wait()["events"][0]
        self.dispatch("limit-failure")
        cancelled = self.agent()
        self.assertEqual((cancelled["detail"], cancelled["wake"], cancelled["quota_reset_at"]),
                         ("quota_disabled", announced["wake"], None))
        self.assertIn("ліміт запитів", cancelled["note"])
        self.assertEqual(self.wait()["result"], "idle")

    def test_legacy_quota_notifications_clear_the_forecast(self):
        for suffix, state in (("fired", "working"), ("stale", "needs_human")):
            with self.subTest(notification=suffix):
                prompt = f"limit-{suffix}"
                self.dispatch(ev("UserPromptSubmit", prompt, prompt="Continue."))
                self.dispatch(dict(self.events["limit-failure"], prompt_id=prompt))
                self.assertEqual(self.agent()["quota_reset_at"], RESET)
                self.dispatch(dict(self.events[f"limit-{suffix}-legacy"], prompt_id=prompt))
                session = self.agent()
                self.assertEqual((session["state"], session["quota_reset_at"]), (state, None))

    def test_forecast_accepts_both_limit_wordings_and_validates_time(self):
        examples = [
            ("Usage limit reached · continuing automatically at 5pm (UTC)", RESET),
            ("Usage limit reached · set to continue automatically at 5pm (UTC)", RESET),
            ("You've hit your limit · resets 12pm (America/New_York)", RESET),
            ("Usage limit reached · resets Jan 16, 1pm (UTC)", None),
            ("Usage limit reached · resets 25pm (UTC)", None),
            ("Usage limit reached · resets 5pm (Invalid/Zone)", None),
            ("Usage limit reached", None),
        ]
        for index, (details, expected) in enumerate(examples):
            with self.subTest(details=details):
                prompt = f"quota-{index}"
                self.dispatch(ev("UserPromptSubmit", prompt, prompt="Continue."))
                self.dispatch(dict(self.events["limit-failure"], prompt_id=prompt, error_details=details))
                self.assertEqual(self.agent()["quota_reset_at"], expected)
        self.dispatch(ev("UserPromptSubmit", "overloaded", prompt="Continue."))
        self.dispatch(dict(self.events["limit-failure"], prompt_id="overloaded", error="overloaded"))
        self.assertIsNone(self.agent()["quota_reset_at"])

    def test_permission_notice_has_no_safety_dialog_timer(self):
        for case in ("permission-dialog", "safety-dialog"):
            with self.subTest(case=case):
                prompt = f"prompt-{case}"
                self.dispatch(ev("UserPromptSubmit", prompt, prompt="Review the report."))
                self.dispatch(dict(self.events[case], prompt_id=prompt))
                self.dispatch(dict(self.events["permission-notice"], prompt_id=prompt))
                self.now += 360
                self.assertEqual(self.agent()["detail"], "dialog:permission_prompt")
                self.assertIn("Відповісти на запит може лише людина", self.cli("wait", "--children"))
        docs = (ROOT / "docs/agents.md").read_text(encoding="utf-8")
        self.assertIn("Порожній `permission_suggestions`", docs)

    def test_service_subagent_stop_leaves_the_parent_turn_untouched(self):
        before = store.load(SESSION)
        self.dispatch("service-subagent")
        self.record_subagent_stop(self.events["service-subagent"])
        self.assertEqual(store.load(SESSION), before)
        docs = (ROOT / "docs/agents.md").read_text(encoding="utf-8")
        self.assertIn("порожнім `agent_type`", docs)

    def record_subagent_stop(self, event):
        event = dict(event, session_id=SESSION, cwd=str(self.topic))
        with mock.patch.dict(os.environ, self.env):
            ctx = coordinator.Context(event, event_name="SubagentStop")
            recorder.record_event(event, ctx, now=self.now)

    def test_subagent_stop_and_handback_close_the_same_task_in_both_orders(self):
        path = self.tmp / "parent-session.jsonl"
        for stop_first in (True, False):
            with self.subTest(stop_first=stop_first):
                prompt = f"parent-{stop_first}"
                agent = f"agent-{stop_first}"
                back = handback(agent, "different-client-id", f"handback-{stop_first}")
                records = [user_prompt("Review the totals.", prompt, origin="human"),
                           *async_agent(f"launch-{stop_first}", agent, prompt)]
                path.write_text("\n".join(json.dumps(entry) for entry in records) + "\n", encoding="utf-8")
                fields = {"transcript_path": str(path)}
                live = {"id": agent, "type": "subagent", "status": "running", "description": "Check the totals"}
                self.dispatch(ev("UserPromptSubmit", prompt, prompt="Review the totals.", **fields))
                self.dispatch(ev("Stop", prompt, background_tasks=[live], last_assistant_message="Checking.", **fields))
                self.assertEqual(self.agent()["stored_state"], "background")
                stopped = ev("SubagentStop", f"child-{stop_first}", agent_id=agent, agent_type="reviewer", **fields)
                self.record_subagent_stop(dict(stopped, agent_id="other-agent"))
                self.record_subagent_stop(dict(stopped, agent_type=""))
                self.assertEqual(len(self.agent()["background"]), 1)
                if stop_first:
                    self.record_subagent_stop(stopped)
                    self.assertEqual(self.agent()["background"], [])
                with path.open("a", encoding="utf-8") as stream:
                    stream.write(json.dumps(back) + "\n")
                output = self.dispatch(ev("UserPromptSubmit", back["promptId"], prompt=back["message"]["content"],
                                          **fields))
                self.assertIn("повний результат", output)
                if not stop_first:
                    self.record_subagent_stop(stopped)
                    running = store.load(SESSION)
                    self.assertEqual((running["state"], running["turn"]), ("working", back["promptId"]))
                self.dispatch(ev("Stop", back["promptId"], background_tasks=[],
                                 last_assistant_message="Full result.", **fields))
                settled = store.load(SESSION)
                self.assertEqual((settled["state"], settled["background"]), ("turn_ended", []))
                self.record_subagent_stop(stopped)
                self.assertEqual(store.load(SESSION), settled)

    def test_subagent_stop_without_handback_preserves_other_background_work(self):
        path = self.tmp / "parent.jsonl"
        entries = [user_prompt("Review the totals.", PROMPT, origin="human"),
                   *async_agent("agent-call", "agent", PROMPT),
                   launch("shell-call", "sleep 1", "Check later"), result("shell-call", "shell", PROMPT)]
        path.write_text("\n".join(json.dumps(entry) for entry in entries) + "\n", encoding="utf-8")
        agent = {"id": "agent", "type": "subagent", "status": "running"}
        fields = {"transcript_path": str(path), "background_tasks": [agent]}
        self.dispatch(ev("Stop", PROMPT, last_assistant_message="The tasks are running.", **fields))
        self.assertEqual(len(self.agent()["background"]), 2)
        self.record_subagent_stop(ev("SubagentStop", "child", agent_id="agent", agent_type="reviewer",
                                     transcript_path=str(path)))
        self.assertEqual([task["description"] for task in self.agent()["background"]], ["Check later"])
        followup = notification("shell", "shell-call", "followup")
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(followup) + "\n")
        self.dispatch(ev("UserPromptSubmit", "followup", prompt=followup["message"]["content"], **fields))
        output = self.dispatch(ev("Stop", "followup", last_assistant_message="Перевірю результат.", **fields))
        self.assertIn("Хід закінчується обіцянкою дії", output)
        saved = store.load(SESSION)
        self.assertEqual((saved["state"], saved["background"]), ("turn_ended", []))

    def test_subagent_interrupt_with_the_parent_session_id_does_not_wake_wait(self):
        for shares_prompt in (True, False):
            parent_prompt = f"parent-{shares_prompt}"
            with self.subTest(shares_prompt=shares_prompt):
                self.dispatch(ev("UserPromptSubmit", parent_prompt, prompt="Continue."))
                before = store.load(SESSION)
                self.dispatch(dict(self.events["interrupt-tool"],
                                   prompt_id=parent_prompt if shares_prompt else "subagent-prompt",
                                   agent_id="reader-1", agent_type="reader"))
                self.assertEqual(store.load(SESSION), before)
                self.assertEqual(self.wait()["result"], "timeout")
        self.dispatch(tool("PreToolUse", parent_prompt, "parent-tool"))
        self.assertEqual(self.agent()["state"], "working")

    def test_next_parent_tool_resumes_after_interrupt_without_a_new_prompt(self):
        self.dispatch("interrupt-tool")
        self.assertEqual(self.wait()["result"], "event")
        self.assertEqual(self.agent()["detail"], "stop")
        self.dispatch(dict(tool("PreToolUse", PROMPT, "child-tool"), agent_id="reader-1"))
        self.assertEqual(self.agent()["state"], "interrupted")
        self.dispatch(tool("PreToolUse", PROMPT, "parent-tool"))
        self.assertEqual(self.agent()["state"], "working")
        self.assertEqual(self.wait()["result"], "timeout")

    def test_subagent_actions_leave_parent_in_charge_on_both_sides_of_interrupt(self):
        for parent_first in (False, True):
            for shares_prompt in (False, True):
                for notice in ("interrupt-tool", "interrupt-dialog"):
                    with self.subTest(parent_first=parent_first, shares_prompt=shares_prompt, notice=notice):
                        parent = f"parent-{parent_first}-{shares_prompt}-{notice}"
                        child = parent if shares_prompt else f"child-{parent}"
                        self.dispatch(ev("UserPromptSubmit", parent, prompt="Continue."))
                        interrupt = dict(self.events[notice], prompt_id=parent)
                        if parent_first:
                            self.dispatch(interrupt)
                        before = store.load(SESSION)
                        for event_type in ("PreToolUse", "PostToolUse", "PostToolUseFailure"):
                            event = tool(event_type, child, f"tool-{parent}")
                            self.dispatch(dict(event, agent_id="reader-1"))
                        self.dispatch(dict(interrupt, prompt_id=child, agent_id="reader-1"))
                        self.assertEqual(store.load(SESSION), before)
                        if not parent_first:
                            self.assertEqual(self.wait()["result"], "timeout")
                            self.dispatch(interrupt)
                        self.assertEqual(store.load(SESSION)["turn"], parent)
                        self.assertEqual(self.wait()["result"], "event")

    def test_only_an_unseen_tool_start_resumes_an_interrupted_parent(self):
        for interrupt_first in (False, True):
            with self.subTest(interrupt_first=interrupt_first):
                parent = f"parent-{interrupt_first}"
                start = tool("PreToolUse", parent, f"tool-{parent}")
                interrupt = dict(self.events["interrupt-tool"], prompt_id=parent)
                self.dispatch(ev("UserPromptSubmit", parent, prompt="Continue."))
                if not interrupt_first:
                    before = store.load(SESSION)
                    self.dispatch(start)
                    self.assertEqual(store.load(SESSION)["activity_at"], before["activity_at"])
                    self.dispatch(start)
                self.dispatch(interrupt)
                interrupted = store.load(SESSION)
                self.assertEqual(self.wait()["result"], "event")
                self.dispatch(start)
                if interrupt_first:
                    self.assertEqual(self.agent()["state"], "working")
                    self.dispatch(interrupt)
                    interrupted = store.load(SESSION)
                self.dispatch(start)
                self.assertEqual(store.load(SESSION), interrupted)
                self.assertEqual(self.agent()["state"], "interrupted")
                self.dispatch(tool("PreToolUse", parent, f"next-{parent}"))
                self.assertEqual(self.agent()["state"], "working")

    def test_install_config_and_missing_event_are_documented(self):
        install = (ROOT / "docs/install.md").read_text(encoding="utf-8")
        self.assertIn("додай `--config KEY=VALUE` до `claude plugin install`", install)
        plugin = (ROOT / "docs/plugin.md").read_text(encoding="utf-8")
        self.assertIn("інший хук відхилив виклик раніше", plugin)
