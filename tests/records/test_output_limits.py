from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock


sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "lib"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from agent_workflow.records import doc_check, task_check, task_new, task_transition, topic_init
from agent_workflow.records import storage
from agent_workflow.records.documents import check_document
from support import fill_brief, write_delivery


class OutputLimitTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(dir=str(Path(__file__).parent))
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "topic"
        self.assertEqual(topic_init(self.root, "Навчальна тема", "topic-manager")["code"], 0)

    def task(self, submitted=False):
        outcome = task_new(self.root, "Навчальна робота")
        self.assertEqual(outcome["code"], 0, outcome)
        task_id = outcome["task_id"]
        fill_brief(self.root, task_id)
        write_delivery(self.root, task_id)
        if submitted:
            outcome = task_transition(self.root, task_id, "submit")
            self.assertEqual(outcome["code"], 0, outcome)
        return task_id

    def snapshot(self):
        return {str(path.relative_to(self.root)): path.read_bytes() if path.is_file() else None
                for path in self.root.rglob("*")}

    def pad(self, path, size):
        original = path.read_bytes()
        path.write_bytes(original + b"\n" + b"a" * (size - len(original) - 1))
        self.assertEqual(path.stat().st_size, size)
        self.assertEqual(doc_check([path])["code"], 0)
        return original

    def test_topic_growth_is_refused_before_counter_index_or_task_changes(self):
        path = self.root / "topic.md"
        original = self.pad(path, storage.MAX_DOCUMENT_BYTES - 10)
        before = self.snapshot()
        outcome = task_new(self.root, "Нове доручення")
        self.assertEqual(outcome["code"], 2, outcome)
        self.assertIn("topic.md", outcome["message"])
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(doc_check([path])["code"], 0)
        path.write_bytes(original)
        self.assertEqual(task_new(self.root, "Контроль лічильника")["task_id"], "task-1")

    def test_closing_line_cannot_make_a_submitted_brief_unreadable(self):
        task_id = self.task()
        path = self.root / "records" / task_id / "brief.md"
        self.pad(path, storage.MAX_DOCUMENT_BYTES - 14)
        self.assertEqual(task_transition(self.root, task_id, "submit")["code"], 0)
        self.assertEqual(path.stat().st_size, storage.MAX_DOCUMENT_BYTES - 10)
        before = self.snapshot()
        outcome = task_transition(self.root, task_id, "accept", evidence="Перевірено критерії")
        self.assertEqual(outcome["code"], 2, outcome)
        self.assertIn("brief.md", outcome["message"])
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(doc_check([path])["code"], 0)

    def test_acceptance_generation_checks_utf8_bytes_before_any_change(self):
        task_id = self.task(submitted=True)
        before = self.snapshot()
        outcome = task_transition(self.root, task_id, "accept", evidence="я" * (storage.MAX_DOCUMENT_BYTES // 2))
        self.assertEqual(outcome["code"], 2, outcome)
        self.assertIn("acceptance.md", outcome["message"])
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(task_transition(self.root, task_id, "accept", evidence="Критерії повторено")["code"], 0)

    def test_document_at_the_exact_byte_limit_remains_readable_after_write(self):
        path = self.root / "topic.md"
        self.pad(path, storage.MAX_DOCUMENT_BYTES)
        snapshot = storage.Snapshot(self.root)
        snapshot.write("topic.md", path.read_text(encoding="utf-8"), document=True)
        self.assertEqual(doc_check([path])["code"], 0)
        self.assertEqual(len(snapshot.files["topic.md"].encode("utf-8")), storage.MAX_DOCUMENT_BYTES)

    def test_return_and_cancel_leave_oversized_delivery_unread(self):
        original_read = os.read
        for size in (storage.MAX_DOCUMENT_BYTES + 1, storage.MAX_FILE_BYTES + 1):
            for action in ("return", "cancel"):
                with self.subTest(size=size, action=action):
                    task_id = self.task(submitted=True)
                    base = self.root / "records" / task_id
                    path = base / "delivery.md"
                    with path.open("r+b") as stream:
                        stream.truncate(size)
                    inode = path.stat().st_ino
                    digest = self.digest(path)
                    def refuse_delivery_read(descriptor, count):
                        self.assertNotEqual(os.fstat(descriptor).st_ino, inode,
                                            "Oversized rejected deliveries must not be read or hashed")
                        return original_read(descriptor, count)
                    with mock.patch.object(os, "read", refuse_delivery_read):
                        outcome = task_transition(self.root, task_id, action, reason="Здача завелика",
                                                  authority="Навчальне повноваження")
                    self.assertEqual(outcome["code"], 0, outcome)
                    self.assertEqual(path.stat().st_size, size)
                    self.assertEqual(self.digest(path), digest)
                    expected = "running" if action == "return" else "cancelled"
                    self.assertEqual(check_document((base / "brief.md").read_text())["header"]["status"], expected)
                    event_path = next((base / "history").glob("*-" + action + ".json"))
                    event = json.loads(event_path.read_text())
                    self.assertFalse(event["delivery_archived"])
                    self.assertEqual(event["delivery_bytes_at_least"], size)
                    self.assertIn("delivery_defect", event)
                    self.assertNotIn("delivery_revision", event)
                    self.assertFalse(list((base / "history").glob("*-" + action + "-delivery.md")))
                    if action == "return":
                        act = (base / "acceptance.md").read_text()
                        self.assertIn("не прочитано", act)
                        self.assertIn("копії здачі в history/ немає", act)
                        self.assertNotIn("sha256 None", act)

    @staticmethod
    def digest(path):
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(65536), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def test_numbered_control_output_does_not_start_an_evidence_item(self):
        task_id = self.task()
        path = self.root / "records" / task_id / "delivery.md"
        original = path.read_text(encoding="utf-8")
        for output in ("1. passed", "C2: passed", "- C9. passed"):
            with self.subTest(output=output):
                path.write_text(original.replace("```text\n1\n```", "```text\n" + output + "\n```"), encoding="utf-8")
                outcome = task_check(self.root, task_id, delivery=True)
                self.assertEqual(outcome["code"], 0, outcome)

    def test_criterion_examples_in_fences_remain_in_their_original_item(self):
        task_id = self.task()
        path = self.root / "records" / task_id / "brief.md"
        original = path.read_text(encoding="utf-8")
        start = original.index("\nC2.")
        for fence in ("```", "~~~", "````"):
            with self.subTest(fence=fence):
                example = "\n\n" + fence + "text\nC99. example\n1. example\n" + fence + "\n"
                path.write_text(original[:start] + example + original[start:], encoding="utf-8")
                outcome = task_check(self.root, task_id, run=True)
                self.assertEqual(outcome["code"], 2, outcome)
                self.assertEqual([item["id"] for item in outcome["criteria"]], ["C1", "C2"])
                self.assertIn("C99. example", outcome["criteria"][0]["text"])
                self.assertEqual(outcome["checks"][0]["status"], "unverified")
                self.assertEqual(outcome["checks"][1]["status"], "verified")

    def test_real_evidence_item_still_ends_the_previous_item(self):
        task_id = self.task()
        path = self.root / "records" / task_id / "delivery.md"
        original = path.read_text(encoding="utf-8")
        path.write_text(original.replace("```text\n1\n```", "C3: Вивід: 1.\n```text\n1\n```"), encoding="utf-8")
        outcome = task_check(self.root, task_id, delivery=True)
        self.assertEqual(outcome["code"], 1, outcome)
        self.assertTrue(any("позитивного контролю" in error for error in outcome["errors"]), outcome)
