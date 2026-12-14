"""Check the review limit at the document commands and the launcher entry point."""
from __future__ import annotations

import json
import subprocess
import sys
from itertools import product

from tests.plugin.helpers import IsolatedTestCase, ROOT
from tests.plugin.test_commands import FakeClaude, call
from tests.plugin.test_coordinator import run
from tests.records.support import APOSTROPHES, COLON_SPACES, fill_brief, placeholder_replies, write_delivery

from agent_workflow import records
from agent_workflow.hooks import coordinator
from agent_workflow.records import review


class ReviewRoundsTest(IsolatedTestCase):
    def setUp(self):
        super().setUp()
        self.topic = self.tmp / "topic"
        initialized = records.topic_init(self.topic, "Навчальні звіти", "lead", prefix="report")
        self.assertEqual(initialized["code"], 0, initialized)

    def brief(self, number, subject, kind="виправлення", *, apostrophe="ʼ"):
        task = f"report-{number}"
        path = self.topic / "records" / task / "brief.md"
        path.parent.mkdir()
        path.write_text(f"---\nkind: brief\nformat: 1\nid: {task}-brief\nowner: lead\nstatus: ready\n---\n",
                        encoding="utf-8")
        fill_brief(self.topic, task)
        source = path.read_text(encoding="utf-8")
        fields = f"Вид роботи за рев{apostrophe}ю: {kind}\n" if kind else ""
        if subject is not None:
            fields += f"Предмет рев{apostrophe}ю: {subject}\n"
        path.write_text(source.replace("## Що зробити\n\n", f"## Що зробити\n\n{fields}\n"), encoding="utf-8")
        return path

    def command(self, *args):
        process = subprocess.run([sys.executable, "-I", str(ROOT / "lib/agent_workflow/cli.py"),
                                  "task", *args, "--json", "--topic", str(self.topic)],
                                 capture_output=True, text=True)
        outcome = json.loads(process.stdout)
        self.assertEqual(process.returncode, outcome["code"], outcome)
        return outcome

    def test_fourth_fix_requires_one_valid_human_decision(self):
        self.brief(7, "Samples/Notes#08")
        self.brief(8, "https://github.com/samples/notes/pull/8")
        self.brief(9, "samples/notes.git#8")
        fourth = self.brief(10, "samples/notes#8")
        for number in (7, 8, 9):
            self.assertEqual(self.command("check", f"report-{number}")["code"], 0)

        refused = self.command("check", "report-10", "--run")
        self.assertEqual(refused["code"], 1, refused)
        self.assertNotIn("checks", refused)
        for part in ("report-7, report-8, report-9", "Слово людини:", "звузити обіцянку чи змінити спосіб"):
            self.assertIn(part, refused["message"])

        base = fourth.read_text(encoding="utf-8")
        decision = "Слово людини: «Звужуємо обіцянку» (14.02 10:15)\n"
        for invalid in (decision.replace("14.02", "31.02"), decision.replace("«Звужуємо обіцянку»", "«   »"),
                        decision * 2, f"```text\n{decision}```\n"):
            with self.subTest(decision=invalid):
                fourth.write_text(base + "\n" + invalid, encoding="utf-8")
                self.assertEqual(self.command("check", "report-10")["code"], 1)
        fourth.write_text(base + "\n" + decision, encoding="utf-8")
        self.assertEqual(self.command("check", "report-10")["code"], 0)
        fourth.write_text(base + "\n" + decision.replace("Слово людини", "Слово власника"), encoding="utf-8")
        self.assertEqual(self.command("check", "report-10")["code"], 0)

    def test_cancellation_other_subjects_and_non_fixes_leave_the_slot_available(self):
        subject = "sample-report"
        self.brief(1, subject)
        self.brief(2, subject)
        self.brief(3, subject)
        self.brief(4, "another-report")
        self.brief(5, subject, "повторний прохід")
        self.brief(6, "another-report", None)
        self.brief(7, subject)

        refused = self.command("check", "report-7")
        self.assertEqual(refused["code"], 1, refused)
        cancelled = self.command("cancel", "report-3", "--reason", "Роботу знято", "--authority", "Рішення людини")
        self.assertEqual(cancelled["code"], 0, cancelled)
        self.assertEqual(self.command("check", "report-7")["code"], 0)
        self.assertEqual(self.command("check", "report-5")["code"], 0)
        self.assertIn("Вид роботи за ревʼю:", self.command("check", "report-6")["message"])
        self.assertEqual(self.command("check", "report-4")["code"], 0)

    def test_apostrophes_are_equivalent_only_in_field_names(self):
        subject = "розділ-обʼєм"
        for number, apostrophe in enumerate(("‘", "ʻ", "`"), 1):
            self.brief(number, subject, apostrophe=apostrophe)
        fourth = self.brief(4, subject)
        source = fourth.read_text(encoding="utf-8")
        for apostrophe, space in product(APOSTROPHES, COLON_SPACES):
            with self.subTest(apostrophe=apostrophe, space=space):
                variant = source.replace("ревʼю:", f"рев{apostrophe}ю{space}:  ")
                fourth.write_text(variant, encoding="utf-8")
                check = records.task_review_check(self.topic, "report-4")
                self.assertEqual(check["code"], 1, check)
                self.assertIn("report-1, report-2, report-3", check["message"])
                decision = f"\nСлово  людини{space}:  «так» (14.02 10:15)\n"
                fourth.write_text(variant + decision, encoding="utf-8")
                self.assertEqual(records.task_review_check(self.topic, "report-4")["code"], 0)
        for literal in ("розділ-об’єм", "розділ-об'єм", "Розділ-обʼєм"):
            with self.subTest(literal=literal):
                fourth.write_text(source.replace(subject, literal), encoding="utf-8")
                self.assertEqual(self.command("check", "report-4")["code"], 0)

    def test_verbatim_review_uses_normalized_field_names_and_literal_values(self):
        quote = "«Рядок  з U+200B\u200b і `'`»"
        for apostrophe, space in product(APOSTROPHES, COLON_SPACES):
            with self.subTest(apostrophe=apostrophe, space=space):
                text = f"Рев{apostrophe}ю  дослівно{space}:  {quote}\n"
                self.assertEqual(review.review_fields(text)["Ревʼю дослівно"][0].value, quote)

    def assert_review_refusal_at_entry_points(self, brief, text, *diagnostics):
        task = brief.parent.name
        commands = (["task", "check", task], ["task", "start", task],
                    ["start", "executor", "--task", task, "--dry-run"],
                    ["spawn", "executor", "--task", task, "--dry-run"],
                    ["task", "submit", task], ["task", "accept", task, "--evidence", "Звірено"])
        for command in commands:
            with self.subTest(command=command):
                before = text if command[1] != "accept" else text.replace('status: "ready"', 'status: "submitted"')
                brief.write_text(before, encoding="utf-8")
                code, out, err = call(command, cwd=self.topic)
                self.assertEqual(code, 1, out + err)
                for diagnostic in diagnostics:
                    self.assertIn(diagnostic.casefold(), (out + err).casefold())
                self.assertEqual(brief.read_text(encoding="utf-8"), before)
                self.assertFalse((brief.parent / "history").exists())
                self.assertFalse((brief.parent / "acceptance.md").exists())

    def test_every_formatted_review_field_is_rejected_with_its_line_and_plain_form(self):
        fields = {"Вид роботи за ревʼю": "звичайна робота", "Предмет ревʼю": "sample", "PR": "team/reports#8",
                  "Ревʼю дослівно": "«Звіт повторює рядок»", "Розбір зауваження": "review.md",
                  "Слово людини": "«ОК» (14.02 10:15)", "Слово власника": "«ОК» (14.02 10:15)"}
        styles = ("{}:", "**{}**:", "**{}:**", "*{}*:", "_{}_:")
        brief = self.brief(1, None, kind=None)
        base = brief.read_text(encoding="utf-8") + "\n"
        number = len(base.splitlines()) + 1
        for (name, value), marker, style, indent in product(fields.items(), ("", "- ", "* ", "+ ", "1. "),
                                                            styles, ("", " ", "\u00a0", "\t")):
            if not (marker or indent) and style == "{}:":
                continue
            line = f"{indent}{marker}{style.format(name)} {value}"
            with self.subTest(line=line):
                brief.write_text(base + line + "\n", encoding="utf-8")
                check = records.task_review_check(self.topic, "report-1")
                self.assertEqual(check["code"], 1, check)
                self.assertIn("Не розпізнано", check["message"])
                self.assertIn(f'поле "{name}:" у рядку {number}', check["message"])
                self.assertIn(f"`{name}: ", check["message"])

    def test_formatted_review_fields_cannot_turn_the_fourth_fix_into_an_ordinary_task(self):
        self.addCleanup(FakeClaude(self.tmp / "fakebin").restore)
        for number in (1, 2, 3):
            self.brief(number, "sample")
        brief = self.brief(4, None, kind=None)
        (self.topic / "work" / "report-4").mkdir(parents=True)
        write_delivery(self.topic, "report-4")
        base = brief.read_text(encoding="utf-8") + "\n"
        for first, second in (("- Вид роботи за ревʼю: виправлення", "- Предмет ревʼю: sample"),
                              ("\u00a0Вид роботи за ревʼю: виправлення", "\t**Предмет ревʼю:** sample")):
            with self.subTest(first=first, second=second):
                self.assert_review_refusal_at_entry_points(brief, base + first + "\n" + second + "\n",
                                                           "Не розпізнано", f"рядку {len(base.splitlines()) + 1}")

    def test_invalid_kind_in_a_prior_brief_for_this_subject_stops_the_count(self):
        self.addCleanup(FakeClaude(self.tmp / "fakebin").restore)
        self.brief(1, "Samples/Notes#08")
        self.brief(2, "https://github.com/samples/notes/pull/8")
        prior = self.brief(3, "samples/notes.git#8")
        brief = self.brief(4, "samples/notes#8")
        (self.topic / "work" / "report-4").mkdir(parents=True)
        write_delivery(self.topic, "report-4")
        base = brief.read_text(encoding="utf-8")
        previous = prior.read_text(encoding="utf-8")
        original = "Вид роботи за ревʼю: виправлення"
        number = previous.splitlines().index(original) + 1
        for kind in ("Вид роботи за ревʼю: невідомо", "- **Вид роботи за ревʼю:** виправлення",
                     "Вид роботи за ревю: виправлення"):
            with self.subTest(kind=kind):
                prior.write_text(previous.replace(original, kind), encoding="utf-8")
                self.assert_review_refusal_at_entry_points(brief, base, "records/report-3/brief.md",
                                                           "Не розпізнано", f"рядку {number}")
        prior.write_text(previous, encoding="utf-8")
        brief.write_text(base + "\nСлово людини: «ОК» (14.02 10:15)\n", encoding="utf-8")
        self.assertEqual(self.command("submit", "report-4")["status"], "submitted")
        self.assertEqual(self.command("accept", "report-4", "--evidence", "Звірено")["status"], "closed")
        self.assertTrue((brief.parent / "acceptance.md").is_file())

    def test_subject_without_recognized_kind_is_refused_at_every_entry_point(self):
        claude = FakeClaude(self.tmp / "fakebin")
        self.addCleanup(claude.restore)
        brief = self.brief(1, "sample", kind=None)
        (self.topic / "work" / "report-1").mkdir(parents=True)
        write_delivery(self.topic, "report-1")
        source = brief.read_text(encoding="utf-8")
        for kind in ("", "\nВид роботи за ревю: виправлення\n", "\nВид роботи за ревʼю: невідомо\n"):
            with self.subTest(kind=kind):
                ready = (source + kind).replace("Предмет ревʼю:", "Предмет  рев‘ю :")
                brief.write_text(ready, encoding="utf-8")
                for action in ("check", "start", "submit"):
                    outcome = self.command(action, "report-1")
                    self.assertEqual(outcome["code"], 1, outcome)
                    self.assertIn("Вид роботи за ревʼю:", outcome["message"])
                for launcher in ("start", "spawn"):
                    code, out, err = call([launcher, "executor", "--task", "report-1", "--dry-run"], cwd=self.topic)
                    self.assertEqual((code, out), (1, ""), err)
                    self.assertIn("Вид роботи за ревʼю:", err)
                self.assertEqual(brief.read_text(encoding="utf-8"), ready)
                submitted = ready.replace('status: "ready"', 'status: "submitted"')
                brief.write_text(submitted, encoding="utf-8")
                outcome = self.command("accept", "report-1", "--evidence", "Звірено")
                self.assertEqual(outcome["code"], 1, outcome)
                self.assertIn("Вид роботи за ревʼю:", outcome["message"])
                self.assertEqual(brief.read_text(encoding="utf-8"), submitted)
                self.assertFalse((brief.parent / "history").exists())
                self.assertFalse((brief.parent / "acceptance.md").exists())

    def test_placeholder_with_a_valid_time_is_not_a_human_word(self):
        for number in (1, 2, 3):
            self.brief(number, "sample")
        fourth = self.brief(4, "sample")
        source = fourth.read_text(encoding="utf-8")
        for quote in ('«…»', '«...»', '« "" »', '«»', '""', '«Змінюємо…»'):
            with self.subTest(quote=quote):
                fourth.write_text(source + f"\nСлово людини: {quote} (14.02 10:15)\n", encoding="utf-8")
                check = self.command("check", "report-4")
                self.assertEqual(check["code"], 0 if quote == '«Змінюємо…»' else 1, check)

    def test_placeholder_replies_do_not_open_a_fourth_round(self):
        for number in (1, 2, 3):
            self.brief(number, "sample")
        fourth = self.brief(4, "sample")
        old_brief = self.brief(5, None, kind=None)
        source = fourth.read_text(encoding="utf-8")
        for words in placeholder_replies():
            with self.subTest(words=words):
                fourth.write_text(source + f"\nСлово людини: «{words}» (14.02 10:15)\n", encoding="utf-8")
                check = records.task_review_check(self.topic, "report-4")
                self.assertEqual(check["code"], 1, check)
                self.assertIn("три кола виправлень", check["message"])
                self.assertIn(f'Не розпізнано "Слово людини:" у рядку {len(source.splitlines()) + 2}', check["message"])
        for words in ("ОК", "так", "+", "Зміни  спосіб\u200b", "(уточнення) 3", "ОК\u034f\ufe0f"):
            with self.subTest(words=words):
                text = source + f"\nСлово людини: «{words}» (14.02 10:15)\n"
                fourth.write_text(text, encoding="utf-8")
                self.assertEqual(self.command("check", "report-4")["code"], 0)
                self.assertEqual(fourth.read_text(encoding="utf-8"), text)
        self.assertEqual(self.command("check", "report-5")["code"], 0)
        self.assertNotIn("Предмет ревʼю:", old_brief.read_text(encoding="utf-8"))

    def test_submit_checks_the_review_limit_even_without_start(self):
        for number in (1, 2, 3):
            self.brief(number, "sample")
        fourth = self.brief(4, "sample")
        (self.topic / "work" / "report-4").mkdir(parents=True)
        write_delivery(self.topic, "report-4")
        before = fourth.read_bytes()
        check = self.command("check", "report-4", "--delivery")
        self.assertEqual(check["code"], 1, check)
        refused = self.command("submit", "report-4")
        self.assertEqual(refused["code"], 1, refused)
        self.assertEqual(refused["message"], check["message"])
        self.assertEqual(fourth.read_bytes(), before)
        self.assertFalse((fourth.parent / "history").exists())

        fourth.write_bytes(before + "\nСлово людини: «Змінюємо спосіб» (14.02 10:15)\n".encode())
        self.assertEqual(self.command("submit", "report-4")["status"], "submitted")
        self.assertEqual(self.command("accept", "report-4", "--evidence", "Звірено")["status"], "closed")
        self.assertTrue((fourth.parent / "acceptance.md").is_file())

    def test_accept_checks_a_manually_submitted_brief_and_allows_return_and_cancel(self):
        for number in (1, 2, 3):
            self.brief(number, "sample")
        fourth = self.brief(4, "sample")
        (self.topic / "work" / "report-4").mkdir(parents=True)
        write_delivery(self.topic, "report-4")
        before = fourth.read_bytes().replace(b'status: "ready"', b'status: "submitted"')
        fourth.write_bytes(before)
        check = self.command("check", "report-4", "--delivery")
        self.assertEqual(check["code"], 1, check)
        refused = self.command("accept", "report-4", "--evidence", "Звірено")
        self.assertEqual(refused["code"], 1, refused)
        self.assertEqual(refused["message"], check["message"])
        self.assertEqual(fourth.read_bytes(), before)
        self.assertFalse((fourth.parent / "acceptance.md").exists())
        self.assertFalse((fourth.parent / "history").exists())

        returned = self.command("return", "report-4", "--reason", "Потрібне рішення")
        self.assertEqual(returned["status"], "running")
        cancelled = self.command("cancel", "report-4", "--reason", "Знято", "--authority", "Рішення людини")
        self.assertEqual(cancelled["status"], "cancelled")

    def test_a_fix_must_name_one_subject(self):
        for number, subject in enumerate((None, "", "sample\nПредмет ревʼю: other"), 1):
            with self.subTest(subject=subject):
                self.brief(number, subject)
                outcome = self.command("check", f"report-{number}")
                self.assertEqual(outcome["code"], 1, outcome)
                self.assertIn("Предмет ревʼю:", outcome["message"])

    def test_topic_index_keeps_earlier_rounds_after_a_task_prefix_change(self):
        def new_fix():
            created = records.task_new(self.topic, "Виправлення звіту")
            self.assertEqual(created["code"], 0, created)
            task = created["task_id"]
            fill_brief(self.topic, task)
            path = self.topic / "records" / task / "brief.md"
            text = path.read_text(encoding="utf-8")
            path.write_text(text + "\nВид роботи за ревʼю: виправлення\nПредмет ревʼю: sample\n", encoding="utf-8")
            return task

        old = [new_fix() for _ in range(3)]
        topic = self.topic / "topic.md"
        text = topic.read_text(encoding="utf-8")
        topic.write_text(text.replace('task-prefix: "report"', 'task-prefix: "fix"'), encoding="utf-8")
        fourth = new_fix()
        self.assertEqual(fourth, "fix-1")
        outcome = self.command("check", fourth)
        self.assertEqual(outcome["code"], 1, outcome)
        self.assertIn(", ".join(old), outcome["message"])
        self.assertEqual(self.command("check", old[0])["code"], 0)

    def test_review_refusal_leaves_the_task_unstarted(self):
        for number in (1, 2, 3):
            self.brief(number, "sample")
        fourth = self.brief(4, "sample")
        before = fourth.read_bytes()
        self.assertEqual(self.command("start", "report-4")["code"], 1)
        self.assertEqual(fourth.read_bytes(), before)
        self.assertFalse((fourth.parent / "history").exists())

    def test_launcher_can_reuse_the_review_limit_without_changing_the_brief(self):
        for number in (1, 2, 3):
            self.brief(number, "sample")
        fourth = self.brief(4, "sample")
        self.brief(5, None, None)
        check = getattr(records, "task_review_check", None)
        self.assertTrue(callable(check), "The launcher needs the read-only review check.")
        before = fourth.read_bytes()
        self.assertEqual(check(self.topic, "report-4")["code"], 1)
        self.assertEqual(check(self.topic, "report-5")["code"], 0)
        self.assertEqual(fourth.read_bytes(), before)
        fourth.write_bytes(before + "\nСлово людини: «Змінюємо спосіб» (14.02 10:15)\n".encode())
        self.assertEqual(check(self.topic, "report-4")["code"], 0)

    def test_launch_requires_human_word_for_fourth_fix(self):
        claude = FakeClaude(self.tmp / "fakebin")
        self.addCleanup(claude.restore)
        for number in (1, 2, 3):
            self.brief(number, "sample")
        fourth = self.brief(4, "sample")
        before = fourth.read_bytes()
        for launcher in ("spawn", "start"):
            with self.subTest(launcher=launcher):
                args = [launcher, "executor", "--task", "report-4", "--dry-run"]
                code, out, err = call(args, cwd=self.topic)
                self.assertEqual(code, 1, err)
                self.assertEqual(out, "")
                self.assertIn("Слово людини:", err)
        self.assertEqual(fourth.read_bytes(), before)
        fourth.write_bytes(before + "\nСлово людини: «Змінюємо спосіб» (14.02 10:15)\n".encode())
        for launcher in ("spawn", "start"):
            with self.subTest(launcher=launcher):
                code, out, err = call([launcher, "executor", "--task", "report-4", "--dry-run"], cwd=self.topic)
                self.assertEqual(code, 0, err)
                self.assertEqual(json.loads(out)["command"][0], str(claude.path))

    def test_brief_template_example_drives_review_rounds_and_compaction(self):
        template = (ROOT / "templates" / "brief.md").read_text(encoding="utf-8")
        _, fence, example = template.partition("```md\n")
        self.assertTrue(fence, "The brief template must include a fenced review example.")
        example, _, _ = example.partition("```\n")
        open_example, _, _ = example.partition("Закрито: ")
        subject = next(line.removeprefix("Предмет ревʼю: ") for line in example.splitlines()
                       if line.startswith("Предмет ревʼю: "))
        for number in (1, 2, 3):
            self.brief(number, subject)
        fourth = self.brief(4, None, kind=None)
        original = fourth.read_text(encoding="utf-8")
        self.set_role("manager", self.topic)
        event = {"source": "compact", "cwd": str(self.topic)}
        modules, _ = coordinator.discover()

        without_word = "\n".join(line for line in open_example.splitlines() if not line.startswith("Слово людини:"))
        fourth.write_text(original + "\n```md\n" + without_word + "\n```\n", encoding="utf-8")
        self.assertEqual(records.task_review_check(self.topic, "report-4")["code"], 0)
        self.assertNotIn("Відкриті зауваження ревʼю:", run("SessionStart", event, modules))

        fourth.write_text(original + "\n" + without_word, encoding="utf-8")
        check = records.task_review_check(self.topic, "report-4")
        self.assertEqual(check["code"], 1, check)
        self.assertIn("три кола виправлень", check["message"])
        fourth.write_text(original + "\n" + open_example, encoding="utf-8")
        self.assertEqual(records.task_review_check(self.topic, "report-4")["code"], 0)
        context = json.loads(run("SessionStart", event, modules))["hookSpecificOutput"]["additionalContext"]
        self.assertIn("records/report-4/brief.md:", context)
        self.assertIn("Джерело: [запис рецензента](review.md#rows) · Загроза: підсумок містить дублікати рядків"
                      " · Межа обіцянки: поточний звіт", context)
        self.assertIn("`Закрито: ще ні`", template)
        fourth.write_text(original + "\n" + open_example + "Закрито: ще ні\n", encoding="utf-8")
        self.assertIn("Відкриті зауваження ревʼю:", run("SessionStart", event, modules))

        fourth.write_text(original + "\n" + example, encoding="utf-8")
        self.assertNotIn("Відкриті зауваження ревʼю:", run("SessionStart", event, modules))
