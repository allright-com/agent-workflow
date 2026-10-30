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


class NoteActionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=str(Path(__file__).parent))
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "topic"
        self.assertEqual(topic_init(self.root, "Навчальна тема", "topic-manager")["code"], 0)
        self.assertEqual(task_new(self.root, "Навчальна робота")["code"], 0)
        fill_brief(self.root, "task-1")
        write_delivery(self.root, "task-1")
        self.brief = self.root / "records/task-1/brief.md"
        self.prefix = self.brief.read_text().split("## Критерій приймання")[0]
        self.required = self.root / "work/task-1/required.txt"
        self.assertFalse(self.required.exists())
        missing = subprocess.run(["test", "-f", str(self.required)], capture_output=True)
        self.assertEqual(missing.returncode, 1)

    def criterion(self, note, control=False):
        if control:
            text = "C1. `grep -c absent work/task-1/result.txt` → 0.\nПозитивний контроль: "
        else:
            text = "C1. "
        self.brief.write_text(self.prefix + "## Критерій приймання\n\n" + text +
                              "`wc -l work/task-1/result.txt` → 1 (" + note + ").\n")

    def assert_action_is_unverified(self, control):
        notes = (
            "потім перевір `test -f work/task-1/required.txt` → 0",
            "потім перевір `test -f work/task-1/required.txt`",
            "потім перевір required.txt → 0",
            "потім перевір required.txt, очікується: 0",
            "потім перевір required.txt, Очікується 0",
            "потім перевір required.txt, ОЧІКУЮТЬСЯ: 0",
            "відомий рядок (потім перевір required.txt → 0)",
            "той самий `wc -l` підрахунок",
        )
        for note in notes:
            with self.subTest(note=note):
                self.criterion(note, control=control)
                with mock.patch.object(criteria, "open_file", side_effect=AssertionError("Must not open measurements")), \
                        mock.patch.object(criteria, "read_bytes", side_effect=AssertionError("Must not read measurements")), \
                        mock.patch.object(criteria.subprocess, "run", side_effect=AssertionError("Must not execute measurements")):
                    form = task_check(self.root, "task-1")
                self.assertEqual(form["code"], 0, form)
                self.assertEqual([warning["id"] for warning in form.get("warnings", [])], ["C1"])
                self.assertIn("--run", form["warnings"][0]["message"])
                outcome = task_check(self.root, "task-1", run=True)
                self.assertEqual(outcome["code"], 2, outcome)
                self.assertEqual(outcome["checks"][0]["status"], "unverified")
                self.assertFalse(self.required.exists())

    def test_primary_note_actions_warn_before_running_and_stay_unverified(self):
        self.assert_action_is_unverified(control=False)

    def test_control_note_actions_warn_before_running_and_stay_unverified(self):
        self.assert_action_is_unverified(control=True)

    def test_cli_warns_in_text_and_json_and_does_not_verify_the_extra_action(self):
        for control in (False, True):
            with self.subTest(control=control):
                self.criterion("потім перевір `test -f work/task-1/required.txt` → 0", control=control)
                command = [sys.executable, "-I", str(RUNNER), "task", "check", "task-1", "--topic", str(self.root)]
                text = subprocess.run(command, capture_output=True, text=True)
                self.assertEqual(text.returncode, 0, text.stderr)
                self.assertIn("Попередження", text.stdout)
                self.assertIn("C1", text.stdout)
                structured = subprocess.run(command + ["--json"], capture_output=True, text=True)
                self.assertEqual(structured.returncode, 0, structured.stderr)
                self.assertEqual(json.loads(structured.stdout)["warnings"][0]["id"], "C1")
                measured = subprocess.run(command + ["--run", "--json"], capture_output=True, text=True)
                self.assertEqual(measured.returncode, 2, measured.stderr)
                self.assertEqual(json.loads(measured.stdout)["checks"][0]["status"], "unverified")

    def test_plain_and_nested_notes_still_verify_without_warnings(self):
        for control in (False, True):
            for note in ("відомий рядок", "межа (включно); цього досить"):
                with self.subTest(control=control, note=note):
                    self.criterion(note, control=control)
                    form = task_check(self.root, "task-1")
                    self.assertEqual(form["code"], 0, form)
                    self.assertFalse(form.get("warnings"), form)
                    outcome = task_check(self.root, "task-1", run=True)
                    self.assertEqual(outcome["code"], 0, outcome)
                    self.assertEqual(outcome["checks"][0]["status"], "verified")
                    if control:
                        self.assertEqual(outcome["checks"][0]["control"]["actual"], 1)
