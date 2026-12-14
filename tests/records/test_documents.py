from __future__ import annotations

import sys
import unittest
from pathlib import Path


sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "lib"))

from agent_workflow.records import check_document, doc_check, parse_document
from agent_workflow.records.criteria import check_brief, check_delivery


REPO = Path(__file__).resolve().parents[2]


class DocumentTests(unittest.TestCase):
    def test_all_six_handwritten_examples_are_readable(self):
        paths = sorted((REPO / "examples/small-task").glob("*.md"))
        self.assertEqual(len(paths), 6)
        checked = doc_check(paths)
        self.assertEqual(checked["code"], 0, checked)
        brief = (REPO / "examples/small-task/brief.md").read_text(encoding="utf-8")
        delivery = (REPO / "examples/small-task/delivery.md").read_text(encoding="utf-8")
        self.assertEqual(check_brief(brief)["code"], 0)
        self.assertEqual(check_delivery(delivery, brief)["code"], 0)

    def test_all_templates_require_filling(self):
        paths = sorted((REPO / "templates").glob("*.md"))
        self.assertEqual(len(paths), 7)
        for path in paths:
            with self.subTest(path=path.name):
                self.assertEqual(check_document(path.read_text(encoding="utf-8"))["code"], 1)

    def test_simple_quoted_scalars_and_crlf(self):
        text = '---\r\nkind: topic\r\nformat: 1\r\nid: "sample-1"\r\nowner: \'reader\'\'s role\'\r\nstatus: active\r\n---\r\n# Topic\r\n'
        parsed = check_document(text)
        self.assertEqual(parsed["code"], 0, parsed)
        self.assertEqual(parsed["header"]["owner"], "reader's role")
        self.assertIn("\r\n", parsed["body"])

    def test_duplicate_keys_and_nested_yaml_are_rejected(self):
        for text in ('---\nkind: topic\nkind: brief\n---\n', '---\nowner:\n  name: role\n---\n', '---\nid: [a, b]\n---\n'):
            self.assertEqual(parse_document(text)["code"], 1)

    def test_unknown_format_precedes_missing_fields(self):
        checked = check_document('---\nformat: 7\n---\n')
        self.assertEqual(checked["code"], 2)

    def test_status_belongs_to_document_kind(self):
        text = (REPO / "examples/small-task/topic.md").read_text(encoding="utf-8")
        self.assertEqual(check_document(text.replace("status: active", "status: submitted"))["code"], 1)

    def test_closed_brief_requires_acceptance_link(self):
        text = (REPO / "examples/small-task/brief.md").read_text(encoding="utf-8")
        self.assertEqual(check_document(text.replace("[акт](acceptance.md)", "немає акта"))["code"], 1)

    def test_missing_expectation_is_rejected(self):
        text = (REPO / "examples/small-task/brief.md").read_text(encoding="utf-8")
        text = text[:text.index("## Критерій приймання")] + "## Критерій приймання\n\nC1. Перевірити файл.\n"
        checked = check_brief(text)
        self.assertEqual(checked["code"], 1)
        self.assertTrue(any("очікуваного" in error for error in checked["errors"]))

    def test_missing_section_and_body_fillers_are_rejected(self):
        text = (REPO / "examples/small-task/brief.md").read_text(encoding="utf-8")
        self.assertEqual(check_brief(text.replace("## Читач", "## Інший розділ"))["code"], 1)
        self.assertEqual(check_brief(text + "\n<missing detail>\n")["code"], 1)

    def test_author_addresses_pass_but_placeholders_still_fail_task_checks(self):
        example = REPO / "examples/small-task"
        author = ('Автор: Sample Author <sample+git@docs.example.test>\n'
                  'Співавтор: Імʼя <редактор@пошта.укр>\n')
        brief = (example / "brief.md").read_text(encoding="utf-8").replace(
            "## Що зробити\n\n", f"## Що зробити\n\n{author}\n", 1)
        delivery = (example / "delivery.md").read_text(encoding="utf-8").replace(
            "## Що зроблено\n\n", f"## Що зроблено\n\n{author}\n", 1)
        self.assertEqual(check_brief(brief)["code"], 0)
        self.assertEqual(check_delivery(delivery, brief)["code"], 0)

        for placeholder in ("<шлях до файла>", "<registry:port/package@version>", "<...@ref>",
                            "<...@example.test>", "<@example.test>", "<name@domain>",
                            "<release:tag@example.test>", "<folder/name@example.test>",
                            "<some name@example.test>", "<name@sub..example.test>", "<>"):
            with self.subTest(placeholder=placeholder):
                filler = f"\nАвтор: Sample Author {placeholder}\n"
                for checked in (check_brief(brief + filler), check_delivery(delivery + filler, brief)):
                    self.assertEqual(checked["code"], 1)
                    self.assertIn(placeholder, " ".join(checked["errors"]))
                    self.assertNotIn("<sample+git@docs.example.test>", " ".join(checked["errors"]))
        after_inline_code = "\n```приклад``` з підказкою.\nВстав <доказ>.\n"
        self.assertEqual(check_brief(brief + after_inline_code)["code"], 1)

    def test_email_like_values_are_placeholders_outside_the_signature_fields(self):
        example = REPO / "examples/small-task"
        brief = (example / "brief.md").read_text(encoding="utf-8")
        delivery = (example / "delivery.md").read_text(encoding="utf-8")
        locations = ("{}", "Встанови {}", "Sample Author {}", "Кому: Sample Author {}", "- Автор: Sample Author {}",
                     "**Автор:** Sample Author {}", "Автор: Sample Author {} і більше", "`git commit --author=\"Sam {}\"`")
        for address in ("<package@1.x>", "<sample+git@docs.example.test>", "<редактор@пошта.укр>"):
            for location in locations:
                with self.subTest(address=address, location=location):
                    suffix = "\n" + location.format(address) + "\n"
                    for text, checked in ((brief, check_brief(brief + suffix)),
                                          (delivery, check_delivery(delivery + suffix, brief))):
                        self.assertEqual(checked["code"], 1, checked)
                        self.assertIn(f"рядок {len(text.splitlines()) + 2} — {address}", "\n".join(checked["errors"]))

    def test_zero_expectation_requires_positive_control(self):
        text = (REPO / "examples/small-task/brief.md").read_text(encoding="utf-8")
        text = text[:text.index("## Критерій приймання")] + "## Критерій приймання\n\nC1. `grep -c missing delivery.md` → 0.\n"
        self.assertEqual(check_brief(text)["code"], 1)
        self.assertEqual(check_brief(text + "Позитивний контроль: \nМежа: лише файл.\n")["code"], 1)
        self.assertEqual(check_brief(text + "Позитивний контроль: `grep -c Вердикт delivery.md` → 1.\n")["code"], 0)

    def test_verdict_version_and_each_evidence_are_required(self):
        brief = (REPO / "examples/small-task/brief.md").read_text(encoding="utf-8")
        delivery = (REPO / "examples/small-task/delivery.md").read_text(encoding="utf-8")
        for changed in (delivery.replace("Вердикт:", "Підсумок:", 1),
                        delivery.replace("версія memo-1, контрольна сума за cksum: 2940911902, 303 байти", "наявний текст"),
                        delivery.replace("C2: за тими", "Інший пункт: за тими")):
            with self.subTest(change=changed[:100]):
                self.assertEqual(check_delivery(changed, brief)["code"], 1)
