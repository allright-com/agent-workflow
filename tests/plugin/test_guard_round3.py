"""Recorded reference decisions cover development commands and literal shell limitations."""
from __future__ import annotations

import io
import json
from pathlib import Path
import shutil
import tempfile

from tests.plugin.helpers import IsolatedTestCase
from tests.plugin.test_boundaries import bash
from agent_workflow.hooks import coordinator
from agent_workflow.hooks.handlers import outbound, write_scope

MATRIX = json.loads(Path(__file__).with_name("guard_reference.json").read_text(encoding="utf-8"))


class ReferenceGuardTest(IsolatedTestCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        # Recorded commands already contain quoting from their original fixtures.
        self.tmp = Path(tempfile.mkdtemp(prefix="aw-reference-", dir=self.tmp.parent))
        self.topic = self.make_topic(task="task-a")
        self.work = self.topic / "work/task-a"
        self.outside = self.topic / "shared"
        (self.work / "subdir").mkdir(parents=True)
        self.outside.mkdir()
        (self.outside / "child").mkdir()
        (self.work / "link").symlink_to(self.outside / "child", target_is_directory=True)
        (self.outside / "logical-link").symlink_to(self.work / "subdir", target_is_directory=True)
        fixtures = {"body-one.md": "FIRST_ROUND2_BODY", "body-two.md": "SECOND_ROUND2_BODY",
                    "body-limit.md": "a" * 11989 + "VISIBLE_END", "body-over.md": "a" * 12001,
                    "body-wide.md": "я" * 11989 + "VISIBLE_END", "body-large-one.md": "a" * 11000,
                    "body-large-two.md": "b" * 11000, "body.md": "Synthetic body\n"}
        for name, text in fixtures.items():
            (self.work / name).write_text(text, encoding="utf-8")
        (self.work / "not-utf8.bin").write_bytes(b"\xff\xfe")
        (self.work / ".git/objects").mkdir(parents=True)
        (self.work / ".git/refs").mkdir()
        (self.work / ".git/HEAD").write_text("ref: refs/heads/synthetic\n", encoding="utf-8")
        (self.work / ".git/config").write_text(
            '[core]\nrepositoryformatversion = 0\n[remote "origin"]\nurl = https://github.com/example/project.git\n',
            encoding="utf-8")

    def check_matrix(self, rows):
        for row in rows:
            with self.subTest(name=row["name"], role=row["role"], command=row["command"]):
                self.set_role(row["role"], self.topic, "task-a")
                command = row["command"].replace("{work}", str(self.work))
                command = command.replace("{outside}", str(self.outside))
                event = bash(command, self.work)
                sink = io.StringIO()
                coordinator.main(["c", "PreToolUse"], stdin=io.StringIO(json.dumps(event)), stdout=sink,
                                 discover_handlers=lambda: ([outbound, write_scope], []))
                output = json.loads(sink.getvalue()) if sink.getvalue() else {}
                actual = output.get("hookSpecificOutput", {}).get("permissionDecision", "pass")
                self.assertEqual(actual, row["expected"])

    def test_all_69_development_commands_pass_for_both_restricted_roles(self):
        self.assertEqual(len(MATRIX["safe"]), 138)
        self.check_matrix(MATRIX["safe"])

    def test_partial_audit_forms_match_the_reference(self):
        self.assertGreater(len(MATRIX["forms"]), 100)
        self.check_matrix(MATRIX["forms"])

    def test_previous_regression_inputs_match_the_reference(self):
        self.assertGreater(len(MATRIX["legacy"]), 200)
        self.check_matrix(MATRIX["legacy"])
