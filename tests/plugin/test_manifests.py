import json
import re
import unittest

from tests.plugin.helpers import IsolatedTestCase, ROOT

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
        self.assertIn(("agent-workflow", "./"), [(p["name"], p["source"]) for p in market["plugins"]])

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


class MinuteOptionsTest(IsolatedTestCase):
    def test_minute_parameters_reject_fractional_and_invalid_values(self):
        for key, default, maximum in (("turn_time_limit_min", 5, 240), ("away_summary_min", 60, 525600)):
            variable = "CLAUDE_PLUGIN_OPTION_" + key.upper()
            for raw in ("0.5", "1.9", "1.0000000000000000001", "-1", str(maximum + 1), "nan", "inf", "no"):
                with self.subTest(key=key, value=raw):
                    problems = []
                    self.assertEqual(config.load({variable: raw}, problems)[key], default)
                    self.assertEqual(problems, [f"{key}={raw!r}"])
            for raw in ("0", "1", "5", str(maximum)):
                with self.subTest(key=key, value=raw):
                    problems = []
                    self.assertEqual(config.load({variable: raw}, problems)[key], int(raw))
                    self.assertEqual(problems, [])

    def test_minute_parameters_reject_underscores_in_any_position(self):
        for key in config.MINUTE_OPTIONS:
            variable = config.ENV_PREFIX + key.upper()
            for raw in ("0_", "_0", "1_2", "__0__", " +0_ ", "1e0_", "2_.0"):
                with self.subTest(key=key, value=raw):
                    problems = []
                    self.assertEqual(config.load({variable: raw}, problems)[key], config.DEFAULTS[key])
                    self.assertEqual(problems, [f"{key}={raw!r}"])

    def test_minute_option_diagnostics_check_saved_values_and_explicit_overrides(self):
        settings = {"pluginConfigs": {config.PLUGIN_ID: {"options": {
            "turn_time_limit_min": 0.5, "away_summary_min": "1.9", "paste_min_chars": "unrelated",
        }}}}
        (self.tmp / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
        environment = {"CLAUDE_CONFIG_DIR": str(self.tmp)}
        self.assertEqual(config.minute_option_problems(environment),
                         ["turn_time_limit_min=0.5", "away_summary_min='1.9'"])
        environment.update(CLAUDE_PLUGIN_OPTION_TURN_TIME_LIMIT_MIN="0",
                           CLAUDE_PLUGIN_OPTION_AWAY_SUMMARY_MIN="broken")
        self.assertEqual(config.minute_option_problems(environment), ["away_summary_min='broken'"])
        environment["CLAUDE_PLUGIN_OPTION_AWAY_SUMMARY_MIN"] = "60"
        self.assertEqual(config.minute_option_problems(environment), [])
