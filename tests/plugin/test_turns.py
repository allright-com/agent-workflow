import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from unittest import mock

from tests.plugin.helpers import ROOT, IsolatedTestCase, fake_handler
from tests.plugin.test_transcript import async_agent, final, handback, launch, notification, result, taskstop, user_prompt

from agent_workflow.hooks import coordinator
from agent_workflow.hooks.handlers import answer_first, compaction, pastes, promise, role_context, subagents, write_scope
from agent_workflow.records import operations
from agent_workflow.registry import states, store


NON_HUMAN_MESSAGES = (
    ("<cross-session-message>", "session"),
    ("<agent-message>", "session"),
    ("Another Claude session sent a message:", "session"),
    ("[Cross-session idle notice]", "session"),
    ("<task-notification>", "notification"),
    ("<system-reminder>", "other"),
    ("<command-name>", "other"),
    ("<command-message>", "other"),
    ("<local-command-stdout>", "other"),
    ("[Request interrupted", "other"),
)


def note_text(task_id, tool_use_id):
    return notification(task_id, tool_use_id, "p-next")["message"]["content"]


def ctx_for(event_name, event=None):
    return coordinator.Context(event or {}, event_name=event_name)


class PromiseTest(IsolatedTestCase):
    def test_f07_stopped_wait_cannot_justify_a_promise_but_failed_stop_can(self):
        path = self.tmp / "stopped.jsonl"
        entries = [user_prompt("Підготуй звіт", "human"), launch("wait", "aw wait --children", ""),
                   result("wait", "task-wait", "human")]
        event = {"last_assistant_message": "Зараз перевірю логи.", "transcript_path": str(path),
                 "background_tasks": [], "session_crons": []}
        path.write_text("\n".join(json.dumps(e) for e in entries + taskstop("task-wait", error=True)), encoding="utf-8")
        self.assertIsNone(promise.handle(event, ctx_for("Stop", event)))
        path.write_text("\n".join(json.dumps(e) for e in entries + taskstop("task-wait")), encoding="utf-8")
        self.assertEqual(promise.handle(event, ctx_for("Stop", event))["decision"], "block")

    def setUp(self):
        super().setUp()
        self.set_role("manager", self.make_topic())

    def stop(self, text, tasks=None, crons=None, active=False):
        event = {"hook_event_name": "Stop", "last_assistant_message": text, "stop_hook_active": active,
                 "background_tasks": tasks if tasks is not None else [], "session_crons": crons or []}
        return promise.handle(event, ctx_for("Stop", event))

    def test_promises_are_caught(self):
        for text in ("Зробив перший крок.\n\nЗараз перевірю логи.", "Далі напишу тести й закомічу.",
                     "Беруся читати здачі.", "Наступним кроком оновлю документ.", "I'll check the logs next.",
                     "Let me run the tests now.", "Готово з частиною. Будемо переписувати решту.",
                     "Результат: тести зелені. Займуся документацією."):
            self.assertEqual(self.stop(text)["decision"], "block", text)

    def test_reports_questions_and_conditions_pass(self):
        for text in ("Перевірив логи: помилок немає.", "Зробити зараз чи після обіду?",
                     "Якщо скажеш, перепишу документ.", "Чекаю на твоє рішення щодо назви.",
                     "Перевіряю: тести зелені, 52 OK.", "Готово.", "```\nзараз перевірю\n```\nГотово.",
                     "> Перевірю пізніше\n\nЦе цитата з листа.", "Let me know if you want the long version.",
                     "I'll start the second one only after its completion notification arrives."):
            self.assertIsNone(self.stop(text), text)

    def test_background_task_or_cron_allows_the_promise(self):
        running = [{"id": "b1", "type": "shell", "status": "running", "command": "sleep 60"}]
        self.assertIsNone(self.stop("Зараз перевірю логи.", tasks=running))
        self.assertIsNone(self.stop("Зараз перевірю логи.", crons=[{"id": "c1"}]))
        self.assertEqual(self.stop("Зараз перевірю логи.", tasks=[{"status": "completed"}])["decision"], "block")

    def test_respects_stop_hook_active_and_no_role(self):
        self.assertIsNone(self.stop("Зараз перевірю логи.", active=True))
        os.environ.pop("AW_ROLE")
        self.assertIsNone(self.stop("Зараз перевірю логи."))

    def test_transcript_is_the_fallback_view(self):
        path = self.tmp / "t.jsonl"
        entries = [user_prompt("зроби", "p1"), launch("toolu_1", "sleep 9", "x"), result("toolu_1", "b1", "p1"),
                   final("Зараз перевірю логи.")]
        path.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")
        event = {"last_assistant_message": "Зараз перевірю логи.", "transcript_path": str(path)}
        self.assertIsNone(promise.handle(event, ctx_for("Stop", event)))

    def test_finished_task_with_queued_notification_still_wakes(self):
        path = self.tmp / "t.jsonl"
        entries = [user_prompt("зроби", "p1"), launch("toolu_1", "sleep 1", "x"), result("toolu_1", "b1", "p1"),
                   final("Зараз перевірю логи.")]
        path.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")
        event = {"last_assistant_message": "Зараз перевірю логи.", "transcript_path": str(path),
                 "background_tasks": [], "session_crons": []}
        self.assertIsNone(promise.handle(event, ctx_for("Stop", event)))
        entries.append(notification("b1", "toolu_1", "p2"))
        path.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")
        self.assertEqual(promise.handle(event, ctx_for("Stop", event))["decision"], "block")


