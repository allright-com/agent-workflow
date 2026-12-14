"""Readiness statements, role boundaries, and arbitration through the real coordinator."""
from __future__ import annotations

import io
import json
from unittest import mock

from tests.live_checks import ACCEPTANCE, GOOD, ambiguous_table_headers
from tests.plugin.helpers import IsolatedTestCase
from tests.plugin.test_transcript import final, user_prompt

from agent_workflow import live_check
from agent_workflow.hooks import coordinator
from agent_workflow.hooks.handlers import answer_first, manager_alarm, promise


class ReadinessStopTest(IsolatedTestCase):
    def setUp(self):
        super().setUp()
        self.topic = self.make_topic()
        self.set_role("manager", self.topic)
        self.path = self.topic / "LIVE_CHECK_stand.md"
        self.path.write_text(GOOD, encoding="utf-8")

    def stop(self, text, active=False, **fields):
        event = dict({"hook_event_name": "Stop", "last_assistant_message": text, "cwd": str(self.topic),
                      "stop_hook_active": active}, **fields)
        stream = io.StringIO()
        self.assertEqual(coordinator.main(["coordinator.py", "Stop"], stdin=io.StringIO(json.dumps(event)),
                                          stdout=stream), 0)
        return json.loads(stream.getvalue()) if stream.getvalue() else None

    def test_no_file_blocks_once_and_requests_a_limit_in_this_final(self):
        text = "Стенд atlas готовий на dev."
        answer = self.stop(text)
        reason = answer["hookSpecificOutput"]["additionalContext"]
        self.assertIn("У цьому фіналі назви межу перевірки", reason)
        self.assertIn("на живому не звірено", reason)
        self.assertIsNone(self.stop(text, active=True))

    def test_matching_caveat_passes_without_a_file(self):
        self.assertIsNone(self.stop("Стенд atlas готовий на dev, на живому не звірено."))

    def test_caveat_for_another_subject_does_not_cover_the_claim(self):
        self.assertIsNotNone(self.stop("Стенд atlas готовий на dev. Сторінка status на живому не звірена."))

    def test_matching_file_passes_and_can_supply_one_omitted_environment(self):
        for text in ("Стенд atlas готовий на dev.", "Стенд ATLAS готовий."):
            with self.subTest(claim=text):
                self.assertIsNone(self.stop(text + " Доказ: `LIVE_CHECK_stand.md`."))

    def test_other_subject_or_environment_does_not_cover_the_claim(self):
        for replacement in ("стенд beta", "сторінка atlas"):
            with self.subTest(subject=replacement):
                self.path.write_text(GOOD.replace("стенд atlas", replacement), encoding="utf-8")
                self.assertIsNotNone(self.stop("Стенд atlas готовий на dev. Доказ: `LIVE_CHECK_stand.md`."))
        self.path.write_text(GOOD, encoding="utf-8")
        self.assertIsNotNone(self.stop("Стенд atlas готовий на prod. Доказ: `LIVE_CHECK_stand.md`."))

    def test_named_version_and_snapshot_must_match(self):
        text = GOOD.replace("середовище: dev", "середовище: dev; версія: 2; зріз: sample-1")
        self.path.write_text(text, encoding="utf-8")
        for version, snapshot, passes in (("2", "sample-1", True), ("3", "sample-1", False),
                                           ("2", "sample-2", False)):
            with self.subTest(version=version, snapshot=snapshot):
                answer = self.stop("Стенд atlas на dev версія {} зріз {} готовий. Доказ: `LIVE_CHECK_stand.md`."
                                   .format(version, snapshot))
                self.assertEqual(answer is None, passes)

    def test_form_only_findings_do_not_cover_manager_readiness(self):
        text = GOOD.replace("| так |", "| ні |") + "| другий вимір | 4 | 5 | ні |\n\n" + ACCEPTANCE
        self.path.write_text(text, encoding="utf-8")
        form_run = "Стенд atlas готовий на dev. Перевірка `agent-workflow doc live-check --form LIVE_CHECK_stand.md`."
        self.assertIsNotNone(self.stop(form_run))
        decision = ACCEPTANCE.replace("Цю розбіжність приймаю", "Другий вимір приймаю")
        self.path.write_text(text + decision, encoding="utf-8")
        self.assertIsNone(self.stop("Стенд atlas готовий на dev. Доказ `LIVE_CHECK_stand.md`."))

    def test_an_unbordered_row_cannot_hide_a_mismatch_from_stop(self):
        text = GOOD + "| час | 1 | 1 | так\nзалишок | 2 | 3 | ні |\n"
        self.path.write_text(text, encoding="utf-8")
        claim = "Стенд atlas готовий на dev. Доказ `LIVE_CHECK_stand.md`."
        self.assertEqual(live_check.claim_status(claim, self.topic), "unsupported")
        self.assertIsNotNone(self.stop(claim))
        self.path.write_text(text + ACCEPTANCE, encoding="utf-8")
        self.assertIsNone(self.stop(claim))

    def test_ambiguous_tables_and_bracketed_replies_do_not_cover_a_claim(self):
        claim = "Стенд atlas готовий на dev. Доказ `LIVE_CHECK_stand.md`."
        for header in ambiguous_table_headers():
            with self.subTest(header=header):
                self.path.write_text(GOOD + header + "|---|---|---|---|\n| залишок | 2 | 3 | ні |\n",
                                     encoding="utf-8")
                answer = self.stop(claim)
                self.assertIsNotNone(answer)
                self.assertIn("звірки з живим", answer["hookSpecificOutput"]["additionalContext"])
        for words, covered in (("[…]", False), ("(так)", False), ("\u034f\ufe0f", False),
                               ("ОК", True), ("так", True), ("+", True)):
            with self.subTest(words=words):
                text = GOOD.replace("| так |", "| ні |") + ACCEPTANCE.replace("Цю розбіжність приймаю", words)
                self.path.write_text(text, encoding="utf-8")
                self.assertEqual(self.stop(claim) is None, covered)

    def test_cited_subject_kind_uses_strict_form_and_literal_coordinates(self):
        good = GOOD.replace("стенд atlas", "панель atlas").replace(
            "середовище: dev", "середовище: dev; версія: RC-2; зріз: Sample-A")
        claim = "Панель ATLAS готова на dev версії RC-2 зрізу Sample-A. Доказ `LIVE_CHECK_stand.md`."
        self.path.write_text(good.replace("| так |", "| ні |"), encoding="utf-8")
        self.assertIsNotNone(self.stop(claim))
        self.path.write_text(good, encoding="utf-8")
        self.assertIsNone(self.stop(claim))
        for old, new in (("RC-2", "rc-2"), ("Sample-A", "Sample-B"), ("dev", "test"), ("ATLAS", "OTHER")):
            with self.subTest(coordinate=old):
                self.assertIsNotNone(self.stop(claim.replace(old, new)))

    def test_uncited_invalid_and_legacy_files_do_not_cover_the_claim(self):
        self.assertIsNotNone(self.stop("Стенд atlas готовий на dev."))
        for text in (GOOD.replace("| так |", "| ні |"),
                     GOOD.replace("Предмет: стенд atlas; середовище: dev\n", "")):
            with self.subTest(file=text):
                self.path.write_text(text, encoding="utf-8")
                self.assertIsNotNone(self.stop("Стенд atlas готовий на dev. Доказ: `LIVE_CHECK_stand.md`."))

    def test_conflicting_evidence_scopes_cannot_supply_an_omitted_environment(self):
        other = self.topic / "LIVE_CHECK_prod.md"
        other.write_text(GOOD.replace("середовище: dev", "середовище: prod"), encoding="utf-8")
        files = " Докази: `LIVE_CHECK_stand.md`, `LIVE_CHECK_prod.md`."
        self.assertIsNotNone(self.stop("Стенд atlas готовий." + files))
        self.assertIsNone(self.stop("Стенд atlas готовий на dev." + files))

    def test_each_claim_needs_its_own_evidence_or_caveat(self):
        self.assertIsNotNone(self.stop("Стенд atlas готовий на dev. Сторінка status готова на dev. "
                                       "Доказ: `LIVE_CHECK_stand.md`."))
        self.assertIsNone(self.stop("Стенд atlas готовий на dev. Сторінка status готова на dev, "
                                   "на живому не звірено. Доказ: `LIVE_CHECK_stand.md`."))

    def test_executor_researcher_and_unset_role_pass(self):
        for role in ("executor", "researcher", ""):
            with self.subTest(role=role):
                self.set_role(role, self.topic)
                self.assertIsNone(self.stop("Стенд atlas готовий на dev."))

    def test_undefined_claim_passes_but_stays_undefined(self):
        text = "Готово, можна користуватися."
        self.assertIsNone(self.stop(text))
        self.assertEqual(live_check.claim_status(text, self.topic), "undefined")

    def test_nonclaims_quotes_conditions_negations_and_intermediate_steps_pass(self):
        for text in ('Цитата: «Стенд atlas готовий на dev».', '> Стенд atlas готовий на dev.',
                     '```python\nСтенд atlas готовий на dev.\n```',
                     'Якщо стенд atlas готовий на dev, починаємо.', 'Стенд atlas буде готовий на dev.',
                     'Стенд atlas не готовий на dev.', 'Стенд atlas готовий на dev?',
                     'План стенд atlas готовий.', 'Стенд atlas готовий до перевірки.'):
            with self.subTest(claim=text):
                self.assertIsNone(self.stop(text))

    def test_plain_fences_are_messages_for_people(self):
        for fence in ("```", "```text"):
            with self.subTest(fence=fence):
                self.assertIsNotNone(self.stop(fence + "\nСтенд atlas готовий на dev.\n```"))

    def test_transcript_fallback_uses_the_same_claim_check(self):
        path = self.topic / "synthetic.jsonl"
        path.write_text("\n".join(json.dumps(entry) for entry in
                                 [user_prompt("Перевір стенд", "p1"), final("Стенд atlas готовий на dev.")]),
                        encoding="utf-8")
        self.assertIsNotNone(self.stop(None, transcript_path=str(path)))

    def test_existing_stop_checks_keep_priority_and_only_one_feedback_is_emitted(self):
        for earlier in (promise, manager_alarm):
            with self.subTest(handler=earlier.__name__):
                with mock.patch.object(earlier, "handle", return_value={"decision": "block", "reason": "existing"}):
                    answer = self.stop("Стенд atlas готовий на dev.")
                    self.assertEqual(answer, {"hookSpecificOutput": {"hookEventName": "Stop",
                                                                    "additionalContext": "existing"}})
                    self.assertIsNone(self.stop("Стенд atlas готовий на dev.", active=True))


class ReadinessPromptTest(IsolatedTestCase):
    def test_only_manager_human_prompts_get_the_one_line_reminder(self):
        for role in ("manager", "executor", "researcher"):
            with self.subTest(role=role):
                self.set_role(role, self.make_topic(name=role))
                event = {"prompt": "Перевір стенд", "prompt_id": role}
                answer = answer_first.handle(event, coordinator.Context(event, event_name="UserPromptSubmit"))
                if role == "manager":
                    self.assertIn("на живому не звірено", answer["context"])
                    self.assertIn('"дев" / "локально"', answer["context"])
                    self.assertEqual(len(answer["context"].splitlines()), 1)
                else:
                    self.assertIsNone(answer)

    def test_service_prompt_does_not_get_the_readiness_reminder(self):
        self.set_role("manager", self.make_topic())
        event = {"prompt": "<task-notification><task-id>x</task-id><status>completed</status></task-notification>"}
        answer = answer_first.handle(event, coordinator.Context(event, event_name="UserPromptSubmit"))
        self.assertNotIn("на живому не звірено", (answer or {}).get("context", ""))
