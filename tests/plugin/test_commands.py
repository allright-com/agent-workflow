import argparse
import io
import json
import os
import shutil
import stat
import subprocess
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from tests.plugin.helpers import IsolatedTestCase, ROOT

from agent_workflow import cli, launch
from agent_workflow.commands import doctor, setup, spawn, start


def call(argv, cwd=None):
    out, err = io.StringIO(), io.StringIO()
    previous = os.getcwd()
    if cwd:
        os.chdir(cwd)
    try:
        with redirect_stdout(out), redirect_stderr(err):
            try:
                code = cli.main(argv)
            except SystemExit as exit_:
                code = exit_.code
    finally:
        os.chdir(previous)
    return code, out.getvalue(), err.getvalue()


def added_dirs(command):
    return [command[index + 1] for index, arg in enumerate(command[:-1]) if arg == "--add-dir"]


class FakeClaude:
    """A `claude` on PATH that only reports its version, so start/spawn checks can run without Claude Code."""

    def __init__(self, directory: Path, version="2.1.314"):
        directory.mkdir(parents=True, exist_ok=True)
        self.path = directory / "claude"
        self.path.write_text(f"#!/bin/sh\necho '{version} (Claude Code)'\n", encoding="utf-8")
        self.path.chmod(0o755)
        self.saved = os.environ.get("PATH", "")
        os.environ["PATH"] = f"{directory}{os.pathsep}{self.saved}"

    def restore(self):
        os.environ["PATH"] = self.saved


class DispatcherTest(IsolatedTestCase):
    def test_commands_are_discovered(self):
        commands, failures = cli.discover()
        self.assertTrue({"start", "spawn", "doctor", "setup"} <= set(commands))
        self.assertEqual(failures, [])

    def test_broken_module_does_not_hide_others(self):
        package = self.tmp / "awfakecommands"
        package.mkdir()
        (package / "__init__.py").write_text("", encoding="utf-8")
        (package / "broken.py").write_text("raise RuntimeError('зламано')\n", encoding="utf-8")
        (package / "fine.py").write_text("NAME = 'fine'\nSUMMARY = 'x'\ndef configure(p):\n    pass\n"
                                         "def run(a):\n    return 0\n", encoding="utf-8")
        sys.path.insert(0, str(self.tmp))
        try:
            commands, failures = cli.discover(package, "awfakecommands")
        finally:
            sys.path.remove(str(self.tmp))
        self.assertEqual(list(commands), ["fine"])
        self.assertEqual([name for name, _ in failures], ["broken"])
        self.assertIn("зламано", failures[0][1])

    def test_usage_errors_exit_2_and_help_is_ukrainian(self):
        code, out, err = call([])
        self.assertEqual(code, 2)
        self.assertIn("використання:", out)
        code, _, err = call(["start"])
        self.assertEqual(code, 2)
        self.assertIn("manager, executor або researcher", err)
        code, _, err = call(["start", "boss"])
        self.assertEqual(code, 2)
        self.assertIn("невідоме значення", err)

    def test_version(self):
        code, out, _ = call(["--version"])
        self.assertEqual(code, 0)
        self.assertIn("agent-workflow 0.3.0", out)