class AnswerFirstTest(IsolatedTestCase):
    def test_f09_human_result_wins_over_service_in_both_notification_orders(self):
        entries = [user_prompt("Підготуй звіт", "human"), launch("service", "sleep 1", "service"),
                   result("service", "one", "human"), launch("wait", "aw wait --children", "aw-followup:result"),
                   result("wait", "two", "human")]
        self.write(entries)
        notes = [notification("one", "service", "note")["message"]["content"],
                 notification("two", "wait", "note")["message"]["content"]]
        state = {"turns": {"human": {"kind": "human", "at": time.time()}}}
        for ordered in (notes, list(reversed(notes))):
            self.assertEqual(answer_first.classify_notification("\n".join(ordered), str(self.path), state)[0], "result")

    def setUp(self):
        super().setUp()
        self.set_role("manager", self.make_topic())
        self.path = self.tmp / "t.jsonl"

    def write(self, entries):
        self.path.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")

    def prompt(self, text, prompt_id):
        event = {"hook_event_name": "UserPromptSubmit", "prompt": text, "prompt_id": prompt_id,
                 "transcript_path": str(self.path), "session_id": "11111111-1111-4111-8111-111111111111"}
        return answer_first.handle(event, ctx_for("UserPromptSubmit", event))

    def test_wait_launched_in_human_turn_continues_the_request(self):
        self.assertIn("на живому не звірено", self.prompt("Підготуй звіт", "p1")["context"])
        entries = [user_prompt("Підготуй звіт", "p1"), launch("toolu_1", "agent-workflow wait --children", "чекаю"),
                   result("toolu_1", "b1", "p1"), final("Запустив, чекаю.")]
        self.write(entries)
        note = notification("b1", "toolu_1", "p2")["message"]["content"]
        self.assertIn("повний результат", self.prompt(note, "p2")["context"])
        attributed = note.replace("<task-notification>", '<task-notification source="task>queue">')
        self.assertIn("повний результат", self.prompt(attributed, "p3")["context"])

    def test_marker_in_description_continues_and_chains(self):
        self.prompt("Підготуй звіт", "p1")
        entries = [user_prompt("Підготуй звіт", "p1"), launch("toolu_1", "sleep 1", "aw-followup:result"),
                   result("toolu_1", "b1", "p1"), final("Відповів, доробляю.")]
        self.write(entries)
        self.assertIn("повний результат", self.prompt(note_text("b1", "toolu_1"), "p2")["context"])
        entries += [notification("b1", "toolu_1", "p2"), launch("toolu_2", "aw wait --task report-3", "ще чекаю"),
                    result("toolu_2", "b2", "p2"), final("Ще чекаю.")]
        self.write(entries)
        self.assertIn("повний результат", self.prompt(note_text("b2", "toolu_2"), "p3")["context"])

    def test_other_background_work_is_service(self):
        self.prompt("Підготуй звіт", "p1")
        entries = [user_prompt("Підготуй звіт", "p1"), launch("toolu_1", "npm run build", "build"),
                   result("toolu_1", "b1", "p1"), final("Відповідь.")]
        self.write(entries)
        self.assertIn("Службове", self.prompt(note_text("b1", "toolu_1"), "p2")["context"])

    def test_marker_launched_in_service_turn_stays_service(self):
        entries = [notification("b0", "toolu_0", "p0"), launch("toolu_1", "sleep 1", "aw-followup:result"),
                   result("toolu_1", "b1", "p0"), final("Записав.")]
        self.prompt(entries[0]["message"]["content"], "p0")
        self.write(entries)
        self.assertIn("Службове", self.prompt(note_text("b1", "toolu_1"), "p2")["context"])

    def test_cross_session_launch_stays_service_when_only_the_transcript_is_available(self):
        entries = [user_prompt("Another Claude session sent a message: Inspect the report.", "peer"),
                   launch("toolu_1", "sleep 1", "aw-followup:result"), result("toolu_1", "b1", "peer")]
        self.write(entries)
        self.assertIn("Службове", self.prompt(note_text("b1", "toolu_1"), "p2")["context"])

    def test_handback_recovers_the_launch_turn_from_the_transcript(self):
        prior = user_prompt("Check the totals.", "human", origin="human")
        back = handback("a1", "different-client-id")
        self.write([prior, *async_agent("call", "a1", "human"), back])
        answer = self.prompt(back["message"]["content"], back["promptId"])["context"]
        self.assertIn("повний результат", answer)
        self.assertIn("Check the totals", answer)

    def test_unverified_handback_asks_to_check_the_launch(self):
        back = handback("a1", "unrecognized-id")
        message = back["message"]["content"]
        self.write([])
        answer = self.prompt(message, back["promptId"])["context"]
        self.assertIn("Не вдалося звірити запуск підагента", answer)
        self.assertNotIn("повідомлення з іншої сесії", answer)
        self.assertNotIn("Віддай людині повний результат", answer)

    def test_launch_outside_transcript_trusts_only_the_marker(self):
        self.write([])
        marked = ("<task-notification>\n<task-id>b7</task-id>\n<tool-use-id>toolu_7</tool-use-id>\n"
                  "<status>completed</status>\n<summary>Background command \"aw-followup:result\" completed "
                  "(exit code 0)</summary>\n</task-notification>")
        self.assertIn("повний результат", self.prompt(marked, "p9")["context"])

    def test_explicit_time_limit_spares_background_wait(self):
        self.prompt("Підготуй звіт", "p1")
        event = {"hook_event_name": "PreToolUse", "tool_name": "Read", "tool_input": {},
                 "session_id": "11111111-1111-4111-8111-111111111111"}
        os.environ["CLAUDE_PLUGIN_OPTION_TURN_TIME_LIMIT_MIN"] = "1"
        state = answer_first.state_file(ctx_for("PreToolUse", event))
        data = json.loads(state.read_text(encoding="utf-8"))
        data["turns"]["p1"]["at"] = time.time() - 120
        state.write_text(json.dumps(data), encoding="utf-8")
        self.assertEqual(answer_first.handle(event, ctx_for("PreToolUse", event))["decision"], "deny")
        background = dict(event, tool_name="Bash",
                          tool_input={"command": "aw wait --children", "run_in_background": True})
        self.assertIsNone(answer_first.handle(background, ctx_for("PreToolUse", background)))


