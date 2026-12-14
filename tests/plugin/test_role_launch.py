import json
import os
from pathlib import Path
from unittest import mock

from tests.plugin.helpers import IsolatedTestCase
from tests.plugin.test_commands import FakeClaude, call

from agent_workflow import launch
from agent_workflow.commands import spawn


class RoleLaunchTest(IsolatedTestCase):
    def setUp(self):
        super().setUp()
        claude = FakeClaude(self.tmp / "fakebin")
        self.addCleanup(claude.restore)
        self.topic = self.make_topic(task="report-3")
        self.settings = self.tmp / "settings.json"
        self._saved["CLAUDE_CONFIG_DIR"] = os.environ.get("CLAUDE_CONFIG_DIR")
        os.environ["CLAUDE_CONFIG_DIR"] = str(self.tmp)

    def save_options(self, **options):
        self.settings.write_text(json.dumps({
            "pluginConfigs": {"agent-workflow@agent-workflow": {"options": options}},
            "model": "haiku",
        }), encoding="utf-8")

    def plan(self, command, role, *args):
        argv = [command, role, "--dry-run"]
        if role != "manager" and "--resume" not in args:
            argv.extend(("--task", "report-3"))
        code, out, err = call(argv + list(args), cwd=self.topic)
        self.assertEqual(code, 0, err)
        return json.loads(out)

    def test_spawn_defaults_are_independent_of_personal_model(self):
        self.save_options()
        with mock.patch.dict(os.environ, {"ANTHROPIC_MODEL": "haiku"}):
            for role, model in (("executor", "opus"), ("researcher", "sonnet")):
                with self.subTest(role=role):
                    command = self.plan("spawn", role)["command"]
                    self.assertIn("--model", command)
                    self.assertEqual(command[command.index("--model") + 1], model)

    def test_start_uses_a_model_only_when_explicitly_configured(self):
        for role in ("manager", "executor", "researcher"):
            with self.subTest(role=role):
                self.assertNotIn("--model", self.plan("start", role)["command"])
        self.save_options(manager_model="opus", executor_model="haiku", researcher_model="opus")
        for role, model in (("manager", "opus"), ("executor", "haiku"), ("researcher", "opus")):
            with self.subTest(role=role):
                command = self.plan("start", role)["command"]
                self.assertEqual(command[-2:], ["--model", model])

    def test_role_launch_combines_model_permissions_and_attribution(self):
        self.save_options(manager_model="opus", executor_model="haiku", researcher_model="opus")
        for launcher, role, model, allowed in (
                ("start", "manager", "opus", "Bash(agent-workflow *)"),
                ("spawn", "executor", "haiku", "Edit"),
                ("spawn", "researcher", "opus", "WebSearch")):
            with self.subTest(launcher=launcher, role=role):
                command = self.plan(launcher, role)["command"]
                self.assertEqual(command[command.index("--model") + 1], model)
                settings_path = Path(command[command.index("--settings") + 1])
                self.assertEqual(settings_path.name, f"{role}.settings.json")
                settings = json.loads(settings_path.read_text(encoding="utf-8"))
                self.assertIn(allowed, settings["permissions"]["allow"])
                self.assertEqual(settings["env"]["CLAUDE_CODE_SUBAGENT_MODEL"], "sonnet")
                self.assertEqual(settings["attribution"], {
                    "commit": "Assisted-by: Claude Code", "pr": "", "sessionUrl": False,
                })

    def test_saved_option_environment_and_cli_model_precedence(self):
        self.save_options(executor_model="haiku")
        for entry in ("start", "spawn"):
            with self.subTest(entry=entry):
                self.assertIn("haiku", self.plan(entry, "executor")["command"])
                with mock.patch.dict(os.environ, {"CLAUDE_PLUGIN_OPTION_EXECUTOR_MODEL": "sonnet"}):
                    command = self.plan(entry, "executor")["command"]
                    self.assertEqual(command[command.index("--model") + 1], "sonnet")
                    command = self.plan(entry, "executor", "--model", "opus")["command"]
                    self.assertEqual(command[command.index("--model") + 1], "opus")
                    for passthrough in (("--model", "haiku"), ("--model=haiku",)):
                        command = self.plan(entry, "executor", "--model", "opus", "--", *passthrough)["command"]
                        offset = command.index("--model")
                        self.assertEqual(command[offset:offset + 2 + len(passthrough)],
                                         ["--model", "opus", *passthrough])

    def test_resume_applies_current_explicit_model_and_window(self):
        workdir = self.topic / "work" / "report-3"
        launch.write_record(launch.record("L1", "session-1", "executor", "report-3", self.topic, workdir, None,
                                          "interactive", launch.profile("executor"), workdir))
        self.save_options(executor_model="sonnet", autocompact_window=700000)
        plan = self.plan("start", "executor", "--resume", "session-1")
        self.assertEqual(plan["command"][1:3], ["--resume", "session-1"])
        self.assertEqual(plan["command"][-2:], ["--model", "sonnet"])
        self.assertEqual(plan["env"]["CLAUDE_CODE_AUTO_COMPACT_WINDOW"], "700000")

    def test_window_is_forwarded_only_for_a_valid_nonzero_option(self):
        window = "CLAUDE_CODE_AUTO_COMPACT_WINDOW"
        option = "CLAUDE_PLUGIN_OPTION_AUTOCOMPACT_WINDOW"
        self.save_options(autocompact_window=700000)
        for entry in ("start", "spawn"):
            with self.subTest(entry=entry), mock.patch.dict(os.environ, {window: "400000"}):
                self.assertEqual(self.plan(entry, "executor")["env"].get(window), "700000")
                for value in ("100000", "1000000"):
                    with mock.patch.dict(os.environ, {option: value}):
                        self.assertEqual(self.plan(entry, "executor")["env"].get(window), value)
                for value in ("0", "99999", "100000.5", "1000001", "wrong"):
                    with mock.patch.dict(os.environ, {option: value}):
                        self.assertNotIn(window, self.plan(entry, "executor")["env"])

    def test_exec_and_popen_receive_fresh_session_environment(self):
        variables = (
            "CLAUDECODE", "CLAUDE_CODE_CHILD_SESSION", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SESSION_ID",
            "CLAUDE_CODE_SESSION_KIND", "CLAUDE_CODE_SESSION_ATTENDED", "CLAUDE_CODE_SESSION_BEGAN_AS_COPY",
            "CLAUDE_CODE_SESSION_CREATED_AT_MS", "CLAUDE_CODE_SESSION_NAME", "CLAUDE_CODE_SESSION_ORIGIN",
            "CLAUDE_CODE_SESSION_OWNER", "CLAUDE_CODE_SESSION_ACCESS_TOKEN", "CLAUDE_CODE_SESSION_IDENTITY_TOKEN",
            "CLAUDE_CODE_MESSAGING_SOCKET", "CLAUDE_CODE_MESSAGING_TOKEN", "CLAUDE_CODE_REMOTE_SESSION_ID",
            "CLAUDE_CODE_REMOTE_SESSION_ORIGIN", "CLAUDE_CODE_REMOTE_SESSION_UUID", "CLAUDE_CODE_WORKER_EPOCH",
            "CLAUDE_CODE_RESUME_INTERRUPTED_TURN", "CLAUDE_CODE_USER_DELEGATED_SESSION", "CLAUDE_SESSION_ID",
            "CLAUDE_SESSION_SURFACE", "CLAUDE_SESSION_IDENTITY_TOKEN_FILE", "CLAUDE_SESSION_INGRESS_TOKEN_FILE",
            "CLAUDE_RUNNER_SESSION_ID", "CLAUDE_RUNNER_SESSION_UUID", "AW_ALLOW_EXAMPLE",
            "CLAUDE_CODE_EVEN_MORE_DANGEROUSLY_SKIP_PERMISSIONS", "CLAUDE_CHROME_PERMISSION_MODE",
        )
        parent = dict.fromkeys(variables, "parent-session")
        parent.update(AW_SESSION_ID="parent-launch", AW_PARENT_SESSION="grandparent",
                      CLAUDE_CODE_AUTO_COMPACT_WINDOW="400000", EXAMPLE_SETTING="kept")
        with mock.patch.dict(os.environ, parent), mock.patch.object(os, "execvpe") as exec_process, \
                mock.patch.object(spawn.subprocess, "Popen") as open_process:
            open_process.return_value.pid = 12345
            open_process.return_value.poll.return_value = 0
            self.assertEqual(call(["start", "manager"], cwd=self.topic)[0], 0)
            with mock.patch.dict(os.environ, {"CLAUDE_PLUGIN_OPTION_AUTOCOMPACT_WINDOW": "700000"}):
                self.assertEqual(call(["spawn", "executor", "--task", "report-3"], cwd=self.topic)[0], 0)
            self.assertEqual(os.environ["CLAUDE_CODE_SESSION_ID"], "parent-session")
        interactive = exec_process.call_args.args[2]
        headless = open_process.call_args.kwargs["env"]
        for env in (interactive, headless):
            with self.subTest(role=env["AW_ROLE"]):
                self.assertEqual(set(variables).intersection(env), set())
                self.assertEqual(env["AW_PARENT_SESSION"], "parent-session")
                self.assertNotIn(env["AW_SESSION_ID"], ("parent-session", "parent-launch"))
                self.assertEqual(env["EXAMPLE_SETTING"], "kept")
        self.assertNotIn("CLAUDE_CODE_AUTO_COMPACT_WINDOW", interactive)
        self.assertEqual(headless["CLAUDE_CODE_AUTO_COMPACT_WINDOW"], "700000")

    def test_doctor_reports_launch_models_with_sources_and_window(self):
        self.save_options(executor_model="haiku", autocompact_window=700000)
        _, out, _ = call(["doctor", "--json"], cwd=self.topic)
        result = json.loads(out)
        self.assertIn("role_launch", result)
        report = result["role_launch"]
        self.assertEqual(report["models"], {
            "manager": {"start": {"model": None, "source": "unset"}},
            "executor": {
                "start": {"model": "haiku", "source": "configured"},
                "spawn": {"model": "haiku", "source": "configured"},
            },
            "researcher": {
                "start": {"model": None, "source": "unset"},
                "spawn": {"model": "sonnet", "source": "default"},
            },
        })
        self.assertEqual(report["autocompact_window"], 700000)
        _, display, _ = call(["doctor"], cwd=self.topic)
        for fragment in ("haiku (параметр)", "sonnet (типове)", "(порожньо)", "700000 токенів"):
            self.assertIn(fragment, display)
