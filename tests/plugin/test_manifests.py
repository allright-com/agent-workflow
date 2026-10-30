import json
import re
import unittest

from tests.plugin.helpers import ROOT

from agent_workflow import config

COORDINATOR = "${CLAUDE_PLUGIN_ROOT}/lib/agent_workflow/hooks/coordinator.py"


def load(relative):
    return json.loads((ROOT / relative).read_text(encoding="utf-8"))


class ManifestTest(unittest.TestCase):
    def test_plugin_manifest(self):
        manifest = load(".claude-plugin/plugin.json")
        self.assertEqual(manifest["name"], "agent-workflow")
        self.assertRegex(manifest["version"], r"^\d+\.\d+\.\d+$")
        self.assertEqual(set(manifest["userConfig"]), set(config.DEFAULTS))
        for key, option in manifest["userConfig"].items():
            self.assertEqual(option["default"], config.DEFAULTS[key], key)
            if option["type"] == "number":
                self.assertEqual((option["min"], option["max"]), config.BOUNDS[key], key)

    def test_marketplace_points_at_repository_root(self):
        market = load(".claude-plugin/marketplace.json")
        self.assertEqual(market["name"], "agent-workflow")
        self.assertEqual([(p["name"], p["source"]) for p in market["plugins"]], [("agent-workflow", "./")])

    def test_compat_matches_manifest_version(self):
        self.assertEqual(load("compat.json")["plugin_version"], load(".claude-plugin/plugin.json")["version"])

    def test_every_event_goes_to_the_coordinator_in_exec_form(self):
        hooks = load("hooks/hooks.json")["hooks"]
        self.assertTrue({"SessionStart", "UserPromptSubmit", "PreToolUse", "Stop", "PreCompact"} <= set(hooks))
        for event, groups in hooks.items():
            commands = [hook for group in groups for hook in group["hooks"]]
            self.assertEqual(len(commands), 1, event)
            hook = commands[0]
            self.assertEqual(hook["command"], "python3")
            self.assertEqual(hook["args"], ["-I", COORDINATOR, event])
            if event == "PreToolUse":
                self.assertEqual(hook.get("onFailure"), "block")
            else:
                self.assertNotIn("onFailure", hook, event)

    def test_auto_memory_is_off_for_executor_and_researcher_only(self):
        for role in ("executor", "researcher"):
            self.assertEqual(load(f"roles/{role}.settings.json")["env"].get("CLAUDE_CODE_DISABLE_AUTO_MEMORY"), "1", role)
        self.assertNotIn("CLAUDE_CODE_DISABLE_AUTO_MEMORY", load("roles/manager.settings.json").get("env", {}))

    def test_changelog_names_current_version(self):
        version = load(".claude-plugin/plugin.json")["version"]
        self.assertRegex((ROOT / "CHANGELOG.md").read_text(encoding="utf-8"), rf"(?m)^## {re.escape(version)}\b")