class ManagerReplyTest(IsolatedTestCase):
    NOW = 1_800_000_000
    SESSION = "manager-reply"

    def setUp(self):
        super().setUp()
        self.topic = self.make_topic()
        self.set_role("manager", self.topic, session=self.SESSION)
        self.path = self.tmp / "transcript.jsonl"

    def write(self, *records):
        self.path.write_text("\n".join(json.dumps(record) for record in records) + "\n", encoding="utf-8")

    def user(self, text, prompt_id, ago, origin=None):
        stamp = datetime.fromtimestamp(self.NOW - ago, timezone.utc).isoformat()
        return dict(user_prompt(text, prompt_id, origin=origin), timestamp=stamp)

    def hook(self, hook_name, elapsed=0, **fields):
        event = dict(fields, cwd=str(self.topic), session_id=self.SESSION, transcript_path=str(self.path))
        output = io.StringIO()
        with mock.patch.object(answer_first.time, "time", return_value=self.NOW + elapsed):
            code = coordinator.main(["coordinator.py", hook_name], stdin=io.StringIO(json.dumps(event)), stdout=output)
        self.assertEqual(code, 0)
        return json.loads(output.getvalue()).get("hookSpecificOutput", {}) if output.getvalue() else {}

    def prompt(self, text, prompt_id=None):
        fields = {"prompt_id": prompt_id} if prompt_id is not None else {}
        return self.hook("UserPromptSubmit", prompt=text, **fields).get("additionalContext", "")

    def bash(self, command, elapsed=0):
        return self.hook("PreToolUse", elapsed, tool_name="Bash", tool_input={"command": command})

    def test_manager_role_directs_launch_after_answering_a_question(self):
        role = (ROOT / "roles" / "manager.md").read_text(encoding="utf-8")
        self.assertIn("спершу відповідай, потім запускай", role)
        self.assertIn("команди людині для копіювання", role)

    def test_question_started_turn_does_not_hold_spawn(self):
        self.prompt("Чому перевірка звіту падає?", "question")
        for role in ("executor", "researcher"):
            with self.subTest(role=role):
                output = self.bash(f"agent-workflow spawn {role} --task report-3", elapsed=30)
                self.assertNotIn("permissionDecision", output)

    def test_default_summary_at_one_hour_excludes_current_and_service_prompts(self):
        self.write(self.user("Перевір звіт.", "previous", 3600),
                   self.user("Сповіщення фонової задачі.", "service", 5, origin="task-notification"),
                   self.user("Що нового?", "current", 1, origin="human"))
        context = self.prompt("Що нового?", "current")
        self.assertTrue(context.startswith("Людина мовчала 1 год 0 хв."))
        for text in ("до пʼяти рядків", "що змінилося", "чи чекає щось від неї", "Потім відповідай"):
            self.assertIn(text, context)

    def test_away_summary_names_task_changes_and_relevant_registry_sessions(self):
        self.write(self.user("Review the report.", "previous", 3600))
        with mock.patch.object(operations, "utc_now", return_value=store.iso(self.NOW - 7200)):
            self.assertEqual(operations.task_new(self.topic, "Old draft")["code"], 0)
        with mock.patch.object(operations, "utc_now", return_value=store.iso(self.NOW - 120)):
            cancelled = operations.task_transition(self.topic, "task-1", "cancel",
                                                   reason="Draft retired", authority="Topic owner")
            self.assertEqual(cancelled["code"], 0, cancelled)
            for number in range(4):
                self.assertEqual(operations.task_new(self.topic, f"Report {number}")["code"], 0)
        modified = self.NOW - 110
        for brief in (self.topic / "records").glob("*/brief.md"):
            os.utime(brief, (modified, modified))

        for session_id, state, task, topic in (
            ("worker", states.WORKING, "task-5", self.topic),
            ("waiting", states.NEEDS_HUMAN, "task-2", self.topic),
            ("stopped", states.INTERRUPTED, "task-3", self.topic),
            ("foreign", states.WORKING, "task-6", self.tmp / "other"),
        ):
            record = states.new_record({"session_id": session_id, "task": task, "topic": str(topic)}, self.NOW - 60)
            store.write(dict(record, state=state))

        context = self.prompt("What changed?", "current")
        for expected in ("task-1 — скасовано", "task-2 — готове до видачі", "ще 2",
                         "task-5 (worker) — працює", "task-2 (waiting) — чекає людину",
                         "task-3 (stopped) — хід перервано людиною"):
            self.assertIn(expected, context)
        self.assertNotIn("task-4 — готове", context)
        self.assertNotIn("foreign", context)
        self.assertNotIn('"нічого"', context)

    def test_away_summary_ignores_foreign_records_before_decoding_fields(self):
        self.write(self.user("Review the report.", "previous", 420))
        os.environ["CLAUDE_PLUGIN_OPTION_AWAY_SUMMARY_MIN"] = "1"
        for session_id, topic in (("local", self.topic), ("foreign", self.tmp / "other")):
            record = states.new_record({"session_id": session_id, "topic": str(topic)}, self.NOW - 10)
            store.write(dict(record, state=states.WORKING))
        foreign = store.record_path("foreign")
        valid = json.loads(foreign.read_text(encoding="utf-8"))
        for index, (field, damaged) in enumerate((
            ("episode", "unknown"), ("episode", []), ("attended", {}),
            ("seen", 1), ("background", ["broken"]), ("pid", []), ("pid_token", {}),
            ("wake", "unknown"), ("state", {}), ("detail", 5), ("failure", 5),
            ("updated_at", {}), ("last_event_at", "invalid timestamp"), ("task", []),
            ("topic", 3),
        )):
            with self.subTest(field=field, damaged=damaged):
                data = dict(valid, **{field: damaged})
                if field == "wake":
                    data["state"] = states.INTERRUPTED
                if field == "background":
                    data["state"] = states.BACKGROUND
                foreign.write_text(json.dumps(data), encoding="utf-8")
                context = self.prompt("What changed?", f"current-{index}")
                self.assertIn("local — працює", context)
                self.assertNotIn("foreign", context)
                self.assertNotIn("не вдалося", context)
                self.assertIn("Ліміт часу на відповідь", context)
                self.assertNotIn("permissionDecision", self.bash("pwd", elapsed=1))
                self.assertEqual(self.bash("pwd", elapsed=300).get("permissionDecision"), "deny")

    def test_unavailable_away_summary_keeps_the_new_deadline(self):
        os.environ["CLAUDE_PLUGIN_OPTION_AWAY_SUMMARY_MIN"] = "1"
        for had_timer in (False, True):
            with self.subTest(had_timer=had_timer):
                self.SESSION = f"manager-{had_timer}"
                self.set_role("manager", self.topic, session=self.SESSION)
                if had_timer:
                    self.hook("UserPromptSubmit", elapsed=-420, prompt="Earlier prompt.", prompt_id="previous")
                self.write(self.user("Earlier prompt.", "previous", 420))
                with mock.patch.object(answer_first, "away_facts", side_effect=RuntimeError("unavailable")):
                    context = self.prompt("What changed?", "current")
                self.assertIn("підсум", context)
                self.assertIn("не вдалося", context.lower())
                self.assertIn("Ліміт часу на відповідь", context)
                self.assertNotIn("permissionDecision", self.bash("pwd", elapsed=1))
                self.hook("UserPromptSubmit", elapsed=299, prompt="Same turn.", prompt_id="current")
                self.assertEqual(self.bash("pwd", elapsed=300).get("permissionDecision"), "deny")

    def test_damaged_local_registry_names_the_gap_and_keeps_task_facts(self):
        self.write(self.user("Review the report.", "previous", 3600))
        with mock.patch.object(operations, "utc_now", return_value=store.iso(self.NOW - 120)):
            created = operations.task_new(self.topic, "Draft")
            self.assertEqual(created["code"], 0)
        local = states.new_record({"session_id": "local", "topic": str(self.topic)}, self.NOW - 10)
        store.write(dict(local, state=states.WORKING, episode="unknown"))
        context = self.prompt("What changed?", "current")
        self.assertIn("task-1 — готове до видачі", context)
        self.assertIn("Не вдалося звірити реєстр сесій.", context)
        self.assertNotIn('"нічого"', context)
        self.assertNotIn("permissionDecision", self.bash("pwd", elapsed=1))
        self.assertEqual(self.bash("pwd", elapsed=300).get("permissionDecision"), "deny")

    def test_unreadable_registry_entries_are_reported_without_private_details(self):
        self.write(self.user("Review the report.", "previous", 3600))
        local = states.new_record({"session_id": "local", "topic": str(self.topic)}, self.NOW - 10)
        store.write(dict(local, state=states.NEEDS_HUMAN, detail="dialog:permission_prompt"))
        hidden = store.record_path("private-session")
        raw = json.dumps(store.to_disk(dict(local, session_id="private-session", topic=str(self.tmp / "other"))))
        for index, content in enumerate((
            raw[:-7].encode(), b"\xff", b"[]", b'{"format": 99}', b'{"format": 1}', b"[" * 2000,
            b"null", None,
        )):
            with self.subTest(index=index):
                if content is None:
                    hidden.unlink()
                    hidden.mkdir()
                else:
                    hidden.write_bytes(content)
                context = self.prompt("What changed?", f"current-{index}")
                self.assertIn("непрочитані записи сесій", context)
                self.assertIn("local — чекає людину", context)
                self.assertNotIn('"нічого"', context)
                self.assertNotIn("private-session", context)
                self.assertNotIn(str(self.tmp / "other"), context)
                self.assertEqual(self.bash("pwd", elapsed=300).get("permissionDecision"), "deny")
        hidden.rmdir()
        hidden.write_text(raw, encoding="utf-8")
        recovered = self.prompt("Now?", "after-repair")
        self.assertIn("local — чекає людину", recovered)
        self.assertNotIn("непрочитані", recovered)

    def test_away_summary_uses_the_newer_file_or_transition_time(self):
        self.write(self.user("Review the report.", "previous", 3600))
        for transition_age, file_age in ((5, 7200), (7200, 1), (7200, 7200)):
            with mock.patch.object(operations, "utc_now", return_value=store.iso(self.NOW - 8000)):
                created = operations.task_new(self.topic, "Draft")
                self.assertEqual(created["code"], 0, created)
            task = created["task_id"]
            with mock.patch.object(operations, "utc_now", return_value=store.iso(self.NOW - transition_age)):
                cancelled = operations.task_transition(self.topic, task, "cancel",
                                                       reason="Draft retired", authority="Topic owner")
                self.assertEqual(cancelled["code"], 0, cancelled)
            modified = self.NOW - file_age
            os.utime(self.topic / "records" / task / "brief.md", (modified, modified))

        context = self.prompt("What changed?", "current")
        self.assertIn("task-1 — скасовано", context)
        self.assertIn("task-2 — скасовано (оновлений запис)", context)
        self.assertLess(context.index("task-2"), context.index("task-1"))
        self.assertNotIn("task-3", context)

    def test_away_summary_says_when_no_changes_are_visible(self):
        self.write(self.user("Review the report.", "previous", 3600))
        with mock.patch.object(operations, "utc_now", return_value=store.iso(self.NOW - 7200)):
            self.assertEqual(operations.task_new(self.topic, "Old draft")["code"], 0)
        brief = self.topic / "records" / "task-1" / "brief.md"
        with brief.open("a", encoding="utf-8") as output:
            output.write("\nClarify the reader without changing the task state.\n")
        edited = self.NOW - 120
        os.utime(brief, (edited, edited))

        context = self.prompt("What changed?", "current")
        self.assertIn("У записах і реєстрі змін не видно", context)
        self.assertNotIn("task-1", context)

    def test_excludes_only_the_current_occurrence_of_repeated_text_without_id(self):
        self.write(self.user("Є зміни?", "previous", 4200),
                   self.user("Є зміни?", "current", 1))
        self.assertIn("Людина мовчала 1 год 10 хв.", self.prompt("Є зміни?"))

    def test_uses_newest_queued_human_message_when_current_is_not_logged(self):
        queued = {"type": "attachment", "attachment": {
            "type": "queued_command", "commandMode": "prompt", "origin": {"kind": "human"},
            "prompt": "Ще перевір назву.", "timestamp": self.user("", "queued", 4260)["timestamp"]}}
        self.write(self.user("Перевір звіт.", "previous", 7200), queued)
        self.assertIn("Людина мовчала 1 год 11 хв.", self.prompt("Що далі?", "current"))

    def test_uses_human_message_logged_only_as_an_enqueue(self):
        old = self.user("Review the report.", "previous", 7200)
        queued = {"type": "queue-operation", "operation": "enqueue", "content": "Check the totals too.",
                  "timestamp": self.user("", "queued", 4260)["timestamp"]}
        self.write(old, queued)
        self.assertIn("Людина мовчала 1 год 11 хв.", self.prompt("Що далі?", "current"))

    def test_midturn_prompt_keeps_the_first_reply_deadline_and_reminders(self):
        fixture = ROOT / "tests/plugin/fixtures/hooks-claude-346.jsonl"
        prompts = [event for event in map(json.loads, fixture.read_text(encoding="utf-8").splitlines())
                   if event["case"] in ("manager-start", "manager-mid-turn")]
        first, joined = prompts
        initial = self.hook("UserPromptSubmit", **first)["additionalContext"]
        self.assertIn("Ліміт часу на відповідь", initial)
        self.assertEqual(self.hook("UserPromptSubmit", elapsed=299, **joined), {})
        self.assertEqual(self.bash("pwd", elapsed=301)["permissionDecision"], "deny")
        self.hook("UserPromptSubmit", elapsed=302, prompt_id="new-prompt", prompt="What changed?")
        self.assertNotIn("permissionDecision", self.bash("pwd", elapsed=303))

    def test_first_prompt_and_short_pause_get_no_summary(self):
        self.write(self.user("Що нового?", "current", 0))
        self.assertNotIn("Людина мовчала", self.prompt("Що нового?", "current"))
        self.write(self.user("Перевір звіт.", "previous", 3599))
        self.assertNotIn("Людина мовчала", self.prompt("Що нового?", "current"))

    def test_custom_pause_threshold_and_zero(self):
        self.write(self.user("Перевір звіт.", "previous", 15 * 60))
        for threshold, expect_summary in ((16, False), (15, True), (0, False)):
            with self.subTest(threshold=threshold):
                os.environ["CLAUDE_PLUGIN_OPTION_AWAY_SUMMARY_MIN"] = str(threshold)
                self.assertEqual("Людина мовчала 15 хв." in self.prompt("Що нового?", f"current-{threshold}"),
                                 expect_summary)

    def assert_service_reply(self, context, source):
        for text in (source, "одним рядком", "файл стану", "Чекає від тебе:"):
            self.assertIn(text, context)
        self.assertNotIn("Людина мовчала", context)
        self.assertNotIn("Ліміт часу на відповідь", context)
        self.assertNotIn("permissionDecision", self.bash("pwd", elapsed=600))

    def test_background_notification_gets_service_reply_instructions(self):
        self.write(self.user("Перевір звіт.", "previous", 7200))
        context = self.prompt(note_text("task", "tool"), "note")
        self.assert_service_reply(context, "сповіщення фонової задачі")

    def test_messages_from_other_sessions_get_service_reply_instructions(self):
        self.write(self.user("Перевір звіт.", "previous", 7200))
        prompts = ('<cross-session-message from-name="report">Готово.</cross-session-message>',
                   "<agent-message>Готово.</agent-message>",
                   "Another Claude session sent a message: Готово.",
                   "[Cross-session idle notice] Готово.")
        for index, prompt in enumerate(prompts):
            with self.subTest(prompt=prompt):
                context = self.prompt("\n" + prompt, f"message-{index}")
                self.assert_service_reply(context, "повідомлення з іншої сесії")

    def test_service_notice_in_transcript_does_not_reset_the_pause(self):
        self.write(self.user("Перевір звіт.", "previous", 3720),
                   self.user("[Cross-session idle notice] Готово.", "service", 1))
        self.assertIn("Людина мовчала 1 год 2 хв.", self.prompt("Що нового?", "current"))

    def test_non_human_prefixes_do_not_save_pastes_or_start_the_deadline(self):
        os.environ["CLAUDE_PLUGIN_OPTION_SAVE_PASTES"] = "true"
        os.environ["CLAUDE_PLUGIN_OPTION_PASTE_MIN_CHARS"] = "200"
        paste_dir = self.topic / "input" / "pastes"
        human = " \nKeep the original whitespace.\n" + "x" * 200
        self.assertIn("Повідомлення людини", self.prompt(human, "human"))
        saved, = paste_dir.glob("*.md")
        self.assertEqual(saved.read_text(encoding="utf-8"), human)
        self.assertEqual(saved.stat().st_mode & 0o777, 0o600)
        for index, (prefix, source) in enumerate(NON_HUMAN_MESSAGES):
            with self.subTest(prefix=prefix):
                files_before = set(paste_dir.glob("*.md"))
                context = self.prompt(" \n" + prefix + "x" * 200, f"service-{index}")
                if source == "session":
                    self.assertIn("повідомлення з іншої сесії", context)
                elif source == "notification":
                    self.assertIn("сповіщення фонової задачі", context)
                self.assertNotIn("Повідомлення людини", context)
                self.assertNotIn("Ліміт часу на відповідь", context)
                self.assertNotIn("permissionDecision", self.bash("pwd", elapsed=301))
                self.assertEqual(set(paste_dir.glob("*.md")), files_before)

    def test_explicit_service_origin_does_not_count_as_human(self):
        os.environ["CLAUDE_PLUGIN_OPTION_SAVE_PASTES"] = "true"
        os.environ["CLAUDE_PLUGIN_OPTION_PASTE_MIN_CHARS"] = "200"
        prompt = "Service payload. " + "x" * 200
        output = self.hook("UserPromptSubmit", prompt=prompt, origin={"kind": "task-notification"})
        self.assertIn("сповіщення фонової задачі", output["additionalContext"])
        self.assertFalse((self.topic / "input" / "pastes").exists())
        self.assertNotIn("permissionDecision", self.bash("pwd", elapsed=301))

    def test_service_xml_uses_name_boundaries_with_and_without_attributes(self):
        os.environ["CLAUDE_PLUGIN_OPTION_SAVE_PASTES"] = "true"
        os.environ["CLAUDE_PLUGIN_OPTION_PASTE_MIN_CHARS"] = "200"
        os.environ["CLAUDE_PLUGIN_OPTION_COMPACT_HUMAN_MESSAGES"] = "1"
        human = self.user("Keep the human decision.", "human", 60, origin="human")
        tags = (
            ("system-reminder", "other"), ("teammate-message", "session"),
            ("task-notification", "notification"), ("cross-session-message", "session"),
            ("agent-message", "session"), ("command-name", "other"), ("command-message", "other"),
            ("command-args", "other"), ("local-command-caveat", "other"),
            ("local-command-stdout", "other"), ("local-command-stderr", "other"),
        )
        for name, source in tags:
            for index, suffix in enumerate((">", ' source="a>b">', "\n source='tool'>", "/>")):
                with self.subTest(name=name, suffix=suffix):
                    prompt = f" \n<{name}{suffix} Service payload. " + "x" * 200
                    prompt_id = f"{name}-{index}"
                    context = self.prompt(prompt, prompt_id)
                    self.assertEqual(answer_first.prompt_source(prompt), source)
                    self.assertNotIn("Повідомлення людини", context)
                    self.assertNotIn("Ліміт часу на відповідь", context)
                    self.assertFalse(list((self.topic / "input" / "pastes").glob("*.md")))
                    self.assertNotIn("permissionDecision", self.bash("pwd", elapsed=301))
                    self.write(human, self.user(prompt, prompt_id, 30, origin="human"))
                    restored = self.hook("SessionStart", source="compact")["additionalContext"]
                    self.assertNotIn("Service payload.", restored)
                    self.assertIn("Keep the human decision.", restored)

        for name, _ in tags:
            for suffix in ("-example>", ".example>", ":example>"):
                with self.subTest(name=name, suffix=suffix):
                    self.assertEqual(answer_first.prompt_source(f"<{name}{suffix}"), "human")
        paste = " \n<cross-session-message-example> " + "x" * 200 + "\n"
        self.assertIn("Повідомлення людини", self.prompt(paste, "human-paste"))
        (saved,) = (self.topic / "input" / "pastes").glob("*.md")
        self.assertEqual(saved.read_text(encoding="utf-8"), paste)
        self.assertEqual(saved.stat().st_mode & 0o777, 0o600)

    def test_subagent_prompt_leaves_the_parent_deadline_and_pastes_untouched(self):
        os.environ["CLAUDE_PLUGIN_OPTION_SAVE_PASTES"] = "true"
        os.environ["CLAUDE_PLUGIN_OPTION_PASTE_MIN_CHARS"] = "200"
        self.prompt("Review the report.", "parent")
        self.hook("UserPromptSubmit", elapsed=299, prompt="x" * 201, prompt_id="child", agent_id="reader")
        self.assertFalse(list((self.topic / "input" / "pastes").glob("*.md")))
        self.assertEqual(self.bash("pwd", elapsed=300).get("permissionDecision"), "deny")

    def test_recovery_filters_service_prefixes_before_selecting_latest_human_words(self):
        os.environ["CLAUDE_PLUGIN_OPTION_COMPACT_HUMAN_MESSAGES"] = "1"
        human = self.user("Keep the human decision.", "human", 60, origin="human")
        for prefix, _ in NON_HUMAN_MESSAGES:
            with self.subTest(prefix=prefix):
                # A service prompt can appear in a transcript record with human origin.
                service = self.user(" \n" + prefix + " Service payload.", "service", 30, origin="human")
                self.write(human, service)
                context = self.hook("SessionStart", source="compact")["additionalContext"]
                self.assertNotIn("Service payload.", context)
                self.assertIn("Keep the human decision.", context)

    def test_bom_and_interleaved_whitespace_do_not_change_service_attribution(self):
        os.environ["CLAUDE_PLUGIN_OPTION_SAVE_PASTES"] = "true"
        os.environ["CLAUDE_PLUGIN_OPTION_PASTE_MIN_CHARS"] = "200"
        os.environ["CLAUDE_PLUGIN_OPTION_COMPACT_HUMAN_MESSAGES"] = "1"
        human = "\ufeff \n\ufeff <teammate-message-example> " + "x" * 600 + "\n"
        self.assertIn("Повідомлення людини", self.prompt(human, "human"))
        paste_dir = self.topic / "input" / "pastes"
        (saved,) = paste_dir.glob("*.md")
        self.assertEqual(saved.read_bytes(), human.encode("utf-8"))
        for index, (prefix, _) in enumerate(NON_HUMAN_MESSAGES + (("<teammate-message from='x'>", "session"),)):
            with self.subTest(prefix=prefix):
                prompt = "\ufeff \t\n\ufeff " + prefix + " Service payload. " + "x" * 200
                prompt_id = f"service-{index}"
                context = self.prompt(prompt, prompt_id)
                self.assertNotIn("Повідомлення людини", context)
                self.assertNotIn("Ліміт часу на відповідь", context)
                self.assertNotIn("permissionDecision", self.bash("pwd", elapsed=301))
                self.assertEqual(list(paste_dir.glob("*.md")), [saved])
                self.write(self.user(human, "human", 60, origin="human"),
                           self.user(prompt, prompt_id, 30, origin="human"))
                restored = self.hook("SessionStart", source="compact")["additionalContext"]
                self.assertNotIn("Service payload.", restored)
                self.assertIn(saved.name, restored)

    def test_invalid_minute_options_keep_the_default_pause_and_deadline(self):
        os.environ["CLAUDE_PLUGIN_OPTION_AWAY_SUMMARY_MIN"] = "1.9"
        os.environ["CLAUDE_PLUGIN_OPTION_TURN_TIME_LIMIT_MIN"] = "0.5"
        self.write(self.user("Previous message.", "previous", 65 * 60))
        self.assertIn("Людина мовчала 1 год 5 хв.", self.prompt("Current message.", "current"))
        self.assertNotIn("permissionDecision", self.bash("pwd", elapsed=299))
        self.assertEqual(self.bash("pwd", elapsed=300).get("permissionDecision"), "deny")
        self.write(self.user("Current message.", "current", 2 * 60))
        context = self.hook("UserPromptSubmit", elapsed=301, prompt="Next message.", prompt_id="next")
        self.assertNotIn("Людина мовчала", context["additionalContext"])

    def test_default_deadline_denies_bash_at_five_minutes_and_zero_disables_it(self):
        self.prompt("Перевір звіт.", "current")
        self.assertNotIn("permissionDecision", self.bash("pwd", elapsed=299))
        late = self.bash("pwd", elapsed=300)
        self.assertEqual(late.get("permissionDecision"), "deny")
        self.assertIn("5 хв", late["permissionDecisionReason"])
        os.environ["CLAUDE_PLUGIN_OPTION_TURN_TIME_LIMIT_MIN"] = "0"
        self.assertNotIn("permissionDecision", self.bash("pwd", elapsed=301))

    def test_manager_deadline_spares_subagent_tools_with_the_same_session_id(self):
        self.prompt("Review the report.", "current")
        for tool_name, fields, decision in (
                ("Read", {"file_path": str(self.path)}, None), ("mcp__sample__get", {}, "allow")):
            with self.subTest(tool=tool_name):
                output = self.hook("PreToolUse", 301, agent_id="helper", agent_type="reader",
                                   tool_name=tool_name, tool_input=fields)
                self.assertEqual(output.get("permissionDecision"), decision)
                output = self.hook("PreToolUse", 301, tool_name=tool_name, tool_input=fields)
                self.assertEqual(output.get("permissionDecision"), "deny")

    def test_explicit_deadline_applies_only_to_manager(self):
        os.environ["CLAUDE_PLUGIN_OPTION_TURN_TIME_LIMIT_MIN"] = "5"
        self.write(self.user("Перевір звіт.", "previous", 7200))
        for role, expected in (("manager", "deny"), ("executor", None), ("researcher", None)):
            with self.subTest(role=role):
                self.set_role(role, self.topic, session=self.SESSION)
                context = self.prompt("Перевір звіт за дорученням.", f"current-{role}")
                decision = self.bash("pwd", elapsed=301).get("permissionDecision")
                self.assertEqual(("Ліміт часу на відповідь" in context, decision), (role == "manager", expected))
                if role != "manager":
                    self.assertNotIn("Людина мовчала", context)


