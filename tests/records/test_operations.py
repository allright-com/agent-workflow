from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "lib"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from agent_workflow.records import (doc_check, revision, state_new, state_path, task_check,
                                    task_new, task_transition, topic_init, topic_status)
from agent_workflow.records import operations, storage
from agent_workflow.records.documents import placeholders, replace_fields
from agent_workflow.records.storage import discover_topic
from support import REPO, RUNNER, fill_brief, write_delivery


class OperationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix=".records-", dir=str(Path(__file__).parent))
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "topic with spaces"
        self.assertEqual(topic_init(self.root, "Навчальна тема", "topic-manager")["code"], 0)

    def create_ready_task(self):
        created = task_new(self.root, "Навчальне доручення")
        self.assertEqual(created["code"], 0, created)
        task_id = created["task_id"]
        fill_brief(self.root, task_id)
        self.assertEqual(task_check(self.root, task_id)["code"], 0)
        return task_id

    def create_submitted_task(self):
        task_id = self.create_ready_task()
        write_delivery(self.root, task_id)
        submitted = task_transition(self.root, task_id, "submit")
        self.assertEqual(submitted["code"], 0, submitted)
        return task_id

    def snapshot(self):
        return {str(path.relative_to(self.root)): path.read_bytes() for path in self.root.rglob("*") if path.is_file()}

    def copy_templates(self):
        return Path(shutil.copytree(REPO / "templates", Path(self.temporary.name) / "templates"))

    def assert_template_refusal(self, checked, template, key):
        self.assertNotEqual(checked["code"], 0, checked)
        self.assertIn("templates/" + template + ".md", checked["message"])
        self.assertIn(key, checked["message"])
        self.assertIn("дослівно", checked["message"])

    def test_missing_brief_template_keys_write_no_task_or_counter(self):
        templates = self.copy_templates()
        path = templates / "brief.md"
        original = path.read_text(encoding="utf-8")
        keys = ("<task-id>", "<topic-id і посилання>", "<тека теми>",
                "<тека виконавця та дозволені ресурси>", "<єдиний шлях>")
        for key in keys:
            with self.subTest(key=key):
                path.write_text(original.replace(key, "<змінений заповнювач>"), encoding="utf-8")
                before = self.snapshot()
                paths = sorted(str(p.relative_to(self.root)) for p in self.root.rglob("*"))
                with mock.patch.object(operations, "TEMPLATES", templates):
                    checked = task_new(self.root, "Проба заповнювачів")
                self.assert_template_refusal(checked, "brief", key)
                self.assertEqual(self.snapshot(), before)
                self.assertEqual(sorted(str(p.relative_to(self.root)) for p in self.root.rglob("*")), paths)
                self.assertFalse((self.root / "records/task-1/brief.md").exists())
                self.assertFalse((self.root / "work/task-1").exists())

    def test_missing_acceptance_template_keys_preserve_submitted_documents(self):
        templates = self.copy_templates()
        path = templates / "acceptance.md"
        original = path.read_text(encoding="utf-8")
        keys = [match[0] for match in placeholders(original.split("---", 2)[2])]
        self.assertEqual(len(keys), 15)
        for key in keys:
            with self.subTest(key=key):
                task_id = self.create_submitted_task()
                path.write_text(original.replace(key, "<змінений заповнювач>"), encoding="utf-8")
                before = self.snapshot()
                paths = sorted(str(p.relative_to(self.root)) for p in self.root.rglob("*"))
                with mock.patch.object(operations, "TEMPLATES", templates):
                    checked = task_transition(self.root, task_id, "accept", evidence="Перевірено: " + key)
                self.assert_template_refusal(checked, "acceptance", key)
                self.assertEqual(self.snapshot(), before)
                self.assertEqual(sorted(str(p.relative_to(self.root)) for p in self.root.rglob("*")), paths)
                self.assertFalse((self.root / "records" / task_id / "acceptance.md").exists())

    def test_missing_topic_template_keys_write_no_topic_or_journal(self):
        templates = self.copy_templates()
        path = templates / "topic.md"
        original = path.read_text(encoding="utf-8")
        for index, key in enumerate(("<Назва теми>", "<тека теми>")):
            with self.subTest(key=key):
                root = Path(self.temporary.name) / ("new-topic-" + str(index))
                path.write_text(original.replace(key, "<змінений заповнювач>"), encoding="utf-8")
                with mock.patch.object(operations, "TEMPLATES", templates):
                    checked = topic_init(root, "Проба", "topic-manager")
                self.assert_template_refusal(checked, "topic", key)
                self.assertFalse((root / "topic.md").exists())
                self.assertFalse((root / "records/.operations/journal.json").exists())

    def test_missing_state_template_key_preserves_existing_documents(self):
        templates = self.copy_templates()
        path = templates / "session-state.md"
        key = "<тека теми>"
        path.write_text(path.read_text(encoding="utf-8").replace(key, "<змінений заповнювач>"), encoding="utf-8")
        before = self.snapshot()
        with mock.patch.object(operations, "TEMPLATES", templates):
            checked = state_new(self.root)
        self.assert_template_refusal(checked, "session-state", key)
        self.assertEqual(self.snapshot(), before)
        self.assertFalse((self.root / "records/state/session.md").exists())

    def test_unchanged_templates_fill_command_keys_and_leave_no_fillers_after_acceptance(self):
        created = task_new(self.root, "Проба заповнювачів")
        self.assertEqual(created["code"], 0, created)
        task_id = created["task_id"]
        brief = self.root / "records" / task_id / "brief.md"
        initial = brief.read_text(encoding="utf-8")
        for key in ("<task-id>", "<topic-id і посилання>", "<тека теми>",
                    "<тека виконавця та дозволені ресурси>", "<єдиний шлях>"):
            self.assertNotIn(key, initial)
        self.assertTrue(any(placeholders(initial)))
        fill_brief(self.root, task_id)
        write_delivery(self.root, task_id)
        self.assertEqual(task_transition(self.root, task_id, "submit")["code"], 0)
        accepted = task_transition(self.root, task_id, "accept", evidence="Перевірено заповнювачі")
        self.assertEqual(accepted["code"], 0, accepted)
        self.assertFalse(any(placeholders(brief.read_text(encoding="utf-8"))))
        act = brief.with_name("acceptance.md")
        self.assertFalse(any(placeholders(act.read_text(encoding="utf-8"))))
        self.assertIn("Готовності для людей акт не доводить", act.read_text(encoding="utf-8"))
        self.assertEqual(state_new(self.root)["code"], 0)
        state = self.root / "records/state/session.md"
        self.assertNotIn("<тека теми>", state.read_text(encoding="utf-8"))

    def test_accept_preserves_repeated_criteria_and_delivery_bytes(self):
        task_id = self.create_ready_task()
        write_delivery(self.root, task_id)
        before = task_check(self.root, task_id, delivery=True, run=True)
        self.assertEqual(before["code"], 0, before)
        self.assertTrue(all(item["status"] == "verified" for item in before["checks"]))
        artifact = self.root / "work" / task_id / "result.txt"
        delivery = self.root / "records" / task_id / "delivery.md"
        original_artifact, original_delivery = artifact.read_bytes(), delivery.read_bytes()
        self.assertEqual(task_transition(self.root, task_id, "submit")["code"], 0)
        shutil.copyfile(REPO / "examples/small-task/subject-page.md", self.root / "current/memo.md")
        accepted = task_transition(self.root, task_id, "accept", evidence="Повторено C1 і C2",
                                   updated="current/memo.md")
        self.assertEqual(accepted["code"], 0, accepted)
        after = task_check(self.root, task_id, delivery=True, run=True)
        self.assertEqual(after["code"], 0, after)
        self.assertEqual(after["checks"], before["checks"])
        self.assertEqual(artifact.read_bytes(), original_artifact)
        self.assertEqual(delivery.read_bytes(), original_delivery)

    def test_closed_brief_additional_text_around_closure_stays_unverified(self):
        task_id = self.create_submitted_task()
        self.assertEqual(task_transition(self.root, task_id, "accept", evidence="Повторено C1 і C2")["code"], 0)
        path = self.root / "records" / task_id / "brief.md"
        original = path.read_text(encoding="utf-8")
        closing = "Закриття: [акт приймання](acceptance.md)."
        manual = "Покажи результат колезі."
        for replacement in (manual + "\n\n" + closing, closing + "\n\n" + manual,
                            closing + " " + manual, closing.replace("acceptance.md", "other-acceptance.md")):
            with self.subTest(replacement=replacement):
                path.write_text(original.replace(closing, replacement), encoding="utf-8")
                checked = task_check(self.root, task_id, delivery=True, run=True)
                self.assertEqual(checked["code"], 2, checked)
                self.assertEqual(checked["checks"][-1]["status"], "unverified")

    def test_open_brief_closure_text_stays_part_of_the_last_criterion(self):
        task_id = self.create_ready_task()
        write_delivery(self.root, task_id)
        path = self.root / "records" / task_id / "brief.md"
        text = path.read_text(encoding="utf-8").rstrip() + "\n\nЗакриття: [акт приймання](acceptance.md).\n"
        for status in ("ready", "running", "submitted"):
            with self.subTest(status=status):
                path.write_text(replace_fields(text, status=status), encoding="utf-8")
                checked = task_check(self.root, task_id, delivery=True, run=True)
                self.assertEqual(checked["code"], 2, checked)
                self.assertEqual(checked["checks"][-1]["status"], "unverified")

    def test_init_never_overwrites_an_existing_topic(self):
        before = self.snapshot()
        self.assertEqual(topic_init(self.root, "Інша тема", "other-role")["code"], 1)
        self.assertEqual(self.snapshot(), before)
        self.assertTrue(all((self.root / directory).is_dir() for directory in ("records", "work", "current", "input")))

    def test_ids_and_prefix_survive_moving_a_topic(self):
        root = Path(self.temporary.name) / "prefixed"
        created = topic_init(root, "Тема звітів", "topic-manager", prefix="report", op_id="init")
        first = task_new(root, "Перший звіт", op_id="first")
        state = state_new(root, "notes", op_id="state")
        moved = Path(self.temporary.name) / "moved"
        root.rename(moved)
        self.assertEqual(topic_init(moved, "Тема звітів", "topic-manager", prefix="report", op_id="init"), created)
        self.assertEqual(task_new(moved, "Перший звіт", op_id="first"), first)
        self.assertEqual(state_new(moved, "notes", op_id="state"), state)
        self.assertEqual(task_new(moved, "Другий звіт")["task_id"], "report-2")
        self.assertEqual(topic_status(moved)["topic_id"], created["topic_id"])
        self.assertEqual(state_path(moved, "notes")["id"], state["id"])

    def test_new_task_has_valid_header_and_rejects_template_body(self):
        created = task_new(self.root, "Доручення з шаблону", owner="brief-owner")
        path = self.root / "records" / created["task_id"] / "brief.md"
        checked = doc_check([path])
        self.assertEqual(checked["code"], 0)
        self.assertEqual(checked["documents"][0]["id"], created["task_id"] + "-brief")
        self.assertIn("\nformat: 1\n", path.read_text(encoding="utf-8"))
        self.assertEqual(task_check(self.root, created["task_id"])["code"], 1)
        self.assertTrue((self.root / "work" / created["task_id"]).is_dir())

    def test_op_id_replays_exact_result_and_rejects_other_arguments(self):
        first = task_new(self.root, "Одне доручення", op_id="request-1")
        before = self.snapshot()
        self.assertEqual(task_new(self.root, "Одне доручення", op_id="request-1"), first)
        self.assertEqual(task_new(self.root, "Інше доручення", op_id="request-1")["code"], 1)
        self.assertEqual(state_new(self.root, "notes", op_id="request-1")["code"], 1)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(len(topic_status(self.root)["tasks"]), 1)

    def test_revision_conflict_writes_nothing(self):
        task_id = self.create_ready_task()
        path = self.root / "records" / task_id / "brief.md"
        old = revision(path.read_bytes())
        path.write_bytes(path.read_bytes() + b"\nChanged by another writer.\n")
        before = self.snapshot()
        checked = task_transition(self.root, task_id, "start", expect_rev=old)
        self.assertEqual(checked["code"], 1, checked)
        self.assertEqual(self.snapshot(), before)
        current = revision(path.read_bytes())
        started = task_transition(self.root, task_id, "start", expect_rev=current)
        self.assertEqual(started["code"], 0, started)

    def test_topic_revision_pins_task_creation(self):
        old = revision((self.root / "topic.md").read_bytes())
        self.assertEqual(task_new(self.root, "Перше", expect_rev=old)["code"], 0)
        before = self.snapshot()
        self.assertEqual(task_new(self.root, "Друге", expect_rev=old)["code"], 1)
        self.assertEqual(self.snapshot(), before)

    def test_removed_task_ids_are_not_reused(self):
        created = task_new(self.root, "Перше доручення")
        self.assertEqual(created["task_id"], "task-1")
        shutil.rmtree(self.root / "records/task-1")
        shutil.rmtree(self.root / "work/task-1")
        self.assertEqual(task_new(self.root, "Наступне доручення")["task_id"], "task-2")

    def test_unknown_counter_format_is_not_overwritten(self):
        created = task_new(self.root, "Перше доручення")
        self.assertEqual(created["code"], 0)
        path = self.root / "records/.operations/counters.json"
        path.write_text('{"format": 4, "tasks": {"task": 99}}', encoding="utf-8")
        before = self.snapshot()
        self.assertEqual(task_new(self.root, "Наступне доручення")["code"], 2)
        self.assertEqual(self.snapshot(), before)

    def test_unknown_format_is_not_overwritten(self):
        task_id = self.create_ready_task()
        path = self.root / "records" / task_id / "brief.md"
        path.write_text(path.read_text(encoding="utf-8").replace('format: 1', 'format: 999'), encoding="utf-8")
        before = self.snapshot()
        self.assertEqual(task_transition(self.root, task_id, "cancel", reason="Змінено потребу", authority="local decision")["code"], 2)
        self.assertEqual(doc_check([path])["code"], 2)
        self.assertEqual(self.snapshot(), before)

    def test_unknown_topic_format_is_rejected_before_creating_metadata(self):
        root = Path(self.temporary.name) / "handwritten"
        root.mkdir()
        topic = root / "topic.md"
        topic.write_text('---\nformat: 9\n---\n', encoding="utf-8")
        before = topic.read_bytes()
        self.assertEqual(topic_init(root, "Назва", "topic-manager")["code"], 2)
        self.assertEqual(topic.read_bytes(), before)
        self.assertEqual(sorted(p.name for p in root.iterdir()), ["topic.md"])

    def test_unknown_manual_brief_is_rejected_before_any_write(self):
        root = Path(self.temporary.name) / "handwritten"
        (root / "records/report-1").mkdir(parents=True)
        shutil.copyfile(REPO / "examples/small-task/topic.md", root / "topic.md")
        text = (REPO / "examples/small-task/brief.md").read_text(encoding="utf-8").replace("format: 1", "format: 9")
        path = root / "records/report-1/brief.md"
        path.write_text(text, encoding="utf-8")
        self.assertEqual(task_transition(root, "report-1", "cancel", reason="Потребу знято", authority="local decision")["code"], 2)
        self.assertFalse((root / "records/.operations").exists())
        self.assertEqual(path.read_text(encoding="utf-8"), text)

    def test_invalid_init_arguments_do_not_create_a_topic(self):
        root = Path(self.temporary.name) / "invalid"
        self.assertEqual(topic_init(root, "", "topic-manager")["code"], 2)
        self.assertFalse(root.exists())

    def test_all_writable_document_kinds_reject_unknown_formats(self):
        task_id = self.create_submitted_task()
        delivery = self.root / "records" / task_id / "delivery.md"
        original = delivery.read_text(encoding="utf-8")
        delivery.write_text(original.replace('format: 1', 'format: 8'), encoding="utf-8")
        before = self.snapshot()
        self.assertEqual(task_transition(self.root, task_id, "accept", evidence="Локальна звірка")["code"], 2)
        self.assertEqual(self.snapshot(), before)
        delivery.write_text(original, encoding="utf-8")
        state = state_new(self.root, "notes")
        path = self.root / state["path"]
        path.write_text(path.read_text(encoding="utf-8").replace('format: 1', 'format: 8'), encoding="utf-8")
        before = self.snapshot()
        self.assertEqual(state_new(self.root, "notes")["code"], 2)
        self.assertEqual(self.snapshot(), before)

    def test_accept_requires_submitted_valid_delivery(self):
        task_id = self.create_ready_task()
        before = self.snapshot()
        self.assertEqual(task_transition(self.root, task_id, "accept", evidence="Перевірено")["code"], 1)
        self.assertEqual(task_transition(self.root, task_id, "submit")["code"], 1)
        self.assertEqual(self.snapshot(), before)
        write_delivery(self.root, task_id)
        path = self.root / "records" / task_id / "delivery.md"
        path.write_text(path.read_text(encoding="utf-8").replace("C2:", "Не критерій:"), encoding="utf-8")
        self.assertEqual(task_transition(self.root, task_id, "submit")["code"], 1)

    def test_return_resubmit_accept_preserves_every_decision(self):
        task_id = self.create_ready_task()
        self.assertEqual(task_transition(self.root, task_id, "start")["code"], 0)
        self.assertEqual(topic_status(self.root)["without_delivery"], [task_id])
        write_delivery(self.root, task_id)
        self.assertEqual(task_check(self.root, task_id, delivery=True, run=True)["code"], 0)
        self.assertEqual(task_transition(self.root, task_id, "submit", op_id="submit-1")["code"], 0)
        self.assertEqual(task_transition(self.root, task_id, "return", reason="Назвати межу доказу")["code"], 0)
        self.assertEqual(topic_status(self.root)["returned"], [task_id])
        first_delivery = (self.root / "records" / task_id / "delivery.md").read_bytes()
        self.assertEqual(task_transition(self.root, task_id, "submit", op_id="submit-2")["code"], 0)
        accepted = task_transition(self.root, task_id, "accept", evidence="Прочитано C1 і C2; повторено безпечні перевірки", op_id="accept")
        self.assertEqual(accepted["code"], 0, accepted)
        before = self.snapshot()
        self.assertEqual(task_transition(self.root, task_id, "accept", evidence="Прочитано C1 і C2; повторено безпечні перевірки", op_id="accept"), accepted)
        self.assertEqual(self.snapshot(), before)
        history = self.root / "records" / task_id / "history"
        events = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(history.glob("*.json"))]
        self.assertEqual([e["action"] for e in events], ["start", "submit", "return", "submit", "accept"])
        self.assertTrue(any(p.read_bytes() == first_delivery for p in history.glob("*-delivery.md")))
        self.assertTrue(any('status: "returned"' in p.read_text(encoding="utf-8") for p in history.glob("*-acceptance.md")))
        self.assertEqual(topic_status(self.root)["by_status"]["closed"], [task_id])
        self.assertEqual(doc_check([self.root / "records" / task_id / "brief.md", self.root / "records" / task_id / "acceptance.md"])["code"], 0)
        # Every template placeholder of the act must have its fill in operations, or it would stay in the record.
        for act in [self.root / "records" / task_id / "acceptance.md", *history.glob("*-acceptance.md")]:
            self.assertFalse(any(placeholders(act.read_text(encoding="utf-8"))), act.name)

    def test_accept_rejects_changes_after_submission(self):
        for name in ("brief", "delivery"):
            task_id = self.create_submitted_task()
            path = self.root / "records" / task_id / (name + ".md")
            path.write_bytes(path.read_bytes() + b"\nA later revision.\n")
            before = self.snapshot()
            rejected = task_transition(self.root, task_id, "accept", evidence="Перевірено")
            self.assertEqual(rejected["code"], 1, rejected)
            self.assertEqual(self.snapshot(), before)

    def test_accept_records_existing_subject_revision_without_rewriting_it(self):
        task_id = self.create_submitted_task()
        page = self.root / "current/checklist.md"
        shutil.copyfile(REPO / "examples/small-task/subject-page.md", page)
        original = page.read_bytes()
        accepted = task_transition(self.root, task_id, "accept", evidence="Звірено всі докази", updated="current/checklist.md")
        self.assertEqual(accepted["code"], 0, accepted)
        self.assertEqual(page.read_bytes(), original)
        self.assertIn(revision(original), (self.root / "records" / task_id / "acceptance.md").read_text(encoding="utf-8"))

    def test_cancellation_requires_authority_and_preserves_workspace(self):
        task_id = self.create_ready_task()
        workspace = self.root / "work" / task_id / "draft.txt"
        workspace.write_text("draft", encoding="utf-8")
        self.assertEqual(task_transition(self.root, task_id, "cancel", reason="Потребу знято")["code"], 2)
        cancelled = task_transition(self.root, task_id, "cancel", reason="Потребу знято", authority="topic.md: local decision")
        self.assertEqual(cancelled["code"], 0, cancelled)
        self.assertEqual(workspace.read_text(encoding="utf-8"), "draft")
        self.assertEqual(doc_check([self.root / "records" / task_id / "brief.md"])["code"], 0)
        self.assertEqual(task_transition(self.root, task_id, "accept", evidence="Перевірено")["code"], 1)
        self.assertFalse((self.root / "records" / task_id / "acceptance.md").exists())

    def test_unknown_journal_format_is_not_overwritten(self):
        path = self.root / "records/.operations/journal.json"
        path.write_text('{"format": 9}', encoding="utf-8")
        before = self.snapshot()
        self.assertEqual(task_new(self.root, "Доручення")["code"], 2)
        self.assertEqual(self.snapshot(), before)

    def test_state_path_and_new_preserve_existing_state(self):
        self.assertEqual(state_path(self.root, "notes")["code"], 2)
        created = state_new(self.root, "notes", op_id="state")
        self.assertEqual(created["code"], 0)
        self.assertEqual(state_path(self.root, "notes")["id"], created["id"])
        before = self.snapshot()
        self.assertEqual(state_new(self.root, "notes")["code"], 1)
        self.assertEqual(self.snapshot(), before)

    def test_nearest_topic_and_explicit_topic(self):
        nested = self.root / "work/nested"
        nested.mkdir()
        self.assertEqual(discover_topic(nested)["root"], str(self.root))
        self.assertEqual(discover_topic(Path(self.temporary.name), self.root)["root"], str(self.root))
        self.assertEqual(discover_topic(Path(self.temporary.name))["code"], 3)

    def test_handwritten_topic_defaults_to_task_prefix(self):
        root = Path(self.temporary.name) / "manual"
        root.mkdir()
        shutil.copyfile(REPO / "examples/small-task/topic.md", root / "topic.md")
        created = task_new(root, "Доручення без налаштування префікса")
        self.assertEqual(created["task_id"], "task-1", created)

    def test_parallel_processes_allocate_different_ids(self):
        processes = [subprocess.Popen([sys.executable, "-I", str(RUNNER), "task", "new", "Паралельне доручення", "--topic", str(self.root),
                                       "--op-id", "parallel-" + str(i), "--json"], stdout=subprocess.PIPE, stderr=subprocess.PIPE) for i in range(8)]
        identifiers = []
        for process in processes:
            out, err = process.communicate(timeout=30)
            self.assertEqual(process.returncode, 0, err)
            identifiers.append(json.loads(out)["task_id"])
        self.assertEqual(len(set(identifiers)), 8)
        self.assertEqual(len(list((self.root / "records").glob("task-*/brief.md"))), 8)
        self.assertEqual(len(list((self.root / "work").glob("task-*"))), 8)

    def test_symlink_and_traversal_cannot_redirect_writes(self):
        outside = Path(self.temporary.name) / "outside"
        outside.mkdir()
        (self.root / "work").rmdir()
        (self.root / "work").symlink_to(outside, target_is_directory=True)
        self.assertEqual(task_new(self.root, "Доручення")["code"], 1)
        self.assertEqual(list(outside.iterdir()), [])
        self.assertEqual(task_check(self.root, "../outside")["code"], 2)
        self.assertEqual(state_new(self.root, "../outside")["code"], 2)


class AtomicityTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix=".atomic-", dir=str(Path(__file__).parent))
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def test_interrupted_single_file_is_old_or_new(self):
        target = self.root / "record.txt"
        for after_replace in (False, True):
            target.write_text("old", encoding="utf-8")
            original_replace = os.replace
            def interrupt(source, destination, **kwargs):
                if after_replace:
                    original_replace(source, destination, **kwargs)
                raise InterruptedError("interrupted write")
            with mock.patch.object(storage.os, "replace", side_effect=interrupt):
                with self.assertRaises(InterruptedError):
                    storage.atomic_write(target, "new", revision(b"old"))
            self.assertEqual(target.read_text(encoding="utf-8"), "new" if after_replace else "old")
            self.assertEqual(list(self.root.glob("*.tmp")), [])

    def test_new_file_follows_umask_and_existing_keeps_its_mode(self):
        previous = os.umask(0o022)
        self.addCleanup(os.umask, previous)
        fresh = self.root / "fresh.md"
        storage.atomic_write(fresh, "new", None)
        self.assertEqual(fresh.stat().st_mode & 0o777, 0o644)
        private = self.root / "private.md"
        private.write_text("old", encoding="utf-8")
        os.chmod(private, 0o600)
        storage.atomic_write(private, "new", revision(b"old"))
        self.assertEqual(private.stat().st_mode & 0o777, 0o600)

    def test_atomic_writer_rechecks_revision_after_flushing(self):
        target = self.root / "record.txt"
        target.write_text("old", encoding="utf-8")
        original_fsync = os.fsync
        def concurrent_write(descriptor):
            target.write_text("someone else's revision", encoding="utf-8")
            return original_fsync(descriptor)
        with mock.patch.object(storage.os, "fsync", side_effect=concurrent_write):
            with self.assertRaises(storage.RecordError):
                storage.atomic_write(target, "new", revision(b"old"))
        self.assertEqual(target.read_text(encoding="utf-8"), "someone else's revision")

    def test_journal_update_uses_the_revision_it_read(self):
        self.assertEqual(topic_init(self.root, "Тема", "topic-manager")["code"], 0)
        path = self.root / "records/.operations/journal.json"
        journal = storage._journal(path)
        path.write_bytes(path.read_bytes() + b"\n")
        changed = path.read_bytes()
        with self.assertRaises(storage.RecordError):
            storage._save_journal(path, journal)
        self.assertEqual(path.read_bytes(), changed)

    def test_process_death_recovers_multi_file_operation_without_duplicate(self):
        self.assertEqual(topic_init(self.root, "Тема", "topic-manager")["code"], 0)
        code = """
import os, sys
from pathlib import Path
sys.dont_write_bytecode = True
sys.path.insert(0, sys.argv[1])
from agent_workflow.records import storage, task_new
original = storage.atomic_write
def interrupted(path, content, expected):
    original(path, content, expected)
    if Path(path).name == 'brief.md':
        os._exit(19)
storage.atomic_write = interrupted
task_new(Path(sys.argv[2]), 'Interrupted task', op_id='interrupted')
"""
        completed = subprocess.run([sys.executable, "-I", "-c", code, str(REPO / "lib"), str(self.root)], capture_output=True)
        self.assertEqual(completed.returncode, 19, completed.stderr)
        journal = json.loads((self.root / "records/.operations/journal.json").read_text(encoding="utf-8"))
        self.assertIsNotNone(journal["pending"])
        self.assertEqual(topic_status(self.root)["code"], 2)
        recovered = task_new(self.root, "Interrupted task", op_id="interrupted")
        self.assertEqual(recovered["code"], 0, recovered)
        self.assertEqual(recovered["task_id"], "task-1")
        self.assertEqual(len(topic_status(self.root)["tasks"]), 1)
        self.assertEqual(task_new(self.root, "Interrupted task", op_id="interrupted"), recovered)
        self.assertIsNone(json.loads((self.root / "records/.operations/journal.json").read_text(encoding="utf-8"))["pending"])
