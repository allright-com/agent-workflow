from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "lib"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from agent_workflow.records import task_check, task_new, topic_init
from agent_workflow.records import criteria
from support import RUNNER, fill_brief, write_delivery


class ExpectationNoteTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(dir=str(Path(__file__).parent))
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "topic"
        self.assertEqual(topic_init(self.root, "Навчальна тема", "topic-manager")["code"], 0)
        self.assertEqual(task_new(self.root, "Навчальна робота")["code"], 0)
        fill_brief(self.root, "task-1")
        write_delivery(self.root, "task-1")
        self.brief = self.root / "records/task-1/brief.md"
        self.prefix = self.brief.read_text().split("## Критерій приймання")[0]

    def criterion(self, text):
        self.brief.write_text(self.prefix + "## Критерій приймання\n\n" + text + "\n")

    def test_plain_control_explanation_verifies_three_items_and_one_known_row(self):
        (self.root / "work/task-1/memo.md").write_text("- one\n- two\n- three\n")
        self.prefix += "\n| Підсумок | 10 одиниць |\n\n"
        self.criterion("1. `grep -c '^- ' work/task-1/memo.md` → 3.\n"
                       "   Позитивний контроль: `grep -c '^| Підсумок | 10 одиниць' records/task-1/brief.md` "
                       "→ 1 (той самий підрахунок бачить відомий рядок).")
        outcome = task_check(self.root, "task-1", run=True)
        self.assertEqual(outcome["code"], 0, outcome)
        self.assertEqual(outcome["checks"][0]["status"], "verified")
        self.assertEqual(outcome["checks"][0]["actual"], 3)
        self.assertEqual(outcome["checks"][0]["control"]["actual"], 1)

    def test_notes_follow_counts_bounds_empty_output_and_exit_codes(self):
        cases = (
            ("wc -l work/task-1/result.txt", "1 (відомий рядок).", "wc -l work/task-1/result.txt", "1 (контроль)."),
            ("wc -l work/task-1/result.txt", "≥ 1 (один; цього досить).", "wc -l work/task-1/result.txt", "≥ 1 (контроль)."),
            ("wc -l work/task-1/result.txt", "≤ 2 (межа (включно)).", "wc -l work/task-1/result.txt", "≤ 2 (контроль)."),
            ("grep -c absent work/task-1/result.txt", "порожньо (збігів немає).", "wc -l work/task-1/result.txt", "1 (контроль)."),
            ("test -f work/task-1/result.txt", "код виходу 0 (файл є).", "test -f work/task-1/result.txt", "код 0 (контроль)."),
        )
        for command, expected, control, control_expected in cases:
            with self.subTest(expected=expected):
                self.criterion("C1. `{}` → {}\nПозитивний контроль: `{}` → {}".format(
                    command, expected, control, control_expected))
                outcome = task_check(self.root, "task-1", run=True)
                self.assertEqual(outcome["code"], 0, outcome)
                self.assertEqual(outcome["checks"][0]["status"], "verified")
                self.assertFalse(task_check(self.root, "task-1").get("warnings"))

    def test_wrong_number_with_a_note_still_fails_the_measurement(self):
        for expected, control_expected in (("2 (два рядки).", "1 (контроль)."),
                                           ("1 (рядок).", "2 (два збіги).")):
            with self.subTest(expected=expected, control=control_expected):
                self.criterion("C1. `wc -l work/task-1/result.txt` → " + expected +
                               "\nПозитивний контроль: `wc -l work/task-1/result.txt` → " + control_expected)
                outcome = task_check(self.root, "task-1", run=True)
                self.assertEqual(outcome["code"], 1, outcome)
                self.assertEqual(outcome["checks"][0]["status"], "failed")
                self.assertFalse(task_check(self.root, "task-1").get("warnings"))

    def test_unparenthesized_tails_are_warned_about_without_changing_form_exit(self):
        for primary, control in (("1 рядок.", "1."), ("1.", "1 відомий рядок.")):
            with self.subTest(primary=primary, control=control):
                self.criterion("C1. `wc -l work/task-1/result.txt` → " + primary +
                               "\nПозитивний контроль: `wc -l work/task-1/result.txt` → " + control)
                form = task_check(self.root, "task-1")
                self.assertEqual(form["code"], 0, form)
                self.assertEqual([warning["id"] for warning in form.get("warnings", [])], ["C1"])
                self.assertIn("ціл", form["warnings"][0]["message"])
                outcome = task_check(self.root, "task-1", run=True)
                self.assertEqual(outcome["code"], 2, outcome)
                self.assertEqual(outcome["checks"][0]["status"], "unverified")

    def test_form_names_every_unsupported_measurable_criterion_without_running_commands(self):
        self.criterion("C1. `wc -l work/task-1/result.txt` → 1.5.\n"
                       "C2. `wc -l work/task-1/result.txt` → 1 рядок.\n"
                       "C3. `python work/task-1/result.txt` → 1.\n"
                       "C4. `wc -l work/task-1/result.txt` → 1.\nПотім відкрий файл.\n"
                       "C5. `wc -l work/task-1/result.txt` → 1.\n"
                       "Позитивний контроль: `wc -l work/task-1/result.txt` → багато.\n"
                       "C6. `wc -l ../outside.txt` → 1.")
        with mock.patch.object(criteria, "open_file", side_effect=AssertionError("Must not open measurement files")), \
                mock.patch.object(criteria, "read_bytes", side_effect=AssertionError("Must not read measurement files")), \
                mock.patch.object(criteria.subprocess, "run", side_effect=AssertionError("Must not execute controls")):
            form = task_check(self.root, "task-1")
        self.assertEqual(form["code"], 0, form)
        self.assertEqual([warning["id"] for warning in form.get("warnings", [])],
                         ["C1", "C2", "C3", "C4", "C5", "C6"])
        self.assertTrue(all(warning["message"].strip() for warning in form["warnings"]))
        self.assertIn("grep -c", form["warnings"][2]["message"])
        self.assertIn("позитивн", form["warnings"][4]["message"])
        self.assertIn("межі теми", form["warnings"][5]["message"])

    def test_manual_criterion_from_template_needs_no_warning(self):
        self.criterion("2. `Прочитай памʼятку` — `звір три поля з навчальним звітом`.\n"
                       "Очікується: кожне поле назване; межа доказу: лише навчальна пара.")
        form = task_check(self.root, "task-1")
        self.assertEqual(form["code"], 0, form)
        self.assertFalse(form.get("warnings"), form)
        outcome = task_check(self.root, "task-1", run=True)
        self.assertEqual(outcome["code"], 2, outcome)
        self.assertEqual(outcome["checks"][0]["status"], "unverified")

    def test_warning_is_visible_in_text_and_json_while_exit_stays_zero(self):
        self.criterion("C1. `wc -l work/task-1/result.txt` → багато.")
        command = [sys.executable, "-I", str(RUNNER), "task", "check", "task-1", "--topic", str(self.root)]
        completed = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("Попередження", completed.stdout)
        self.assertIn("C1", completed.stdout)
        self.assertIn("--run", completed.stdout)
        completed = subprocess.run(command + ["--json"], capture_output=True, text=True)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(json.loads(completed.stdout)["warnings"][0]["id"], "C1")

    def test_note_cannot_hide_fractions_unclosed_parentheses_or_later_actions(self):
        for expected in ("1.5 (рядки).", "1,5 (рядки).", "1 (не закрито.", "1 (рядок) потім відкрий файл.",
                         "1 (рядок); відкрий файл.", "1 (рядок) (ще дія).", "1 (рядок).\nВідкрий файл."):
            with self.subTest(expected=expected):
                self.criterion("C1. `wc -l work/task-1/result.txt` → " + expected)
                outcome = task_check(self.root, "task-1", run=True)
                self.assertEqual(outcome["code"], 2, outcome)
                self.assertEqual(outcome["checks"][0]["status"], "unverified")

    def test_zero_in_a_note_does_not_change_the_control_requirement(self):
        self.criterion("C1. `wc -l work/task-1/result.txt` → 1 (не нуль).")
        self.assertEqual(task_check(self.root, "task-1", run=True)["code"], 0)
        self.criterion("C1. `grep -c absent work/task-1/result.txt` → 0 (збігів немає).")
        self.assertEqual(task_check(self.root, "task-1")["code"], 1)
        self.criterion("C1. `wc -l work/task-1/result.txt` → 1 (не порожньо).\n"
                       "Позитивний контроль: `wc -l work/task-1/result.txt` → 0 (позитивний випадок).")
        self.assertEqual(task_check(self.root, "task-1", run=True)["code"], 1)