class SubagentTest(IsolatedTestCase):
    def setUp(self):
        super().setUp()
        self.set_role("executor", self.make_topic(task="report-3"), "report-3")

    def call(self, tool_use_id, **tool_input):
        event = {"hook_event_name": "PreToolUse", "tool_name": "Agent", "tool_use_id": tool_use_id,
                 "tool_input": dict({"prompt": "Знайди файл"}, **tool_input),
                 "session_id": "11111111-1111-4111-8111-111111111111"}
        output = io.StringIO()
        coordinator.main(["coordinator.py", "PreToolUse"], stdin=io.StringIO(json.dumps(event)), stdout=output,
                         discover_handlers=lambda: ([subagents], []))
        answer = json.loads(output.getvalue()) if output.getvalue() else {}
        decision = answer.get("hookSpecificOutput", {})
        if decision.get("permissionDecision") == "deny":
            return {"decision": "deny", "reason": decision["permissionDecisionReason"]}
        return None

    def test_limit_counts_distinct_calls(self):
        os.environ["CLAUDE_PLUGIN_OPTION_SUBAGENT_LIMIT"] = "2"
        self.assertIsNone(self.call("t1"))
        self.assertIsNone(self.call("t1"))
        self.assertIsNone(self.call("t2"))
        self.assertEqual(self.call("t3")["decision"], "deny")
        self.assertIsNone(self.call("t2"))

    def test_expensive_model_needs_a_reason(self):
        self.assertEqual(self.call("t1", model="opus")["decision"], "deny")
        self.assertEqual(self.call("t2", subagent_type="fork")["decision"], "deny")
        reasoned = "Знайди\nПричина моделі: потрібна довга логіка доведення"
        self.assertIsNone(self.call("t3", model="opus", prompt=reasoned))
        self.assertIsNone(self.call("t4", model="sonnet"))

    def test_zero_limit_denies_everything(self):
        os.environ["CLAUDE_PLUGIN_OPTION_SUBAGENT_LIMIT"] = "0"
        self.assertEqual(self.call("t1")["decision"], "deny")


