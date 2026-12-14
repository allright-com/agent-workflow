"""Exercise document refusals through the public CLI as well as scope matching."""
from __future__ import annotations

import json
import subprocess
import sys
from itertools import product

from tests.live_checks import ACCEPTANCE, GOOD, ambiguous_table_headers
from tests.plugin.helpers import IsolatedTestCase, ROOT
from tests.records.support import placeholder_replies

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

    def test_snapshot_and_decision_times_must_exist(self):
        for stamp in ("42.15 48:93", "30.02 10:15", "29.02.2025 23:59", "01.01 24:00", "01.01 23:60"):
            with self.subTest(snapshot=stamp):
                self.path.write_text(GOOD.replace("30.10 10:15", stamp), encoding="utf-8")
                checked = self.command("--form", self.path, "--json")
                self.assertEqual(checked.returncode, 1, checked.stdout)
                self.assertIn("Знято:", json.loads(checked.stdout)["errors"][0])
            with self.subTest(decision=stamp):
                text = GOOD.replace("| так |", "| ні |") + ACCEPTANCE.replace("30.10 10:20", stamp)
                self.path.write_text(text, encoding="utf-8")
                checked = self.command(self.path)
                self.assertEqual(checked.returncode, 1, checked.stdout)
                self.assertIn("Рядків рішення — 0", checked.stdout)

    def test_snapshot_time_allows_whitespace_comma_or_period_before_details(self):
        for suffix in (" UTC", ", Київ", ". Знято з API"):
            with self.subTest(suffix=suffix):
                self.path.write_text(GOOD.replace("30.10 10:15", "30.10 10:15" + suffix), encoding="utf-8")
                checked = self.command(self.path)
                self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
        self.path.write_text(GOOD.replace("30.10 10:15", "30.10 10:150, Київ"), encoding="utf-8")
        self.assertEqual(self.command(self.path).returncode, 1)

    def test_short_nonempty_decision_with_a_leap_day_is_accepted(self):
        for words, stamp in (("ОК", "29.02 00:00"), ("так", "29.02 10:00"), ("+", "29.02.2024 23:59"),
                             ("ОК\ufe0f", "29.02 10:00"), ("[примітка] ３", "29.02 10:00"),
                             ("Лишається «A | B | C | D»", "29.02.2024 23:59")):
            with self.subTest(words=words, stamp=stamp):
                decision = ACCEPTANCE.replace("Цю розбіжність приймаю", words).replace("30.10 10:20", stamp)
                text = GOOD.replace("| так |", "| ні |").replace("30.10 10:15", stamp) + decision
                self.path.write_text(text, encoding="utf-8")
                checked = self.command(self.path)
                self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
                self.assertEqual(self.path.read_text(encoding="utf-8"), text)

    def test_placeholder_replies_leave_a_mismatch_unresolved(self):
        for words in placeholder_replies():
            with self.subTest(words=words):
                decision = ACCEPTANCE.replace("Цю розбіжність приймаю", words)
                text = GOOD.replace("| так |", "| ні |") + decision
                self.path.write_text(text, encoding="utf-8")
                check = live_check.inspect(self.path)
                self.assertEqual(self.path.read_text(encoding="utf-8"), text)
                self.assertEqual(check.errors, [])
                self.assertEqual(check.decisions, 0)
                self.assertEqual(check.mismatched, ["кількість записів до й після"])
                if words:
                    self.assertIn(f"Не розпізнано рішення людини в рядку {len(GOOD.splitlines()) + 1}",
                                  "\n".join(check.readiness_errors()))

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

    def test_optional_edge_pipes_keep_both_yes_and_no_rows_in_the_table(self):
        for verdict in ("так", "ні"):
            for edges in (("", "|"), ("|", ""), ("", "")):
                with self.subTest(verdict=verdict, edges=edges):
                    row = f"{edges[0]} час | 1 | 1 | {verdict} {edges[1]}\n"
                    text = GOOD + row + ("| залишок | 2 | 3 | ні |\n" if verdict == "так" else "")
                    self.path.write_text(text, encoding="utf-8")
                    strict = self.command(self.path)
                    self.assertEqual(strict.returncode, 1, strict.stdout)
                    name = "залишок" if verdict == "так" else "час"
                    reported = self.command("--form", self.path)
                    self.assertEqual(reported.returncode, 0, reported.stdout)
                    self.assertIn(name, reported.stdout)
                    self.path.write_text(text + ACCEPTANCE, encoding="utf-8")
                    self.assertEqual(self.command(self.path).returncode, 0)

    def test_broken_measurement_table_reports_the_physical_line(self):
        preface = "```md\nПриклад\nЩе рядок\n```\n\n"
        document = GOOD.replace("| що |", preface + "| що |", 1)
        number = document.count("\n") + 1
        for interrupted in ("\n", "Рядок без роздільників\n", "залишок | 2 | ні\n"):
            with self.subTest(interrupted=interrupted):
                self.path.write_text(document + interrupted + "| решта | 2 | 3 | ні |\n", encoding="utf-8")
                checked = self.command("--form", self.path, "--json")
                self.assertEqual(checked.returncode, 1, checked.stdout)
                self.assertIn(f"рядку {number}", json.loads(checked.stdout)["errors"][0])

    def test_blank_and_verdict_rows_cannot_start_an_unrelated_table(self):
        divider = "|---|---|---|---|\n"
        for edges, gap, verdict in product((("|", "|"), ("|", ""), ("", "|"), ("", "")),
                                           ("", "\n", "Примітка\n"), ("так", "ні")):
            row = f"{edges[0]} залишок | 2 | 3 | {verdict} {edges[1]}\n"
            for header in (f"{edges[0]}   |   |   |   {edges[1]}\n", "| \u200b | \u2060 | \ufeff | \u200d |\n", "\n" + row):
                with self.subTest(edges=edges, gap=gap, header=header, verdict=verdict):
                    self.path.write_text(GOOD + gap + header + divider + row, encoding="utf-8")
                    self.assertRegex("\n".join(live_check.inspect(self.path).errors), r"рядку [0-9]+")

    def test_verdict_outside_measurements_reports_its_line_in_both_modes(self):
        other = "джерело | час | версія | статус\n---|---|---|---\nAPI | 8 | 9 | ні\n"
        before, header, measurements = GOOD.partition("| що | живе | у нас | збіг |\n")
        for verdict in ("ні", "так"):
            row = f"решта | 2 | 3 | {verdict}\n"
            for prefix, suffix in ((before, header + measurements), (GOOD + other + "\nПримітка\n", "")):
                number = prefix.count("\n") + 1
                for mode in ((), ("--form",)):
                    with self.subTest(verdict=verdict, prefix=prefix, mode=mode):
                        self.path.write_text(prefix + row + suffix, encoding="utf-8")
                        checked = self.command(*mode, self.path, "--json")
                        self.assertEqual(checked.returncode, 1, checked.stdout + checked.stderr)
                        errors = json.loads(checked.stdout)["errors"]
                        self.assertIn(f"рядку {number}", "\n".join(errors))

    def test_inline_code_pipes_preserve_prose_and_measurement_cells(self):
        for ticks in ("`", "``", "```"):
            code = f"{ticks}cat input | sort | uniq | wc -l{ticks}"
            for suffix in (f"\nДля перевірки використано {code}.\n", f"\n{code}\n",
                           f"{code} | 2 | 2 | так\n", "\n~~~md\n| приклад | 2 | 3 | ні |\n~~~\n"):
                with self.subTest(suffix=suffix):
                    self.path.write_text(GOOD + suffix, encoding="utf-8")
                    checked = self.command(self.path)
                    self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
            self.path.write_text(GOOD + f"{code} | 2 | 3 | ні\n", encoding="utf-8")
            checked = self.command(self.path, "--form", "--json")
            self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
            self.assertEqual(json.loads(checked.stdout)["mismatched"], [code])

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

    def test_other_tables_without_a_verdict_leave_the_measurements_intact(self):
        other = "| джерело | час | версія | статус |\n|---|---|---|---|\n| API | 8 | 9 | зібрано |\n"
        for gap in ("", "\n"):
            with self.subTest(gap=gap):
                self.path.write_text(GOOD + gap + other, encoding="utf-8")
                self.assertEqual(self.command(self.path).returncode, 0)

    def test_ambiguous_tables_cannot_hide_a_verdict(self):
        divider = "|---|---|---|---|\n"
        for header, verdict in product(ambiguous_table_headers(), ("так", "ні")):
            with self.subTest(header=header, verdict=verdict):
                self.path.write_text(GOOD + "\n" + header + divider + f"| залишок | 2 | 3 | {verdict} |\n",
                                     encoding="utf-8")
                check = live_check.inspect(self.path)
                diagnostics = "\n".join(check.readiness_errors())
                self.assertIn("Не розпізнано", diagnostics)
                self.assertIn(f"рядку {len(GOOD.splitlines()) + 4}", diagnostics)
                self.assertEqual(check.mismatched, ["залишок"] if verdict == "ні" else [])

    def test_ambiguous_header_is_a_finding_in_form_and_a_refusal_in_strict_mode(self):
        for prefix in (GOOD, GOOD.split("| що |")[0]):
            with self.subTest(prefix=prefix):
                number = len(prefix.splitlines()) + 1
                self.path.write_text(prefix + "| що | живе | у нас | **збіг** |\n"
                                     "|---|---|---|---|\n| залишок | 2 | 3 | ні |\n" + ACCEPTANCE, encoding="utf-8")
                strict = self.command(self.path, "--json")
                form = self.command("--form", self.path, "--json")
                self.assertEqual(strict.returncode, 1, strict.stdout)
                self.assertEqual(form.returncode, 0, form.stdout)
                self.assertEqual(json.loads(form.stdout)["mismatched"], ["залишок"])
                for process, key in ((strict, "errors"), (form, "findings")):
                    self.assertIn(f"Не розпізнано шапку таблиці в рядку {number}",
                                  "\n".join(json.loads(process.stdout)[key]))

    def test_moved_match_column_still_reports_its_no(self):
        text = GOOD + "| джерело | час | `збіг` | статус |\n|---|---|---|---|\n| запізнення | 8 | ні | відкрите |\n"
        self.path.write_text(text, encoding="utf-8")
        check = live_check.inspect(self.path)
        self.assertEqual(check.mismatched, ["запізнення"])
        self.assertIn(f"Не розпізнано рядок зі збігом у рядку {len(text.splitlines())}",
                      "\n".join(check.readiness_errors()))

    def test_escaped_pipes_in_prose_cells_are_literal(self):
        cases = ((r"ліворуч \| праворуч", "ліворуч | праворуч"), (r"\| на початку", "| на початку"),
                 (r"у кінці \|", "у кінці |"), (r"`код | рядок` та \| текст", "`код | рядок` та | текст"),
                 (r"три риски \\\| текст", r"три риски \\| текст"), (r"дві риски \\", r"дві риски \\"))
        for cell, expected in cases:
            with self.subTest(cell=cell):
                text = GOOD + f"{cell}| 2 | 3 | ні\n" + ACCEPTANCE
                self.path.write_text(text, encoding="utf-8")
                check = live_check.inspect(self.path)
                self.assertEqual(check.mismatched, [expected])
                self.assertEqual(check.readiness_errors(), [])

    def test_form_outputs_every_mismatched_measurement(self):
        names = [f"вимір-{index:02d}" for index in range(1, 46)]
        rows = "".join(f"| {name} | 2 | 3 | ні |\n" for name in names)
        self.path.write_text(GOOD + rows, encoding="utf-8")
        plain = self.command("--form", self.path)
        self.assertEqual(plain.returncode, 0, plain.stdout)
        with self.subTest(output="text"):
            self.assertIn(", ".join(names), plain.stdout)
        report = self.command("--form", self.path, "--json")
        self.assertEqual(report.returncode, 0, report.stdout)
        with self.subTest(output="json"):
            self.assertEqual(json.loads(report.stdout).get("mismatched"), names)
        claim = f"Стенд atlas готовий на dev. Доказ `{self.path.name}`."
        _, diagnostics = live_check.assess_claims(claim, self.path.parent)
        with self.subTest(output="short diagnostic"):
            self.assertIn(f"всіх {len(names)} вимірів", diagnostics[0])
            self.assertIn(str(self.path), diagnostics[0])
        self.path.write_text(GOOD + rows + ACCEPTANCE * len(names), encoding="utf-8")
        report = self.command("--form", self.path, "--json")
        self.assertEqual(report.returncode, 0, report.stdout)
        self.assertEqual(json.loads(report.stdout).get("mismatched"), names)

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