class StartSpawnTest(IsolatedTestCase):
    def setUp(self):
        super().setUp()
        self.claude = FakeClaude(self.tmp / "fakebin")
        self.topic = self.make_topic(task="report-3")

    def tearDown(self):
        self.claude.restore()
        super().tearDown()

    def test_executor_plan_passes_role_files_env_and_first_message(self):
        code, out, err = call(["start", "executor", "--task", "report-3", "--dry-run"], cwd=self.topic)
        self.assertEqual(code, 0, err)
        plan = json.loads(out)
        command = plan["command"]
        self.assertIn("--append-system-prompt-file", command)
        self.assertEqual(command[command.index("--append-system-prompt-file") + 1], str(ROOT / "roles" / "executor.md"))
        self.assertEqual(command[command.index("--settings") + 1], str(ROOT / "roles" / "executor.settings.json"))
        self.assertEqual(added_dirs(command), [str(ROOT / name) for name in ("docs", "templates", "examples")]
                         + [str(self.topic)])
        self.assertTrue(command[1].startswith("Прочитай доручення"))
        self.assertEqual(plan["cwd"], str(self.topic / "work" / "report-3"))
        self.assertFalse((self.topic / "work").exists(), "a dry run must not create the workdir")
        env = plan["env"]
        self.assertEqual((env["AW_ROLE"], env["AW_TASK"]), ("executor", "report-3"))
        self.assertEqual(env["AW_SESSION_ID"], command[command.index("--session-id") + 1])
        self.assertTrue(env["AW_PROFILE"].startswith("executor@"))

    def test_task_rules(self):
        self.assertEqual(call(["start", "executor"], cwd=self.topic)[0], 2)
        self.assertEqual(call(["start", "executor", "--task", "nope-1"], cwd=self.topic)[0], 2)
        self.assertEqual(call(["start", "executor", "--task", "../x"], cwd=self.topic)[0], 2)
        self.assertEqual(call(["start", "manager", "--task", "report-3"], cwd=self.topic)[0], 2)
        code, out, _ = call(["start", "manager", "--dry-run"], cwd=self.topic / "records")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["cwd"], str(self.topic))
        self.assertEqual(added_dirs(json.loads(out)["command"]),
                         [str(ROOT / name) for name in ("docs", "templates", "examples")])

    def test_missing_topic_or_claude_is_environment(self):
        self.assertEqual(call(["start", "manager"], cwd=self.tmp)[0], 3)
        self.claude.restore()
        os.environ["PATH"] = str(self.tmp / "empty")
        self.assertEqual(call(["start", "manager"], cwd=self.topic)[0], 3)

    def test_resume_requires_same_role_and_profile(self):
        record = launch.record("L1", "s-1", "executor", "report-3", self.topic, self.topic / "work" / "report-3", None,
                               "interactive", launch.profile("executor"), self.topic / "work" / "report-3")
        launch.write_record(record)
        code, out, _ = call(["start", "executor", "--resume", "s-1", "--dry-run"], cwd=self.tmp)
        self.assertEqual(code, 0)
        self.assertIn("--resume", json.loads(out)["command"])
        self.assertEqual(call(["start", "researcher", "--resume", "s-1"])[0], 1)
        launch.write_record(dict(record, launch_id="L2", profile="executor@000000000000",
                                 started_at="2999-01-01T00:00:00Z"))
        code, _, err = call(["start", "executor", "--resume", "s-1"])
        self.assertEqual(code, 1)
        self.assertIn("інструкції чи дозволи ролі змінилися", err)
        self.assertEqual(call(["start", "executor", "--resume", "unknown"])[0], 2)

    def test_profile_changes_with_role_text(self):
        copy = self.tmp / "plugin"
        (copy / "roles").mkdir(parents=True)
        for name in ("executor.md", "executor.settings.json"):
            (copy / "roles" / name).write_bytes((ROOT / "roles" / name).read_bytes())
        before = launch.profile("executor", copy)
        self.assertEqual(before, launch.profile("executor"))
        with open(copy / "roles" / "executor.md", "a", encoding="utf-8") as stream:
            stream.write("\nНове правило.\n")
        self.assertNotEqual(before, launch.profile("executor", copy))

    def test_spawn_plan_is_headless_in_workdir(self):
        code, out, err = call(["spawn", "researcher", "--task", "report-3", "--dry-run"], cwd=self.topic)
        self.assertEqual(code, 0, err)
        plan = json.loads(out)
        self.assertEqual(plan["command"][1:3][0], "-p")
        self.assertIn("stream-json", plan["command"])
        self.assertEqual(plan["log"], str(self.topic / "work" / "report-3" /
                                          ("session-" + plan["env"]["AW_SESSION_ID"] + ".jsonl")))
        self.assertEqual(added_dirs(plan["command"]), [str(ROOT / name) for name in ("docs", "templates", "examples")]
                         + [str(self.topic)])
        self.assertEqual(call(["spawn", "manager", "--task", "report-3"], cwd=self.topic)[0], 2)

    def test_spawn_records_pid_and_refuses_a_second_live_session(self):
        code, out, err = call(["spawn", "executor", "--task", "report-3"], cwd=self.topic)
        self.assertEqual(code, 0, err)
        records = launch.records_for_task(self.topic, "report-3")
        self.assertEqual(records[0]["mode"], "headless")
        self.assertIsInstance(records[0]["pid"], int)
        self.assertIn(records[0]["session_id"], out)
        launch.write_record(dict(records[0], launch_id="L-live", pid=os.getpid()))
        self.assertEqual(call(["spawn", "executor", "--task", "report-3"], cwd=self.topic)[0], 1)

    def test_parent_session_comes_from_claude_code(self):
        os.environ["CLAUDE_CODE_SESSION_ID"] = "parent-1"
        try:
            code, out, _ = call(["spawn", "executor", "--task", "report-3", "--dry-run"], cwd=self.topic)
        finally:
            os.environ.pop("CLAUDE_CODE_SESSION_ID")
        self.assertEqual(json.loads(out)["env"]["AW_PARENT_SESSION"], "parent-1")