class SubagentDecisionTest(IsolatedTestCase):
    def setUp(self):
        super().setUp()
        self.set_role("executor", self.make_topic(task="report-3"), "report-3")
        os.environ["CLAUDE_PLUGIN_OPTION_SUBAGENT_LIMIT"] = "1"
        self.session = "final-quota-session"

    def calls(self, session=None):
        digest = hashlib.sha256((session or self.session).encode("utf-8")).hexdigest()[:32]
        path = Path(os.environ["AW_STATE_DIR"]) / "subagents" / (digest + ".json")
        return json.loads(path.read_text())["calls"] if path.exists() else []

    def decide(self, call, modules=None, failures=(), session=None):
        event = {"tool_name": "Agent", "tool_use_id": call, "session_id": session or self.session,
                 "tool_input": {"subagent_type": "general-purpose", "model": "sonnet", "prompt": "Inspect data."}}
        stream = io.StringIO()
        try:
            code = coordinator.main(["coordinator.py", "PreToolUse"], stdin=io.StringIO(json.dumps(event)),
                                    stdout=stream, discover_handlers=lambda: (modules or [subagents], failures))
        except Exception as error:
            code = coordinator.fail_closed(["coordinator.py", "PreToolUse"], error, stream)
        self.assertEqual(code, 0)
        output = json.loads(stream.getvalue()) if stream.getvalue() else {}
        return output.get("hookSpecificOutput", {}).get("permissionDecision", "pass")

    def test_f5_time_denial_does_not_spend_quota_after_human_continuation(self):
        os.environ["AW_ROLE"] = "manager"
        os.environ["CLAUDE_PLUGIN_OPTION_TURN_TIME_LIMIT_MIN"] = "1"
        event = {"session_id": self.session, "prompt_id": "human", "prompt": "Inspect data."}
        ctx = ctx_for("UserPromptSubmit", event)
        answer_first.handle(event, ctx)
        state = answer_first.load(ctx)
        state["turns"]["human"]["at"] = time.time() - 120
        answer_first.save(ctx, state)
        self.assertEqual(self.decide("refused", [subagents, answer_first]), "deny")
        self.assertEqual(self.calls(), [])
        answer_first.handle(dict(event, prompt_id="continue"), ctx)
        self.assertEqual(self.decide("allowed", [subagents, answer_first]), "pass")
        self.assertEqual(self.calls(), ["allowed"])
        self.assertEqual(self.decide("refused", [subagents, answer_first]), "deny")
        self.assertEqual(self.decide("allowed", [subagents, answer_first]), "pass")
        self.assertEqual(self.calls(), ["allowed"])

    def test_f5_later_denial_ask_or_guard_failure_does_not_spend_quota(self):
        for mode in ("deny", "ask", "exception", "import"):
            with self.subTest(mode=mode):
                session = "quota-" + mode
                late = fake_handler("late", ("PreToolUse",), order=1000, kind="guard",
                                    answer={"decision": mode, "reason": "Synthetic decision."},
                                    error=RuntimeError("synthetic failure") if mode == "exception" else None)
                failures = [("missing", "guard", "synthetic import failure")] if mode == "import" else []
                denied = self.decide("not-admitted", [subagents, late], failures, session)
                self.assertEqual(denied, "ask" if mode == "ask" else "deny")
                self.assertEqual(self.calls(session), [])
                self.assertEqual(self.decide("admitted", session=session), "pass")
                self.assertEqual(self.calls(session), ["admitted"])

    def test_f5_coordinator_failure_before_the_final_answer_does_not_spend_quota(self):
        malformed = fake_handler("malformed", ("PreToolUse",), answer={"context": 42})
        self.assertEqual(self.decide("refused", [subagents, malformed]), "deny")
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.decide("admitted"), "pass")
        self.assertEqual(self.calls(), ["admitted"])

    def test_f5_concurrent_final_decisions_allow_exactly_five_calls(self):
        env = dict(os.environ, CLAUDE_PLUGIN_OPTION_SUBAGENT_LIMIT="5", PYTHONDONTWRITEBYTECODE="1")
        root = Path(__file__).resolve().parents[2]

        def invoke(index):
            event = {"hook_event_name": "PreToolUse", "session_id": self.session, "tool_name": "Agent",
                     "tool_use_id": "parallel-" + str(index), "tool_input": {
                         "subagent_type": "general-purpose", "model": "sonnet", "prompt": "Inspect data."}}
            child = subprocess.run([sys.executable, "-B", "-I", str(root / "lib/agent_workflow/hooks/coordinator.py"),
                                    "PreToolUse"], input=json.dumps(event), text=True, capture_output=True,
                                   env=env, timeout=15)
            self.assertEqual((child.returncode, child.stderr), (0, ""))
            output = json.loads(child.stdout) if child.stdout.strip() else {}
            return output.get("hookSpecificOutput", {}).get("permissionDecision", "pass")

        with ThreadPoolExecutor(max_workers=4) as pool:
            decisions = list(pool.map(invoke, range(12)))
        self.assertEqual((decisions.count("pass"), decisions.count("deny")), (5, 7))
        self.assertEqual(len(set(self.calls())), 5)


