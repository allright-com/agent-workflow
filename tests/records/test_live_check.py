"""Exercise document refusals through the public CLI as well as scope matching."""
from __future__ import annotations

import json
import subprocess
import sys

from tests.live_checks import ACCEPTANCE, GOOD
from tests.plugin.helpers import IsolatedTestCase, ROOT

from agent_workflow import live_check


class LiveCheckDocumentTest(IsolatedTestCase):
    def setUp(self):
        super().setUp()
        self.path = self.tmp / "LIVE_CHECK_stand.md"
        self.path.write_text(GOOD, encoding="utf-8")

    def command(self, *args):
        return subprocess.run([sys.executable, "-I", str(ROOT / "lib/agent_workflow/cli.py"),
                               "doc", "live-check", *map(str, args)], capture_output=True, text=True)

    def test_good_document_reports_its_limit_without_modifying_the_file(self):
        before = self.path.read_bytes()
        checked = self.command(self.path)
        self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
        self.assertIn("перевірка форми, а не змісту", checked.stdout)
        self.assertIn("справжність згоди не перевірено", checked.stdout)
        self.assertEqual(self.path.read_bytes(), before)

    def test_template_requires_filling_and_its_filled_form_passes(self):
        text = (ROOT / "templates/live-check.md").read_text(encoding="utf-8")
        self.path.write_text(text, encoding="utf-8")
        self.assertEqual(self.command(self.path).returncode, 1)
        for old, new in (("<вид і назва>", "стенд atlas"), ("<dev/prod/stage/test/local>", "dev"),
                         ("<ДД.ММ ГГ:ХХ>", "30.10 10:15"), ("<так/ні>", "так")):
            text = text.replace(old, new)
        self.path.write_text(text, encoding="utf-8")
        self.assertEqual(self.command(self.path).returncode, 0)

    def test_each_format_refusal_is_reported_by_the_command(self):
        cases = {
            "no-environment": GOOD.replace("; середовище: dev", ""),
            "empty-subject": GOOD.replace("стенд atlas", ""),
            "new-kind-without-name": GOOD.replace("стенд atlas", "панель"),
            "unknown-environment": GOOD.replace("середовище: dev", "середовище: elsewhere"),
            "duplicate-field": GOOD.replace("середовище: dev", "середовище: dev; середовище: prod"),
            "duplicate-subject-line": GOOD + "Предмет: стенд atlas; середовище: dev\n",
            "unknown-field": GOOD.replace("середовище: dev", "середовище: dev; scope: all"),
            "malformed-field": GOOD.replace("середовище: dev", "середовище dev"),
            "empty-field": GOOD.replace("середовище: dev", "середовище: dev; версія:"),
            "no-heading": GOOD.replace("# Звірка з живим:", "# Звіт:"),
            "no-source": GOOD.replace("Живе джерело:", "Джерело:"),
            "empty-source": GOOD.replace("https://example.invalid/api/report, count entries", ""),
            "no-time": GOOD.replace("Знято:", "Час:"),
            "malformed-time": GOOD.replace("30.10 10:15", "yesterday"),
            "no-table": GOOD.split("| що |")[0],
            "wrong-header": GOOD.replace("| що | живе | у нас | збіг |", "| що | у нас | живе | збіг |"),
            "no-measurements": GOOD.split("| кількість")[0],
            "unknown-verdict": GOOD.replace("| так |", "| можливо |"),
            "wrong-cell-count": GOOD.replace("| 12 | 12 |", "| 12 |"),
            "mismatch-without-acceptance": GOOD.replace("| так |", "| ні |"),
            "acceptance-without-time": GOOD.replace("| так |", "| ні |") + ACCEPTANCE.split(" (")[0],
            "acceptance-without-words": GOOD.replace("| так |", "| ні |")
            + ACCEPTANCE.replace("«Цю розбіжність приймаю»", "«»"),
            "acceptance-without-quotes": GOOD.replace("| так |", "| ні |")
            + ACCEPTANCE.replace("«", "").replace("»", ""),
        }
        for name, text in cases.items():
            with self.subTest(case=name):
                self.path.write_text(text, encoding="utf-8")
                checked = self.command(self.path, "--json")
                self.assertEqual(checked.returncode, 1, checked.stdout + checked.stderr)
                outcome = json.loads(checked.stdout)
                self.assertEqual(outcome["code"], 1)
                self.assertTrue(outcome["errors"])

    def test_mismatch_with_human_words_and_time_is_accepted(self):
        for words in (ACCEPTANCE, ACCEPTANCE.replace("прийняла людина", "прийняв власник")):
            with self.subTest(words=words):
                self.path.write_text(GOOD.replace("| так |", "| ні |") + words, encoding="utf-8")
                self.assertEqual(self.command(self.path).returncode, 0)

    def test_each_mismatch_needs_its_own_decision(self):
        text = GOOD.replace("| так |", "| ні |") + "| другий вимір | 8 | 9 | ні |\n\n"
        other = ACCEPTANCE.replace("Цю розбіжність приймаю", "Другий вимір приймаю")
        for scenario, decisions, code in (("one", ACCEPTANCE, 1), ("both", ACCEPTANCE + other, 0),
                                          ("extra", ACCEPTANCE + other * 2, 1),
                                          ("example", ACCEPTANCE + f"```text\n{other}```\n", 1)):
            with self.subTest(scenario=scenario):
                self.path.write_text(text + decisions, encoding="utf-8")
                checked = self.command(self.path)
                self.assertEqual(checked.returncode, code, checked.stdout + checked.stderr)

    def test_researcher_form_reports_pending_mismatches_and_checks_document_shape(self):
        text = GOOD.replace("| так |", "| ні |") + "| другий вимір | 8 | 9 | ні |\n\n" + ACCEPTANCE
        self.path.write_text(text, encoding="utf-8")
        reported = self.command("--form", self.path)
        self.assertEqual(reported.returncode, 0, reported.stdout + reported.stderr)
        self.assertIn("Форма прийнятна для здачі вимірів", reported.stdout)
        self.assertIn("Знахідка", reported.stdout)
        self.assertIn("другий вимір", reported.stdout)
        outcome = json.loads(self.command("--form", self.path, "--json").stdout)
        self.assertEqual(outcome["code"], 0)
        self.assertIn("Рядків рішення — 1, розбіжностей — 2", outcome["findings"][0])
        self.path.write_text(text.replace("Живе джерело:", "Джерело:"), encoding="utf-8")
        self.assertEqual(self.command("--form", self.path).returncode, 1)

    def test_following_measurement_tables_count_and_other_tables_do_not(self):
        text = GOOD + "\n| джерело | час | версія | статус |\n|---|---|---|---|\n| API | 8 | 9 | ні |\n"
        self.path.write_text(text, encoding="utf-8")
        self.assertEqual(self.command(self.path).returncode, 0)
        table = "\n| що | живе | у нас | збіг |\n|---|---|---|---|\n| другий вимір | 8 | 9 | ні |\n"
        self.path.write_text(text + table, encoding="utf-8")
        self.assertEqual(self.command(self.path).returncode, 1)
        self.path.write_text(text + table + "\n" + ACCEPTANCE, encoding="utf-8")
        self.assertEqual(self.command(self.path).returncode, 0)

    def test_legacy_document_without_scope_still_passes_form(self):
        self.path.write_text(GOOD.replace("Предмет: стенд atlas; середовище: dev\n", ""), encoding="utf-8")
        self.assertEqual(self.command(self.path).returncode, 0)

    def test_arbitrary_subject_kind_and_explicit_coordinates(self):
        text = GOOD.replace("стенд atlas", "Панель Atlas").replace(
            "середовище: dev", "середовище: staging; версія: RC-2; зріз: Sample-A")
        self.path.write_text(text, encoding="utf-8")
        self.assertEqual(self.command(self.path).returncode, 0)
        scope, errors = live_check.scope_header(text)
        self.assertEqual(errors, [])
        self.assertEqual(scope, live_check.Scope("панель atlas", "stage", "RC-2", "Sample-A"))

    def test_missing_file_and_invalid_utf8_are_format_failures(self):
        self.path.unlink()
        self.assertEqual(self.command(self.path).returncode, 1)
        self.path.write_bytes(b"\xff")
        self.assertEqual(self.command(self.path).returncode, 1)

    def test_usage_and_help_keep_the_existing_exit_codes(self):
        self.assertEqual(self.command().returncode, 2)
        self.assertEqual(self.command("--help").returncode, 0)

    def test_json_success_and_topic_path_boundary(self):
        checked = self.command(self.path, "--json")
        self.assertEqual(json.loads(checked.stdout)["code"], 0)
        topic = self.make_topic()
        self.assertEqual(self.command(self.path, "--topic", topic).returncode, 2)
        local = topic / self.path.name
        local.write_text(GOOD, encoding="utf-8")
        self.assertEqual(self.command(local.name, "--topic", topic).returncode, 0)

    def test_aliases_and_optional_coordinates(self):
        for value, expected in (("дев", "dev"), ("прод", "prod"), ("staging", "stage"),
                                ("тест", "test"), ("локально", "local")):
            with self.subTest(environment=value):
                text = GOOD.replace("середовище: dev", "середовище: " + value + "; версія: 2; зріз: sample-1")
                scope, errors = live_check.scope_header(text)
                self.assertEqual(errors, [])
                self.assertEqual((scope.environment, scope.version, scope.snapshot), (expected, "2", "sample-1"))
