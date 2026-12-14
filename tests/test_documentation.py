import json
import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
ROLE_GUIDES = {
    "docs/agent-setup.md": "plugin.md",
    "roles/manager.md": "../docs/plugin.md",
}
SKILL_DIRS = ("kit/skills", "starter/.claude/skills")
TAGS_URL = "https://github.com/allright-com/agent-workflow/tags"


def read(path):
    return (ROOT / path).read_text(encoding="utf-8")


class DocumentationTest(unittest.TestCase):
    def test_manager_first_reply_limit(self):
        settings = json.loads(read(".claude-plugin/plugin.json"))["userConfig"]
        minutes = settings["turn_time_limit_min"]["default"]
        for path, guide in {"README.md": "docs/plugin.md", **ROLE_GUIDES}.items():
            with self.subTest(path=path):
                content = " ".join(read(path).split())
                self.assertRegex(content, rf"самого менеджера[^.!?]*[.]? [^.!?]*\b{minutes} хвилин")
                self.assertIn("цілими хвилинами", content)
                self.assertIn("`0` вимикає ліміт", content)
                self.assertIn(f"({guide}#спершу-відповідь-userpromptsubmit-pretooluse)", content)

    def test_only_executor_writes_work_state(self):
        for path, guide in ROLE_GUIDES.items():
            with self.subTest(path=path):
                content = " ".join(read(path).split())
                self.assertIn("Лише виконавець пише файл стану своєї роботи", content)
                self.assertIn("`records/state/<id роботи>.md`", content)
                self.assertIn(f"({guide}#межа-запису-pretooluse-write-edit-notebookedit-bash)", content)
        self.assertNotIn("agent-workflow state new", read("roles/manager.md"))

    def test_connector_permissions_and_git_attribution(self):
        for path, guide in ROLE_GUIDES.items():
            with self.subTest(path=path):
                content = " ".join(read(path).split())
                self.assertIn("однозначне читання", content)
                self.assertIn("діалог дозволу", content)
                self.assertIn("відмову з підказкою про `mcp_allow`", content)
                self.assertIn(f"({guide}#дії-конекторів-pretooluse-mcp)", content)
                for option in ("commit_author", "allow_co_authored_by"):
                    self.assertIn(f"`{option}`", content)
                self.assertIn(f"({guide}#атрибуція-комітів-pretooluse-bash)", content)

    def test_hook_policy_requests_simpler_input_or_asks_a_person(self):
        plugin_intro = read("docs/plugin.md").split("\n## ", 1)[0]
        for path, passages in (
            ("docs/plugin.md", plugin_intro.split("\n\n")),
            ("README.md", read("README.md").splitlines()),
        ):
            with self.subTest(path=path):
                policy = [
                    " ".join(passage.split()) for passage in passages
                    if "запобіжник від типових помилок агента" in passage
                ]
                self.assertEqual(len(policy), 1, path)
                for fragment in (
                    "За сумніву", "відхиляє дію", "спростити", "або питає людину",
                    "захисту від навмисного обходу", "ізоляція поза плагіном",
                ):
                    self.assertIn(fragment, policy[0])

    def test_hook_limits_describe_where_checks_stop(self):
        section = read("docs/plugin.md").split("\n## Межі хуків\n", 1)[1].split("\n### ", 1)[0]
        limits = " ".join(section.split())
        for limit, fragments in (
            ("Bash", ("посилання, створене й використане в тому самому виклику Bash", "поза цією перевіркою")),
            ("MCP", ("за повною назвою інструмента", "Поведінку дії на сервері звіряє людина")),
            ("client events", ("Форми подій клієнта", "перевірені лише підставними подіями", "у живій сесії")),
            ("environments", ("модульні тести в CI", "живого прогону", "у Code та Cowork на Windows і macOS")),
        ):
            with self.subTest(limit=limit):
                for fragment in fragments:
                    self.assertIn(fragment, limits)

    def test_starter_download_uses_tag_and_checks_version_before_copying(self):
        section = read("docs/app.md").split("\n## 5. ", 1)[1].split("\n## 6. ", 1)[0]
        before_copy, copy, _ = section.partition("\n5. Скопіюй `starter`")
        self.assertTrue(copy, "The starter guide must include the copy step")
        with self.subTest(check="select a tag before downloading"):
            download = before_copy.split("\n3. ", 1)[0]
            self.assertIn(f"]({TAGS_URL})", download)
            self.assertIn("`agent-workflow--v<версія>`", download)
            self.assertIn('"zip"', download)
            self.assertNotIn("agent-workflow-main", section)
        with self.subTest(check="compare the archive manifest with the tag"):
            verification = " ".join(before_copy.split())
            for fragment in ("`.claude-plugin/plugin.json`", "`version`", "номером вибраного тегу"):
                self.assertIn(fragment, verification)

    def test_independent_check_before_seeing_the_first_answer(self):
        section = read("docs/app.md").split("## 9. ", 1)[1].split("## 10. ", 1)[0]
        _, prompt = re.findall(r"```text\n(.*?)\n```", section, re.DOTALL)
        instructions = {"docs/app.md": prompt}
        for directory in SKILL_DIRS:
            path = f"{directory}/verify-result/SKILL.md"
            _, instructions[path] = read(path).split("\n3. ", 1)
        for path, instruction in instructions.items():
            with self.subTest(path=path):
                normalized = " ".join(instruction.lower().split())
                self.assertRegex(
                    normalized,
                    r"спершу[^.]*задачу[^.]*умови[^.]*дозволені джерела.{0,80}окремий підрахунок"
                    r".{0,35}лише після підрахунку[^.]*першу відповідь.{0,90}порівня"
                    r".*переліч усі (?:відкриті джерела|джерела, які відкрив)",
                )

    def test_verify_skill_keeps_five_steps_and_body_budget(self):
        for directory in SKILL_DIRS:
            with self.subTest(directory=directory):
                _, header, body = read(f"{directory}/verify-result/SKILL.md").split("---\n", 2)
                description = json.loads(header.split("description: ", 1)[1])
                self.assertEqual(len(description), 191)
                self.assertEqual(re.findall(r"(?m)^(\d+)\. ", body), list("12345"))
                self.assertLessEqual(len(body), 2697)

    def test_journal_example_names_the_responsible_role(self):
        for directory in SKILL_DIRS:
            with self.subTest(directory=directory):
                example = read(f"{directory}/work-journal/SKILL.md").split("## Приклад запису", 1)[1]
                self.assertRegex(example, r"(?m)^- Далі: .*\bаналітик\b")

    def test_install_check_uses_defaults_without_a_count(self):
        install = read("docs/install.md").split("## Встановлення\n", 1)[1].split("## Перевірка\n", 1)[0]
        self.assertIn("типові значення", install)
        self.assertNotRegex(install, r"\d+ userConfig options not yet set")

    def test_doctor_check_names_the_release_version(self):
        verification = read("docs/install.md").split("## Перевірка\n", 1)[1].split("## Оновлення\n", 1)[0]
        self.assertIn("Після встановлення випуску 0.4.0 `doctor`", verification)

    def test_upgrade_saves_work_before_updating_and_resumes_in_a_new_session(self):
        update = read("docs/install.md").split("## Оновлення\n", 1)[1].split("## Відкат\n", 1)[0]
        self.assertIn("### Перехід з 0.3.0\n", update)
        update_commands, migration = update.split("### Перехід з 0.3.0\n", 1)
        self.assertIn("claude plugin marketplace update agent-workflow", update_commands)
        self.assertIn("claude plugin update agent-workflow@agent-workflow", update_commands)
        self.assertEqual(re.findall(r"(?m)^(\d+)\. ", migration), list("123"))
        _, save, upgrade, restart = re.split(r"(?m)^\d+\. ", migration)
        for fragment in ("стан незакінченої роботи", "шляхи до доказів", "`--resume`"):
            self.assertIn(fragment, save)
        for fragment in ("agent-workflow-kit@agent-workflow", "`verify-result`", "`work-journal`", "свої зміни"):
            self.assertIn(fragment, upgrade)
        for fragment in ("agent-workflow doctor", "нову сесію зі збереженого стану", "`0`", "MCP",
                         "`commit_author`", "`opus`", "`sonnet`", "`mcp_allow`", "шаблони з `*`",
                         "лише точні повні назви", "`mcp__<сервер>__<дія>`"):
            self.assertIn(fragment, " ".join(restart.split()))
        self.assertIn("(docs/install.md#перехід-з-030)", read("README.md"))

    def test_upgrade_step_covers_each_installation_method(self):
        migration = read("docs/install.md").split("### Перехід з 0.3.0\n", 1)[1]
        upgrade = migration.split("\n2. ", 1)[1].split("\n3. ", 1)[0]
        routes = {
            title: " ".join(instructions.split())
            for title, instructions in re.findall(
                r"(?ms)^   - \*\*([^*\n]+)\.\*\* (.+?)(?=^   - |\Z)", upgrade,
            )
        }
        self.assertNotIn("claude plugin", upgrade.splitlines()[0])
        for method, plugin in (
            ("Повний плагін у терміналі", "agent-workflow"),
            ("Набір у терміналі", "agent-workflow-kit"),
        ):
            with self.subTest(method=method):
                commands = re.findall(r"`(claude plugin [^`]+)`", routes.get(method, ""))
                self.assertEqual(commands, [
                    "claude plugin marketplace update agent-workflow",
                    f"claude plugin update {plugin}@agent-workflow",
                ])

        for method, details in (
            ("Набір у Cowork", ('"Customize"', "`allright-com/agent-workflow`", "`agent-workflow-kit`")),
            ("Плагін із ZIP у Cowork", ("`version`", "`kit/.claude-plugin/plugin.json`", "завантаж")),
        ):
            with self.subTest(method=method):
                route = routes.get(method, "")
                self.assertNotIn("claude plugin", route)
                for fragment in ('"Plugins"', "app.md#15-cowork", "звір у своєму застосунку", "0.4.0", *details):
                    self.assertIn(fragment.lower(), route.lower())

        for method, new_files, action, manifest in (
            ("Копія `starter/` або ZIP репозиторію", "`.claude/skills/`", "заміни", "`.claude-plugin/plugin.json`"),
            ("Плагін із ZIP у Cowork", "`kit/skills/`", "візьми", "`kit/.claude-plugin/plugin.json`"),
        ):
            route = routes.get(method, "").lower()
            save, _, update = route.partition(". ")
            with self.subTest(method=method, check="save skill edits first"):
                self.assertNotIn("claude plugin", route)
                self.assertTrue(save.startswith("спершу збережи"), route)
                for skill in ("`verify-result`", "`work-journal`"):
                    self.assertIn(skill, save)
                self.assertIn("`skill.md`", save)
                self.assertIn(new_files, update)
                self.assertIn("`agent-workflow--v0.4.0`", update)
                self.assertRegex(update, rf"{action}.*перенеси")
            before_copy = update.split(new_files, 1)[0]
            with self.subTest(method=method, check="download from the tag list"):
                self.assertIn(f"]({TAGS_URL})", before_copy)
            with self.subTest(method=method, check="compare manifest version before copying"):
                self.assertRegex(before_copy, rf"`version`.*{re.escape(manifest)}[^`]*`0\.4\.0`")

    def test_readme_upgrade_reminder_covers_terminal_and_app_installs(self):
        lines = [line for line in read("README.md").splitlines() if "(docs/install.md#перехід-з-030)" in line]
        self.assertEqual(len(lines), 1)
        reminder = lines[0].lower()
        for fragment in ("збережи", "стан", "шляхи до доказів", "правки", "термінал", "cowork", "стартер", "zip"):
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, reminder)