class CompactionTest(IsolatedTestCase):
    def setUp(self):
        super().setUp()
        self.topic = self.make_topic(task="report-3")
        self.set_role("executor", self.topic, "report-3", session="22222222-2222-4222-8222-222222222222")

    def test_precompact_instruction_names_role(self):
        context = compaction.handle({}, ctx_for("PreCompact"))["context"]
        self.assertIn("дослівно", context)
        self.assertIn("перевірити на диску", context)
        self.assertIn("робота report-3", context)

    def test_state_file_returns_after_compact(self):
        state = self.topic / "records" / "state" / "notes.md"
        state.parent.mkdir(parents=True)
        state.write_text("Сесія 22222222: наступний крок — перевірити C2.\n", encoding="utf-8")
        event = {"source": "compact", "session_id": "22222222-2222-4222-8222-222222222222"}
        context = compaction.handle(event, ctx_for("SessionStart", event))["context"]
        self.assertIn("наступний крок — перевірити C2", context)

    def test_executor_can_write_the_exact_state_file_compaction_reads(self):
        state = self.topic / "records" / "state" / "report-3.md"
        text = "Review the totals after compaction."
        state.parent.mkdir(parents=True)
        write = {"tool_name": "Write", "cwd": str(self.topic),
                 "tool_input": {"file_path": str(state), "content": text}}
        self.assertIsNone(write_scope.handle(write, ctx_for("PreToolUse", write)))
        state.write_text(text, encoding="utf-8")
        compact = {"source": "compact"}
        self.assertIn(text, compaction.handle(compact, ctx_for("SessionStart", compact))["context"])

    def test_missing_state_file_is_named(self):
        event = {"source": "compact"}
        self.assertIn("не знайдено", compaction.handle(event, ctx_for("SessionStart", event))["context"])
        self.assertIsNone(compaction.handle({"source": "startup"}, ctx_for("SessionStart")))