class SetupTest(IsolatedTestCase):
    def setUp(self):
        super().setUp()
        self.bin = self.tmp / "my bin"

    def test_install_is_idempotent_and_runs(self):
        code, out, _ = call(["setup", "--bin-dir", str(self.bin)])
        self.assertEqual(code, 0)
        target = self.bin / "agent-workflow"
        self.assertTrue(target.stat().st_mode & stat.S_IXUSR)
        first = target.read_text(encoding="utf-8")
        code, out, _ = call(["setup", "--bin-dir", str(self.bin)])
        self.assertIn("без змін", out)
        self.assertEqual(first, target.read_text(encoding="utf-8"))
        self.assertEqual(sorted(p.name for p in self.bin.iterdir()), ["agent-workflow", "aw"])
        env = dict(os.environ, AW_PLUGIN_ROOT="", HOME=str(self.tmp / "home with space"))
        result = subprocess.run([str(self.bin / "aw"), "--version"], capture_output=True, text=True, env=env)
        self.assertIn("agent-workflow 0.3.0", result.stdout)

    def test_launcher_prefers_installed_plugin_copy(self):
        installed = self.tmp / "cache" / "agent-workflow" / "0.3.0"
        (installed / "lib" / "agent_workflow").mkdir(parents=True)
        (installed / "lib" / "agent_workflow" / "cli.py").write_text("print('installed copy')\n", encoding="utf-8")
        config = self.tmp / "config"
        (config / "plugins").mkdir(parents=True)
        (config / "plugins" / "installed_plugins.json").write_text(json.dumps({"version": 2, "plugins": {
            "agent-workflow@agent-workflow": [{"scope": "user", "installPath": str(installed)}]}}), encoding="utf-8")
        call(["setup", "--bin-dir", str(self.bin)])
        env = dict(os.environ, CLAUDE_CONFIG_DIR=str(config))
        env.pop("AW_PLUGIN_ROOT", None)
        result = subprocess.run([str(self.bin / "agent-workflow")], capture_output=True, text=True, env=env)
        self.assertEqual(result.stdout.strip(), "installed copy")

    def test_foreign_aw_is_kept(self):
        self.bin.mkdir()
        (self.bin / "aw").write_text("#!/bin/sh\necho other\n", encoding="utf-8")
        code, out, _ = call(["setup", "--bin-dir", str(self.bin)])
        self.assertEqual(code, 0)
        self.assertIn("інша програма", out)
        self.assertEqual((self.bin / "aw").read_text(encoding="utf-8"), "#!/bin/sh\necho other\n")
        code, out, _ = call(["setup", "--bin-dir", str(self.bin), "--uninstall"])
        self.assertEqual(code, 0)
        self.assertTrue((self.bin / "aw").exists())
        self.assertFalse((self.bin / "agent-workflow").exists())
        self.assertIn("Теки тем", out)


    def test_foreign_agent_workflow_is_named_once_with_the_full_setup_command(self):
        self.bin.mkdir()
        (self.bin / "agent-workflow").write_text("#!/bin/sh\necho other\n", encoding="utf-8")
        code, out, _ = call(["setup", "--bin-dir", str(self.bin)])
        self.assertEqual(code, 1)
        first = out.splitlines()[0]
        self.assertIn(f"{self.bin / 'agent-workflow'} займає інша програма", first)
        self.assertIn(f"{setup.full_command()} setup --bin-dir <тека>", first)
        self.assertNotIn("agent-workflow: не встановлено", out)
        self.assertIn("aw: встановлено", out)


