from __future__ import annotations

import io
import json
import os
import shlex
import time
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from tests.registry.helpers import EXEC_A, EXEC_B, MANAGER, RegistryTestCase, ev, stop
from tests.registry.test_registry import alive, context, feed, role_env
from tests.plugin.test_transcript import launch, result, user_prompt

from agent_workflow import cli
from agent_workflow.commands import wait as wait_command
from agent_workflow.hooks import coordinator
from agent_workflow.hooks.handlers import manager_alarm
from agent_workflow.registry import process, watch


class WaitCommandTest(RegistryTestCase):
    def setUp(self):
        super().setUp()
        self.topic = self.make_topic("own topic")
        self.other_topic = self.make_topic("other topic")
        self.env = {key: value for key, value in role_env("manager", MANAGER, topic=self.topic).items()
                    if value is not None}
        self.now = time.time()
        for sid, parent, topic, pid in ((EXEC_A, MANAGER, self.topic, 4242),
                                        (EXEC_B, "other-manager", self.other_topic, 5050)):
            env = role_env("executor", sid, parent, "report-3", topic)
            feed(ev("SessionStart", session_id=sid, source="startup"), now=self.now - 2, pid=pid, **env)
            feed(ev("UserPromptSubmit", "p1", session_id=sid), now=self.now - 1, pid=pid, **env)

    def assert_alarm(self, command, covered, env=None, event=None):
        env = self.env if env is None else env
        event = event or stop("manager-turn", message="Перевірив записи.", session_id=MANAGER,
                              tasks=[{"id": "wait-task", "status": "running", "command": command}])
        output = io.StringIO()
        with mock.patch.dict(os.environ, env), mock.patch.object(process, "statuses", alive):
            direct = manager_alarm.handle(event, context(event, **env))
            coordinator.main(["coordinator.py", "Stop"], stdin=io.StringIO(json.dumps(event)), stdout=output)
        combined = json.loads(output.getvalue()) if output.getvalue() else None
        self.assertEqual(direct is None, covered, command)
        self.assertEqual(combined is None, covered, command)
        if not covered:
            self.assertIn("agent-workflow wait --children", combined["hookSpecificOutput"]["additionalContext"])

    def assert_cli_coverage(self, arguments, covered, overrides=None, base=None):
        env = dict(os.environ, **(self.env if base is None else base))
        for key, value in (overrides or {}).items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = value
        elapsed = [0.0]

        def sleep(seconds):
            elapsed[0] += seconds

        output, errors = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(process, "statuses", alive), \
                mock.patch.object(wait_command.time, "time", lambda: self.now + elapsed[0]), \
                mock.patch.object(wait_command.time, "monotonic", lambda: elapsed[0]), \
                mock.patch.object(wait_command.time, "sleep", sleep), \
                redirect_stdout(output), redirect_stderr(errors):
            code = cli.main(["wait", "--timeout", "0.001", *arguments, "--json"])
        data = json.loads(output.getvalue()) if output.getvalue() else {}
        watched = [row["session_id"] for key in ("pending", "events") for row in data.get(key, [])]
        self.assertEqual(EXEC_A in watched, covered, (arguments, errors.getvalue()))
        if covered:
            self.assertEqual((code, data["result"]), (0, "timeout"))

    def test_n07_wrappers_and_repeated_json_do_not_request_another_wait(self):
        for command in ("command aw wait --children", "env aw wait --children",
                        "env AW_PROFILE=audit aw wait --children", "aw wait --children --json --json",
                        "command -- env AW_PROFILE=audit aw wait --children"):
            with self.subTest(command=command):
                self.assert_cli_coverage(["--children", "--json", "--json"], True)
                self.assert_alarm(command, True)

    def test_repeated_options_follow_the_cli_final_value(self):
        own, other = shlex.quote(str(self.topic)), shlex.quote(str(self.other_topic))
        for arguments, covered in ((f"--session {EXEC_B} --session {EXEC_A}", True),
                                   (f"--session {EXEC_A} --session {EXEC_B}", False),
                                   ("--children --children", True),
                                   ("--task report-9 --task report-3", True),
                                   (f"--task report-3 --topic {other} --topic {own}", True),
                                   (f"--task report-3 --topic {own} --topic {other}", False),
                                   ("--children --timeout 0 --timeout 0.001", True),
                                   ("--children --timeout 0.001 --timeout 0", False),
                                   ("--child --js", True)):
            with self.subTest(arguments=arguments):
                self.assert_cli_coverage(shlex.split(arguments), covered)
                self.assert_alarm("aw wait " + arguments, covered)

    def test_environment_session_overrides_follow_the_cli_caller(self):
        for overrides, arguments, covered in (
                ({"CLAUDE_CODE_SESSION_ID": "other-manager"}, ["--children"], False),
                ({"AW_SESSION_ID": "other-manager"}, ["--children"], False),
                ({"AW_SESSION_ID": "other-manager", "CLAUDE_CODE_SESSION_ID": MANAGER}, ["--children"], True),
                ({"AW_SESSION_ID": MANAGER, "CLAUDE_CODE_SESSION_ID": "other-manager"}, ["--children"], False),
                ({"CLAUDE_CODE_SESSION_ID": "other-manager"}, ["--session", EXEC_A], True)):
            assignments = " ".join(key + "=" + shlex.quote(value) for key, value in overrides.items())
            command = "env " + assignments + " aw wait " + shlex.join(arguments)
            with self.subTest(command=command):
                self.assert_cli_coverage(arguments, covered, overrides)
                self.assert_alarm(command, covered)
        inherited = dict(self.env, CLAUDE_CODE_SESSION_ID=MANAGER)
        self.assert_cli_coverage(["--children"], True, {"AW_SESSION_ID": "other-manager"}, inherited)
        self.assert_alarm("env AW_SESSION_ID=other-manager aw wait --children", True, env=inherited)

    def test_environment_topic_overrides_follow_cli_task_selection(self):
        for topic, arguments, covered in ((self.topic, ["--task", "report-3"], True),
                                           (self.other_topic, ["--task", "report-3"], False),
                                           (self.other_topic, ["--task", "report-3", "--topic", str(self.topic)], True)):
            command = "env AW_TOPIC=" + shlex.quote(str(topic)) + " aw wait " + shlex.join(arguments)
            with self.subTest(command=command):
                self.assert_cli_coverage(arguments, covered, {"AW_TOPIC": str(topic)})
                self.assert_alarm(command, covered)

    def test_environment_cannot_redirect_wait_to_another_registry(self):
        current = os.environ["AW_STATE_DIR"]
        for overrides, covered in (({"AW_STATE_DIR": current}, True),
                                   ({"AW_STATE_DIR": str(self.tmp / "other-state")}, False),
                                   ({"HOME": str(self.tmp / "another-home")}, True),
                                   ({"HOME": str(self.tmp / "another-home"), "AW_STATE_DIR": "", "XDG_STATE_HOME": ""}, False)):
            command = "env " + " ".join(key + "=" + shlex.quote(value) for key, value in overrides.items())
            command += " aw wait --children"
            with self.subTest(command=command):
                self.assert_cli_coverage(["--children"], covered, overrides)
                self.assert_alarm(command, covered)
        self.assert_alarm("env -i aw wait --children", False)
        self.assert_alarm("env -u AW_SESSION_ID aw wait --children", False)
        self.assert_alarm("env -i AW_STATE_DIR=" + shlex.quote(current) + " AW_SESSION_ID=" + MANAGER
                          + " aw wait --children", True)

    def test_echo_foreign_wait_and_compound_commands_keep_the_alarm(self):
        for command in ("wait", "command wait", "command -v aw wait --children", "env echo aw wait --children",
                        "env command aw wait --children",
                        "env -u AW_SESSION_ID=other aw wait --children", "env --unset= aw wait --children",
                        "echo aw wait; sleep 600", "aw wait --children; sleep 600",
                        "env CLAUDE_CODE_SESSION_ID=other-manager aw wait --children", "aw wait --session " + EXEC_B):
            with self.subTest(command=command):
                self.assert_alarm(command, False)
        self.assert_alarm("aw wait --children", True)

    def test_invalid_wait_forms_are_rejected_without_parser_output(self):
        for arguments in ("--children --session " + EXEC_A, "--unknown", "--json=yes", "--timeout nan",
                          "--timeout inf", "--timeout -1", "--session", "--task invalid", "--help"):
            with self.subTest(arguments=arguments):
                output, errors = io.StringIO(), io.StringIO()
                with redirect_stdout(output), redirect_stderr(errors):
                    self.assert_alarm("env aw wait " + arguments, False)
                self.assertEqual((output.getvalue(), errors.getvalue()), ("", ""))

    def test_queued_wrapped_wait_keeps_its_session_scope(self):
        for index, command in enumerate(("command aw wait --children",
                                          "env CLAUDE_CODE_SESSION_ID=other-manager aw wait --children")):
            path = self.tmp / ("queued-" + str(index) + ".jsonl")
            entries = [user_prompt("Підготуй звіт", "human"), launch("wait", command, "wait"),
                       result("wait", "wait-task", "human")]
            path.write_text("\n".join(json.dumps(entry) for entry in entries) + "\n", encoding="utf-8")
            event = stop("manager-turn", message="Перевірив записи.", session_id=MANAGER, tasks=[], transcript_path=str(path))
            with self.subTest(command=command):
                self.assert_alarm(command, index == 0, event=event)