class PastesTest(IsolatedTestCase):
    def setUp(self):
        super().setUp()
        self.topic = self.make_topic()
        self.set_role("manager", self.topic)

    def submit(self, text):
        event = {"prompt": text}
        return pastes.handle(event, ctx_for("UserPromptSubmit", event))

    def test_off_by_default(self):
        self.assertIsNone(self.submit("я" * 5000))
        self.assertFalse((self.topic / "input").exists())

    def test_saves_a_human_paste_byte_for_byte_without_a_final_newline(self):
        os.environ["CLAUDE_PLUGIN_OPTION_SAVE_PASTES"] = "true"
        os.environ["CLAUDE_PLUGIN_OPTION_PASTE_MIN_CHARS"] = "200"
        prompt = "\ufeff \t\r\nPlease explain <teammate-message> " + "word " * 50
        self.assertIsNotNone(self.submit(prompt))
        (saved,) = (self.topic / "input" / "pastes").glob("*.md")
        self.assertEqual(saved.read_bytes(), prompt.encode("utf-8"))

    def test_saved_once_with_owner_only_access(self):
        os.environ["CLAUDE_PLUGIN_OPTION_SAVE_PASTES"] = "true"
        os.environ["CLAUDE_PLUGIN_OPTION_PASTE_MIN_CHARS"] = "500"
        self.assertIsNone(self.submit("коротко"))
        first = self.submit("рядок вставки\n" * 100)
        second = self.submit("рядок вставки\n" * 100)
        self.assertEqual(first, second)
        files = list((self.topic / "input" / "pastes").glob("*.md"))
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].stat().st_mode & 0o777, 0o600)
        self.assertEqual(files[0].read_text(encoding="utf-8"), "рядок вставки\n" * 100)
        self.assertIsNone(self.submit("<task-notification>" + "x" * 900))


