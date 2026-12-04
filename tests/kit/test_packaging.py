import io
import json
import re
import sys
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from textwrap import dedent
from unittest.mock import patch

from lib.agent_workflow import cli

ROOT = Path(__file__).resolve().parents[2]
KIT = ROOT / "kit"
KIT_MANIFEST = KIT / ".claude-plugin" / "plugin.json"
MARKETPLACE = ROOT / ".claude-plugin" / "marketplace.json"
KIT_SKILLS = KIT / "skills"
STARTER_SKILLS = ROOT / "starter" / ".claude" / "skills"
SKILL_FIELD = re.compile(r"(?m)^([^\s:#]+)[ \t]*:[ \t]*([^\n]*)\n((?:[ \t]+[^\n]*\n)*)")


def load_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


class KitPackagingTest(unittest.TestCase):
    def test_kit_manifest(self):
        manifest = load_json(KIT_MANIFEST)
        self.assertEqual(manifest["name"], "agent-workflow-kit")
        self.assertEqual(manifest["version"], "0.3.0")
        self.assertTrue(manifest["description"].strip())
        self.assertNotIn("userConfig", manifest)

    def test_marketplace_sources(self):
        entries = load_json(MARKETPLACE)["plugins"]
        self.assertCountEqual(
            [(entry["name"], entry["source"]) for entry in entries],
            [("agent-workflow", "./"), ("agent-workflow-kit", "./kit")],
        )

    def test_zero_effective_hooks(self):
        for path in (KIT / "hooks", KIT / "bin"):
            self.assertFalse(path.exists() or path.is_symlink(), path.relative_to(ROOT))
        self.assertEqual(list(KIT.rglob("hooks.json")), [])
        self.assertNotIn("hooks", load_json(KIT_MANIFEST))
        entries = load_json(MARKETPLACE)["plugins"]
        kit_entry, = [entry for entry in entries if entry["name"] == "agent-workflow-kit"]
        self.assertNotIn("hooks", kit_entry)
        for skill in KIT_SKILLS.glob("*/SKILL.md"):
            self.assertNotRegex(self.frontmatter(skill), r"(?m)^(?:hooks|['\"]hooks['\"])[ \t]*:")

    def test_compatibility_format(self):
        compat = load_json(ROOT / "compat.json")
        self.assertEqual(compat["format"], 1)
        cli_platforms = compat["platforms"]
        self.assertEqual(set(cli_platforms), {"linux", "darwin"})
        for entry in cli_platforms.values():
            self.assertIsInstance(entry["tested"], bool)
        for surface in ("code", "cowork"):
            for package in ("kit", "starter"):
                platforms = compat["app_surfaces"][surface][package]
                self.assertEqual(set(platforms), {"win32", "darwin"})
                for entry in platforms.values():
                    self.assertIsInstance(entry["tested"], bool)

    def test_skill_frontmatter(self):
        if not KIT_SKILLS.exists():
            self.skipTest("Немає kit/skills, навички додаються окремо")
        skills = sorted(KIT_SKILLS.glob("*/SKILL.md"))
        self.assertEqual({skill.parent.name for skill in skills},
                         {"organize-work", "verify-result", "work-journal"})
        for skill in skills:
            with self.subTest(skill=skill.parent.name):
                header = self.frontmatter(skill)
                fields = SKILL_FIELD.findall(header)
                self.assertCountEqual([key for key, _, _ in fields], ["name", "description"])
                self.assertNotRegex(SKILL_FIELD.sub("", header), r"(?m)^[ \t]*[^\s#]")
                metadata = {key: self.skill_value(value, continuation) for key, value, continuation in fields}

                name = metadata["name"]
                self.assertLessEqual(len(name), 64)
                self.assertRegex(name, r"\A[a-z0-9]+(?:-[a-z0-9]+)*\Z")
                self.assertNotRegex(name, r"claude|anthropic")
                self.assertEqual(name, skill.parent.name)

                description = metadata["description"]
                self.assertTrue(description.strip(), "description порожній")
                self.assertLessEqual(len(description), 200, "description має містити щонайбільше 200 знаків")

    def skill_value(self, first_line, continuation):
        value = first_line.strip()
        if value.startswith(("|", ">")):
            return dedent(continuation).strip()
        lines = [value, *(line.strip() for line in continuation.splitlines())]
        value = " ".join(line for line in lines if line and not line.startswith("#"))
        if value.startswith('"'):
            decoded, end = json.JSONDecoder().raw_decode(value)
            self.assertRegex(value[end:], r"\A(?:[ \t]+#.*)?\Z")
            return decoded
        if value.startswith("'"):
            match = re.fullmatch(r"'((?:''|[^'])*)'(?:[ \t]+#.*)?", value)
            self.assertIsNotNone(match, "Незакритий рядок у заголовку навички")
            return match.group(1).replace("''", "'")
        value = re.split(r"(?:^|[ \t]+)#", value, maxsplit=1)[0].rstrip()
        self.assertNotIn(value.lower(), {"null", "~"})
        self.assertNotRegex(value, r"\A(?:\[|\{|&|\*|!)|:(?:[ \t]|\Z)")
        return value

    def frontmatter(self, skill):
        text = skill.read_text(encoding="utf-8-sig")
        match = re.match(r"\A---[ \t]*\n(.*?)^---[ \t]*(?:\n|\Z)", text, re.MULTILINE | re.DOTALL)
        self.assertIsNotNone(match, skill.relative_to(ROOT))
        return match.group(1)

    def test_starter_skill_copies(self):
        for directory in (KIT_SKILLS, STARTER_SKILLS):
            if not directory.exists():
                self.skipTest(f"Немає {directory.relative_to(ROOT).as_posix()}, навички додаються окремо")
        kit_files = {path.relative_to(KIT_SKILLS) for path in KIT_SKILLS.rglob("*") if path.is_file()}
        starter_files = {path.relative_to(STARTER_SKILLS) for path in STARTER_SKILLS.rglob("*") if path.is_file()}
        self.assertTrue(kit_files)
        self.assertEqual(starter_files, kit_files)
        for relative in sorted(kit_files):
            with self.subTest(file=relative):
                self.assertEqual((STARTER_SKILLS / relative).read_bytes(), (KIT_SKILLS / relative).read_bytes())

    def test_windows_cli_redirects_before_discovering_commands(self):
        output = io.StringIO()
        with patch.object(sys, "platform", "win32"), patch.object(cli, "discover") as discover:
            with redirect_stderr(output):
                status = cli.main(["doctor"])
        self.assertEqual(status, 2)
        discover.assert_not_called()
        message = output.getvalue()
        for part in ("Linux і macOS", "Windows", "agent-workflow-kit", "starter/", "docs/app.md"):
            self.assertIn(part, message)
