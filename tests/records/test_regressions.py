from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "lib"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from agent_workflow.records import doc_check, task_check, task_new, task_transition, topic_init
from agent_workflow.records import criteria, storage
from agent_workflow.records.documents import replace_fields, revision
from support import RUNNER, fill_brief, write_delivery


class AuditRegressionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(dir=str(Path(__file__).parent))
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "topic"
        self.assertEqual(topic_init(self.root, "Навчальна тема", "topic-manager")["code"], 0)
        self.assertEqual(task_new(self.root, "Навчальна робота")["code"], 0)
        fill_brief(self.root, "task-1")
        write_delivery(self.root, "task-1")
        self.brief = self.root / "records/task-1/brief.md"
        self.delivery = self.root / "records/task-1/delivery.md"

    def criterion(self, text):
        original = self.brief.read_text(encoding="utf-8")
        self.brief.write_text(original[:original.index("## Критерій приймання")] +
                              "## Критерій приймання\n\nC1. " + text + "\n", encoding="utf-8")
        return task_check(self.root, "task-1", run=True)

    def test_f1_read_swap_cannot_measure_outside_file(self):
        target = self.root / "count.txt"
        target.write_text("inside\n", encoding="utf-8")
        outside = Path(self.temporary.name) / "outside.txt"
        outside.write_text("outside\noutside\n", encoding="utf-8")
        original = Path.open
        def swap(path, *args, **kwargs):
            if path == target:
                target.unlink()
                target.symlink_to(outside)
            return original(path, *args, **kwargs)
        with mock.patch.object(Path, "open", swap):
            measured = criteria.safe_measure("wc -l count.txt", self.root)
        self.assertTrue(measured["code"] == 2 or measured.get("actual") == 1, measured)

    def test_f1_write_swap_cannot_create_outside_record(self):
        outside = Path(self.temporary.name) / "outside"
        outside.mkdir()
        original = storage.atomic_write
        def swap(path, text, expected):
            path = Path(path)
            if path == self.root / "records/task-2/brief.md":
                path.parent.rmdir()
                path.parent.symlink_to(outside, target_is_directory=True)
            return original(path, text, expected)
        with mock.patch.object(storage, "atomic_write", swap):
            outcome = task_new(self.root, "Друга робота")
        self.assertNotEqual(outcome["code"], 0, outcome)
        self.assertEqual(list(outside.iterdir()), [])

    def test_f1_descriptor_open_rejects_file_and_parent_symlinks(self):
        outside = Path(self.temporary.name) / "outside"
        outside.mkdir()
        (outside / "count.txt").write_text("outside\noutside\n", encoding="utf-8")
        for command in ("wc -l files/count.txt", "grep -c outside files/count.txt", "ls files | wc -l"):
            for swap_parent in (False, True):
                if command.startswith("ls") and not swap_parent:
                    continue
                with self.subTest(command=command, parent=swap_parent):
                    directory = self.root / "files"
                    directory.mkdir()
                    (directory / "count.txt").write_text("inside\n", encoding="utf-8")
                    original = os.open
                    swapped = []
                    def swap(name, flags, *args, **kwargs):
                        if not swapped and str(name) == ("files" if swap_parent else "count.txt"):
                            if swap_parent:
                                directory.rename(self.root / "saved")
                                directory.symlink_to(outside, target_is_directory=True)
                            else:
                                (directory / "count.txt").unlink()
                                (directory / "count.txt").symlink_to(outside / "count.txt")
                            swapped.append(True)
                        return original(name, flags, *args, **kwargs)
                    with mock.patch.object(os, "open", swap):
                        measured = criteria.safe_measure(command, self.root)
                    self.assertEqual(swapped, [True])
                    self.assertEqual(measured["code"], 2, measured)
                    if swap_parent:
                        directory.unlink()
                        (self.root / "saved").rename(directory)
                    else:
                        (directory / "count.txt").unlink()
                    if (directory / "count.txt").exists():
                        (directory / "count.txt").unlink()
                    directory.rmdir()

    def test_f1_atomic_replace_uses_held_parent_after_directory_swap(self):
        directory = self.root / "files"
        directory.mkdir()
        target = directory / "record.txt"
        target.write_text("old", encoding="utf-8")
        outside = Path(self.temporary.name) / "outside"
        outside.mkdir()
        (outside / "record.txt").write_text("outside", encoding="utf-8")
        original = os.fsync
        swapped = []
        def swap(descriptor):
            if not swapped:
                directory.rename(self.root / "saved")
                directory.symlink_to(outside, target_is_directory=True)
                swapped.append(True)
            return original(descriptor)
        with mock.patch.object(os, "fsync", swap):
            storage.atomic_write(target, "new", revision(b"old"))
        self.assertEqual((outside / "record.txt").read_text(), "outside")
        self.assertEqual((self.root / "saved/record.txt").read_text(), "new")
        self.assertEqual(len(list(outside.iterdir())), 1)

    def test_f1_missing_platform_support_refuses_the_operation(self):
        with mock.patch.object(os, "supports_dir_fd", set()):
            checked = criteria.safe_measure("wc -l topic.md", self.root)
            self.assertEqual(checked["code"], 2)
            self.assertIn("Платформа", checked["message"])
            self.assertEqual(task_new(self.root, "Непідтримана дія")["code"], 2)

    def test_f2_all_zero_admitting_bounds_require_control(self):
        for expected in ("0", "< 1", "≤ 0", "<= 0", "≥ 0", ">= 0", "< 2", "порожньо"):
            with self.subTest(expected=expected):
                checked = self.criterion("`grep -c absent work/task-1/result.txt` → " + expected + ".")
                self.assertEqual(checked["code"], 1, checked)
                self.assertIn("позитивний контроль", " ".join(checked["errors"]))

    def test_f2_control_must_actually_find_a_match(self):
        checked = self.criterion("`grep -c absent work/task-1/result.txt` → 0.\n"
                                 "Позитивний контроль: `grep -c absent work/task-1/result.txt` → < 1.")
        self.assertNotEqual(checked["code"], 0, checked)

    def test_f2_existing_file_is_a_positive_control(self):
        checked = self.criterion("`test -f work/task-1/result.txt` → 0.\n"
                                 "Позитивний контроль: `test -e topic.md` → 0.")
        self.assertEqual(checked["code"], 0, checked)
        self.assertEqual(checked["checks"][0]["control"]["exit_code"], 0)

    def test_f3_every_additional_action_stays_unverified(self):
        for suffix in ("; потім відкрий результат у браузері й перевір читабельність.",
                       ".\nПокажи результат колезі.", " — перевір підписи.",
                       ".\n`test -f topic.md` → 0."):
            with self.subTest(suffix=suffix):
                checked = self.criterion("`wc -l work/task-1/result.txt` → 1" + suffix)
                self.assertEqual(checked["code"], 2, checked)
                self.assertEqual(checked["checks"][0]["status"], "unverified")

    def test_f3_control_label_cannot_hide_an_additional_action(self):
        checked = self.criterion("`wc -l work/task-1/result.txt` → 1.\n"
                                 "Позитивний контроль: відкрий результат і перевір підписи.")
        self.assertEqual(checked["code"], 2, checked)

    def test_n1_actions_inside_control_labels_stay_unverified(self):
        for label in ("Позитивний контроль (потім покажи результат колезі):",
                      "Позитивний контроль, відкрий браузер і звір читабельність:"):
            for command, expected in (("wc -l", "1"), ("grep -c absent", "0")):
                with self.subTest(label=label, expected=expected):
                    checked = self.criterion("`" + command + " work/task-1/result.txt` → " + expected + ".\n" +
                                             label + " `wc -l work/task-1/result.txt` → 1.")
                    self.assertEqual(checked["code"], 2, checked)
                    self.assertEqual(checked["checks"][0]["status"], "unverified")

    def test_n1_plain_control_label_verifies_the_criterion(self):
        for command, expected in (("wc -l", "1"), ("grep -c absent", "0")):
            with self.subTest(expected=expected):
                checked = self.criterion("`" + command + " work/task-1/result.txt` → " + expected + ".\n"
                                         "Позитивний контроль: `wc -l work/task-1/result.txt` → 1.")
                self.assertEqual(checked["code"], 0, checked)
                self.assertEqual(checked["checks"][0]["status"], "verified")
                self.assertEqual(checked["checks"][0]["control"]["actual"], 1)

    def test_f4_history_never_widens_source_permissions(self):
        for mask in (0o022, 0o077):
            for mode in (0o600, 0o640, 0o644):
                with self.subTest(mask=mask, mode=mode):
                    self.delivery.chmod(mode)
                    previous = os.umask(mask)
                    try:
                        outcome = task_transition(self.root, "task-1", "submit")
                    finally:
                        os.umask(previous)
                    self.assertEqual(outcome["code"], 0, outcome)
                    copies = sorted((self.root / "records/task-1/history").glob("*-delivery.md"))
                    self.assertEqual(copies[-1].stat().st_mode & 0o777, mode)
                    self.assertEqual(copies[-1].read_bytes(), self.delivery.read_bytes())
                    self.assertEqual((self.root / "records/.operations/journal.json").stat().st_mode & 0o777, 0o600)
                    self.assertEqual(task_transition(self.root, "task-1", "return", reason="Повторна перевірка")["code"], 0)

    def test_f5_return_and_cancel_preserve_invalid_delivery_bytes(self):
        self.assertEqual(task_transition(self.root, "task-1", "submit")["code"], 0)
        damaged = b"broken header\r\n\xff\x00\n"
        self.delivery.write_bytes(damaged)
        returned = task_transition(self.root, "task-1", "return", reason="Пошкоджено шапку")
        self.assertEqual(returned["code"], 0, returned)
        cancelled = task_transition(self.root, "task-1", "cancel", reason="Потребу скасовано", authority="Навчальний дозвіл")
        self.assertEqual(cancelled["code"], 0, cancelled)
        for action in ("return", "cancel"):
            copies = list((self.root / "records/task-1/history").glob("*-" + action + "-delivery.md"))
            self.assertEqual(len(copies), 1)
            self.assertEqual(copies[0].read_bytes(), damaged)
            event = json.loads(copies[0].with_name(copies[0].name.replace("-delivery.md", ".json")).read_text())
            self.assertIn("delivery_defect", event)
        self.assertEqual(self.delivery.read_bytes(), damaged)

    def test_f5_unknown_delivery_format_is_archived_without_rewriting(self):
        self.assertEqual(task_transition(self.root, "task-1", "submit")["code"], 0)
        damaged = self.delivery.read_bytes().replace(b"format: 1", b"format: 99")
        self.delivery.write_bytes(damaged)
        self.assertEqual(task_transition(self.root, "task-1", "accept", evidence="Перевірено")["code"], 2)
        returned = task_transition(self.root, "task-1", "return", reason="Невідомий формат")
        self.assertEqual(returned["code"], 0, returned)
        self.assertEqual(self.delivery.read_bytes(), damaged)
        copy = next((self.root / "records/task-1/history").glob("*-return-delivery.md"))
        self.assertEqual(copy.read_bytes(), damaged)

    def test_f6_unfinished_markers_block_check_submit_and_accept(self):
        original = self.delivery.read_text(encoding="utf-8")
        for marker in ("⏳", "ЩЕ ЙДЕ", "PLACEHOLDER"):
            with self.subTest(marker=marker):
                self.delivery.write_text(original + "\n" + marker + "\n", encoding="utf-8")
                self.assertEqual(task_check(self.root, "task-1", delivery=True)["code"], 1)
                self.assertEqual(task_transition(self.root, "task-1", "submit")["code"], 1)
        self.delivery.write_text(original, encoding="utf-8")
        self.assertEqual(task_transition(self.root, "task-1", "submit")["code"], 0)
        self.delivery.write_text(original + "\nЩЕ ЙДЕ\n", encoding="utf-8")
        self.assertEqual(task_transition(self.root, "task-1", "accept", evidence="Перевірено")["code"], 1)

    def test_f6_control_needs_matching_command_and_closed_output(self):
        original = self.delivery.read_text(encoding="utf-8")
        start = original.index("C2:")
        end = original.index("## Чого не перевірено", start)
        for evidence in ("C2: пошук → 0.\n\n", "C2: пошук → 0. Позитивний контроль → 1.\n\n",
                         "C2: пошук → 0.\nПозитивний контроль: `wc -l topic.md`\n```text\n1\n```\n\n",
                         "C2: пошук → 0.\nПозитивний контроль: `grep -c '^рядок$' 'work/task-1/result.txt'`\n```text\n1\n"):
            with self.subTest(evidence=evidence):
                self.delivery.write_text(original[:start] + evidence + original[end:], encoding="utf-8")
                self.assertEqual(task_check(self.root, "task-1", delivery=True)["code"], 1)

    def test_f6_code_and_quoted_markers_are_examples(self):
        original = self.delivery.read_text(encoding="utf-8")
        self.delivery.write_text(original + '\n```html\n<div>Готово</div>\n```\n'
                                 '```sh\ncat <input.txt >output.txt\n```\n'
                                 'Назви позначок: `PLACEHOLDER`, «ЩЕ ЙДЕ», "⏳".\n', encoding="utf-8")
        self.assertEqual(task_check(self.root, "task-1", delivery=True)["code"], 0)

    def test_f7_partial_write_reports_files_and_can_be_abandoned(self):
        topic = self.root / "topic.md"
        original = storage.atomic_write
        def conflict(path, text, expected):
            original(path, text, expected)
            if Path(path) == self.root / "records/task-2/brief.md":
                topic.write_bytes(topic.read_bytes() + b"\nHuman decision.\n")
        with mock.patch.object(storage, "atomic_write", conflict):
            first = task_new(self.root, "Перервана робота", op_id="conflicted")
        self.assertNotEqual(first["code"], 0)
        self.assertNotIn("нічого не записано", first["message"])
        self.assertIn("records/task-2/brief.md", first["written"])
        before = topic.read_bytes()
        recover = getattr(storage, "recover", None)
        self.assertIsNotNone(recover)
        resolved = recover(self.root, "Зберегти рішення людини", "conflicted", first["journal_revision"])
        self.assertEqual(resolved["code"], 0, resolved)
        self.assertEqual(topic.read_bytes(), before)
        self.assertTrue((self.root / "records/task-2/brief.md").is_file())
        replayed = task_new(self.root, "Перервана робота", op_id="conflicted")
        self.assertEqual(replayed["recovery"], "abandoned")
        self.assertEqual(task_new(self.root, "Наступна робота")["task_id"], "task-3")
        journal = json.loads((self.root / "records/.operations/journal.json").read_text())
        self.assertIsNone(journal["pending"])
        archived = list((self.root / "records/.operations").glob("recovery-*.json"))
        self.assertEqual(len(archived), 1)
        self.assertEqual(json.loads(archived[0].read_text())["pending"]["op_id"], "conflicted")

    def test_f7_recovery_cli_pins_journal_and_preserves_a_pending_submission(self):
        original = storage.atomic_write
        def conflict(path, text, expected):
            original(path, text, expected)
            if Path(path).name.endswith("-delivery.md"):
                self.brief.write_bytes(self.brief.read_bytes() + b"\nHuman decision.\n")
        with mock.patch.object(storage, "atomic_write", conflict):
            first = task_transition(self.root, "task-1", "submit", op_id="submit-conflict")
        self.assertNotEqual(first["code"], 0, first)
        next_attempt = task_new(self.root, "Наступна робота")
        self.assertIn("next_step", next_attempt)
        self.assertIn("written", next_attempt)
        before = self.brief.read_bytes()
        wrong = storage.recover(self.root, "Зберегти рішення", "other", first["journal_revision"])
        self.assertEqual(wrong["code"], 1)
        stale = storage.recover(self.root, "Зберегти рішення", "submit-conflict", "0" * 64)
        self.assertEqual(stale["code"], 1)
        completed = subprocess.run([sys.executable, "-I", str(RUNNER), "task", "recover", "--abandon", "--reason",
                                    "Зберегти рішення", "--op-id", "submit-conflict", "--expect-rev",
                                    first["journal_revision"], "--topic", str(self.root), "--json"], capture_output=True)
        self.assertEqual(completed.returncode, 0, completed.stdout)
        self.assertEqual(self.brief.read_bytes(), before)
        self.assertTrue(list((self.root / "records/task-1/history").glob("*-submit-delivery.md")))
        replayed = task_transition(self.root, "task-1", "submit", op_id="submit-conflict")
        self.assertEqual(replayed["recovery"], "abandoned")

    def test_f8_entire_expectation_must_be_an_integer(self):
        for expected in ("1.5", "1,5", "1 рядок", "1. Коментар після числа"):
            with self.subTest(expected=expected):
                checked = self.criterion("`wc -l work/task-1/result.txt` → " + expected + ".")
                self.assertEqual(checked["code"], 2, checked)
        self.assertEqual(self.criterion("`wc -l work/task-1/result.txt` → 1.")["code"], 0)

    def test_f9_large_document_returns_unknown_without_reading_it_all(self):
        large = self.root / "large.md"
        with large.open("wb") as stream:
            stream.truncate(128 * 1024 * 1024)
        checked = doc_check([large])
        self.assertEqual(checked["code"], 2, checked)
        self.assertIn("меж", checked["documents"][0]["message"])

    def test_f9_measurements_reject_oversized_files(self):
        large = self.root / "large.txt"
        with large.open("wb") as stream:
            stream.truncate(128 * 1024 * 1024)
        for command in ("wc -l large.txt", "grep -c absent large.txt"):
            with self.subTest(command=command):
                checked = criteria.safe_measure(command, self.root)
                self.assertEqual(checked["code"], 2, checked)

    def test_n2_numeric_expectation_limit_returns_cli_json(self):
        prefix = self.brief.read_text(encoding="utf-8").split("## Критерій приймання")[0]
        for digits, code, status in ((4300, 1, "failed"), (4301, 2, "unverified")):
            with self.subTest(digits=digits):
                self.brief.write_text(prefix + "## Критерій приймання\n\n"
                                      "C1. `wc -l work/task-1/result.txt` → " + "9" * digits + ".\n",
                                      encoding="utf-8")
                completed = subprocess.run([sys.executable, "-I", str(RUNNER), "task", "check", "task-1",
                                            "--run", "--topic", str(self.root), "--json"], capture_output=True)
                self.assertEqual(completed.returncode, code, completed.stderr[:200])
                self.assertEqual(completed.stderr, b"")
                checked = json.loads(completed.stdout)
                self.assertEqual(checked["code"], code)
                self.assertEqual(checked["checks"][0]["status"], status)
                if code == 2:
                    self.assertIn("4300", checked["checks"][0]["message"])

    def test_n2_control_expectation_uses_the_same_numeric_limit(self):
        for digits, code, status in ((4300, 1, "failed"), (4301, 2, "unverified")):
            with self.subTest(digits=digits):
                checked = self.criterion("`wc -l work/task-1/result.txt` → 1.\n"
                                         "Позитивний контроль: `wc -l work/task-1/result.txt` → " + "9" * digits + ".")
                self.assertEqual(checked["code"], code, checked)
                self.assertEqual(checked["checks"][0]["status"], status)
                if code == 2:
                    self.assertIn("4300", checked["checks"][0]["message"])

    def test_f9_read_and_directory_limits_have_positive_controls(self):
        target = self.root / "bounded.txt"
        target.write_bytes(b"1234")
        self.assertEqual(storage.read_bytes(target, limit=4)[0], b"1234")
        with self.assertRaises(storage.RecordError):
            storage.read_bytes(target, limit=3)
        directory = self.root / "bounded"
        directory.mkdir()
        (directory / "first").touch()
        self.assertEqual(storage.list_names(directory, limit=1), ["first"])
        (directory / "second").touch()
        with self.assertRaises(storage.RecordError):
            storage.list_names(directory, limit=1)
        with mock.patch.object(storage.time, "monotonic", side_effect=[0, 10]):
            checked = criteria.safe_measure("wc -l bounded.txt", self.root)
        self.assertEqual(checked["code"], 2)

    def test_f10_doc_topic_resolves_relative_files(self):
        completed = subprocess.run([sys.executable, "-I", str(RUNNER), "doc", "check", "topic.md",
                                    "--topic", str(self.root), "--json"], cwd=self.temporary.name, capture_output=True)
        self.assertEqual(completed.returncode, 0, completed.stdout)
        self.assertEqual(json.loads(completed.stdout)["documents"][0]["kind"], "topic")

    def test_method_f1_working_directory_cannot_measure_root_decoy(self):
        (self.root / "memo.md").write_text("decoy\n", encoding="utf-8")
        (self.root / "work/task-1/memo.md").write_text("intended\nintended\n", encoding="utf-8")
        checked = self.criterion("з `work/task-1/` виконай `wc -l memo.md` → 1.")
        self.assertEqual(checked["code"], 2, checked)
        self.assertEqual(checked["checks"][0]["status"], "unverified")

    def test_method_f4_id_error_names_the_expected_shape(self):
        self.brief.write_text(replace_fields(self.brief.read_text(encoding="utf-8"), id="independent-assignment"), encoding="utf-8")
        checked = task_check(self.root, "task-1", delivery=True)
        self.assertEqual(checked["code"], 1, checked)
        self.assertIn("<task-id>-<kind>", checked["message"])
        self.assertIn("task-1-brief", checked["message"])


if __name__ == "__main__":
    unittest.main()