class RoleContextTest(IsolatedTestCase):
    def test_role_session_learns_task_paths(self):
        topic = self.make_topic(task="report-3")
        self.set_role("executor", topic, "report-3")
        context = role_context.handle({"source": "startup"}, ctx_for("SessionStart"))["context"]
        self.assertIn("виконавець", context)
        self.assertIn(str(topic / "records" / "report-3" / "brief.md"), context)
        self.assertIn("method.md", context)

    def test_no_role_hint_only_inside_a_topic(self):
        topic = self.make_topic()
        hint = role_context.handle({"source": "startup", "cwd": str(topic)}, ctx_for("SessionStart"))
        self.assertIn("без ролі", hint["context"])
        self.assertIsNone(role_context.handle({"source": "startup", "cwd": str(self.tmp)}, ctx_for("SessionStart")))
        self.assertIsNone(role_context.handle({"source": "resume", "cwd": str(topic)}, ctx_for("SessionStart")))


class WordsTest(IsolatedTestCase):
    def test_plural_agreement(self):
        from agent_workflow.words import plural
        forms = ("підагент", "підагенти", "підагентів")
        self.assertEqual([plural(n, *forms) for n in (1, 2, 5, 11, 21, 22, 112)],
                         ["1 підагент", "2 підагенти", "5 підагентів", "11 підагентів", "21 підагент", "22 підагенти",
                          "112 підагентів"])