class DoctorTest(IsolatedTestCase):
    def test_compat_states(self):
        compat = {"claude_code": {"minimum": "2.1.312", "tested": ["2.1.314"]}}
        directory = self.tmp / "bin"
        for version, state in (("2.1.314", doctor.SUPPORTED), ("2.1.320", doctor.UNVERIFIED),
                               ("2.1.300", doctor.UNSUPPORTED)):
            fake = FakeClaude(directory, version)
            try:
                check, found = doctor.check_claude(str(fake.path), compat)
            finally:
                fake.restore()
            self.assertEqual((check.state, found), (state, version))

    def test_managed_hooks_only_policy(self):
        unrestricted = doctor.UNVERIFIED if doctor.sys.platform == "darwin" else doctor.SUPPORTED
        managed = self.tmp / "managed"
        managed.mkdir()
        user = self.tmp / "user.json"
        self.assertEqual(doctor.check_policy(managed, user)[0].state, unrestricted)
        (managed / "managed-settings.json").write_text(json.dumps({"allowManagedHooksOnly": True}), encoding="utf-8")
        self.assertEqual(doctor.check_policy(managed, user)[0].state, doctor.UNSUPPORTED)
        (managed / "managed-settings.d").mkdir()
        (managed / "managed-settings.d" / "10-plugins.json").write_text(
            json.dumps({"enabledPlugins": {doctor.PLUGIN_ID: True}}), encoding="utf-8")
        self.assertEqual(doctor.check_policy(managed, user)[0].state, unrestricted)
        user.write_text(json.dumps({"disableAllHooks": True}), encoding="utf-8")
        self.assertEqual(doctor.check_policy(managed, user)[0].state, doctor.UNSUPPORTED)
        user.write_text("{broken", encoding="utf-8")
        self.assertEqual(doctor.check_policy(managed, user)[0].state, doctor.UNVERIFIED)


    def test_launcher_advice_runs_this_copy_by_full_path(self):
        empty = self.tmp / "empty"
        empty.mkdir()
        with mock.patch.dict(os.environ, {"PATH": str(empty)}):
            checks = doctor.check_launchers()
        self.assertEqual(len(checks), 2)
        for check in checks:
            self.assertIn(f"встанови: {setup.full_command()} setup", check.detail)

    def test_disabled_hooks_advice_names_the_settings_file(self):
        managed = self.tmp / "managed"
        managed.mkdir()
        user = self.tmp / "user.json"
        user.write_text(json.dumps({"disableAllHooks": True}), encoding="utf-8")
        self.assertIn(f"прибери цей параметр з {user}", doctor.check_policy(managed, user)[0].detail)

    def test_hooks_line_names_both_versions_when_copies_differ(self):
        copy = self.tmp / "copy"
        (copy / "hooks").mkdir(parents=True)
        (copy / ".claude-plugin").mkdir()
        (copy / "hooks" / "hooks.json").write_text((ROOT / "hooks" / "hooks.json").read_text(encoding="utf-8"),
                                                   encoding="utf-8")
        (copy / ".claude-plugin" / "plugin.json").write_text(json.dumps({"version": "0.0.9"}), encoding="utf-8")
        shutil.copytree(ROOT / "lib", copy / "lib", ignore=shutil.ignore_patterns("__pycache__"))
        check = doctor.check_hooks([{"id": doctor.PLUGIN_ID, "enabled": True, "installPath": str(copy)}])
        self.assertEqual(check.state, doctor.UNVERIFIED)
        self.assertIn("версія команди 0.3.0, встановленого плагіна 0.0.9", check.detail)

    def test_plugin_states(self):
        self.assertEqual(doctor.check_plugin(None).state, doctor.UNVERIFIED)
        self.assertEqual(doctor.check_plugin([]).state, doctor.UNSUPPORTED)
        self.assertEqual(doctor.check_plugin([{"id": doctor.PLUGIN_ID, "enabled": False}]).state, doctor.UNSUPPORTED)
        listed = [{"id": doctor.PLUGIN_ID, "enabled": True, "version": "0.3.0", "scope": "user",
                   "installPath": str(ROOT)}]
        self.assertEqual(doctor.check_plugin(listed).state, doctor.SUPPORTED)
        self.assertEqual(doctor.check_hooks(listed).state, doctor.SUPPORTED)

    def test_without_live_the_live_check_stays_unverified(self):
        args = argparse.Namespace(live=False, model="haiku", plugin_dir=None, json=True)
        out = io.StringIO()
        with redirect_stdout(out):
            code = doctor.run(args)
        report = json.loads(out.getvalue())
        live = [check for check in report["checks"] if check["id"] == "live"][0]
        self.assertEqual(live["state"], doctor.UNVERIFIED)
        self.assertIn(code, (1, 2, 3))
        self.assertNotEqual(code, 0)

    def test_invalid_minute_options_are_reported_in_text_and_json(self):
        settings = self.tmp / "settings.json"
        settings.write_text(json.dumps({"pluginConfigs": {doctor.PLUGIN_ID: {
            "options": {"away_summary_min": -1, "turn_time_limit_min": 10}
        }}}), encoding="utf-8")
        environ = {"CLAUDE_CONFIG_DIR": str(self.tmp), "CLAUDE_PLUGIN_OPTION_TURN_TIME_LIMIT_MIN": "2.5"}
        args = argparse.Namespace(live=False, model="haiku", plugin_dir=None, json=True)
        report = io.StringIO()
        output = io.StringIO()
        with mock.patch.dict(os.environ, environ), mock.patch.object(doctor.shutil, "which", return_value=None):
            with redirect_stdout(report):
                doctor.run(args)
            args.json = False
            with redirect_stdout(output):
                doctor.run(args)
        detail = "Діють типові значення: turn_time_limit_min='2.5', away_summary_min=-1"
        self.assertIn({"id": "minute_options", "state": "unsupported", "detail": detail},
                      json.loads(report.getvalue())["checks"])
        self.assertIn(f"Параметри хвилин: {detail}", output.getvalue())

    def test_doctor_names_underscored_minute_options_from_both_sources(self):
        settings = {"pluginConfigs": {doctor.PLUGIN_ID: {"options": {
            "turn_time_limit_min": 10, "away_summary_min": "1_0",
        }}}}
        (self.tmp / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
        environ = {"CLAUDE_CONFIG_DIR": str(self.tmp), "CLAUDE_PLUGIN_OPTION_TURN_TIME_LIMIT_MIN": "_0"}
        with mock.patch.dict(os.environ, environ), mock.patch.object(doctor.shutil, "which", return_value=None):
            _, text, _ = call(["doctor"])
            _, report, _ = call(["doctor", "--json"])
        detail = "Діють типові значення: turn_time_limit_min='_0', away_summary_min='1_0'"
        self.assertIn(f"Параметри хвилин: {detail}", text)
        self.assertIn({"id": "minute_options", "state": "unsupported", "detail": detail},
                      json.loads(report)["checks"])
