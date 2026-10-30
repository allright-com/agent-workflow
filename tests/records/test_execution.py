from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "lib"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from agent_workflow.records import task_check, task_new, topic_init
from agent_workflow.records.criteria import run_criterion, safe_measure
from support import RUNNER, fill_brief, write_delivery


class ExecutionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix=".execution-", dir=str(Path(__file__).parent))
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.file = self.root / "input with spaces.txt"
        self.file.write_text("present\npresent\nlast line", encoding="utf-8")

    def test_each_allowlisted_command_measures_a_consequence(self):
        commands = [("grep -c '^present$' 'input with spaces.txt'", 2),
                    ("grep -c -E '^present$|^last line$' 'input with spaces.txt'", 3),
                    ("wc -l 'input with spaces.txt'", 2),
                    ("test -f 'input with spaces.txt'", 0), ("test -e missing.txt", 1),
                    ("ls . | wc -l", 1), ("ls | wc -l", 1)]
        for command, expected in commands:
            measured = safe_measure(command, self.root)
            self.assertEqual(measured["code"], 0, measured)
            self.assertEqual(measured["actual"], expected)

    def test_grep_zero_output_is_valid_even_with_exit_one(self):
        measured = safe_measure("grep -c absent 'input with spaces.txt'", self.root)
        self.assertEqual((measured["actual"], measured["exit_code"]), (0, 1))

    def test_shell_fragments_and_unlisted_commands_are_never_executed(self):
        for command in ("touch marker", "wc -l 'input with spaces.txt'; touch marker", "test -f x && touch marker",
                        "ls . | wc -l | touch marker", "grep -r -c present .", "wc -l ../outside",
                        "grep -c present /etc/passwd", "wc -l *.txt"):
            measured = safe_measure(command, self.root)
            self.assertEqual(measured["code"], 2, command)
        measured = safe_measure("grep -c '$(touch marker)' 'input with spaces.txt'", self.root)
        self.assertEqual(measured["code"], 0, measured)
        self.assertFalse((self.root / "marker").exists())

    def test_invalid_regex_and_nonregular_files_are_unverified(self):
        self.assertEqual(safe_measure("grep -c -E '[' 'input with spaces.txt'", self.root)["code"], 2)
        self.assertEqual(safe_measure("wc -l .", self.root)["code"], 2)

    def test_positive_control_must_itself_pass(self):
        item = {"id": "C1", "command": "grep -c absent 'input with spaces.txt'", "expected": "0",
                "control_command": "grep -c absent 'input with spaces.txt'", "control_expected": "1", "cwd": "topic"}
        measured = run_criterion(item, self.root)
        self.assertEqual(measured["code"], 1, measured)
        item["control_command"] = "grep -c present 'input with spaces.txt'"
        item["control_expected"] = "2"
        self.assertEqual(run_criterion(item, self.root)["code"], 0)

    def test_manual_or_additional_steps_stay_unverified(self):
        item = {"id": "C1", "command": None, "expected": "три розбіжності"}
        self.assertEqual(run_criterion(item, self.root)["code"], 2)
        item.update(command="wc -l 'input with spaces.txt'", expected="2", additional_steps=True)
        measured = run_criterion(item, self.root)
        self.assertEqual(measured["code"], 2)
        self.assertNotIn("actual", measured)

    def test_cli_round_trip_and_exit_codes(self):
        topic = self.root / "topic with spaces"
        commands = [(0, ["topic", "init", str(topic), "--title", "Навчальна тема", "--owner", "topic-manager", "--json"]),
                    (0, ["task", "new", "Навчальна робота", "--topic", str(topic), "--json"]),
                    (1, ["task", "check", "task-1", "--topic", str(topic), "--json"]),
                    (2, ["task"]),
                    (2, ["task", "accept", "task-1", "--topic", str(topic)]),
                    (3, ["topic", "status", "--topic", str(self.root / "missing"), "--json"])]
        for expected, arguments in commands:
            completed = subprocess.run([sys.executable, "-I", str(RUNNER)] + arguments, capture_output=True)
            self.assertEqual(completed.returncode, expected, completed.stderr or completed.stdout)
            if expected == 2:
                self.assertIn("помилка:", completed.stderr.decode("utf-8"))
            if "--json" in arguments:
                self.assertEqual(json.loads(completed.stdout)["code"], expected)
        fill_brief(topic, "task-1")
        write_delivery(topic, "task-1")
        completed = subprocess.run([sys.executable, "-I", str(RUNNER), "task", "check", "task-1", "--delivery", "--run", "--json"],
                                   cwd=str(topic / "work/task-1"), capture_output=True)
        self.assertEqual(completed.returncode, 0, completed.stderr or completed.stdout)
        self.assertTrue(all(item["status"] == "verified" for item in json.loads(completed.stdout)["checks"]))

    def test_run_detects_changed_artifact(self):
        topic_init(self.root, "Тема", "topic-manager")
        task_id = task_new(self.root, "Текст")["task_id"]
        fill_brief(self.root, task_id)
        write_delivery(self.root, task_id)
        self.assertEqual(task_check(self.root, task_id, True, True)["code"], 0)
        (self.root / "work" / task_id / "result.txt").write_text("помилка\n", encoding="utf-8")
        self.assertEqual(task_check(self.root, task_id, True, True)["code"], 1)
