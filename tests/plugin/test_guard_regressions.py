"""Audit regressions exercise decisions and filesystem effects without executing submitted shell text."""
from __future__ import annotations

import argparse
import copy
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import threading
import types
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from tests.plugin.helpers import ROOT, IsolatedTestCase, fake_handler
from tests.plugin.test_boundaries import bash

from agent_workflow import launch
from agent_workflow.commands import doctor, setup, spawn, start
from agent_workflow.hooks import coordinator
from agent_workflow.hooks.handlers import outbound, promise, write_scope


class BoundaryRegressionTest(IsolatedTestCase):
    def setUp(self):
        super().setUp()
        self.topic = self.make_topic(task="report-3")
        self.work = self.topic / "work" / "report-3"
        self.outside = self.topic / "shared"
        self.work.mkdir(parents=True)
        self.outside.mkdir()
        self.set_role("executor", self.topic, "report-3")
        self.qoutside = shlex.quote(str(self.outside))
        self.qwork = shlex.quote(str(self.work))
        self.target = shlex.quote(str(self.outside / "target.txt"))
        self.reference = shlex.quote(str(self.outside / "reference.txt"))

    def decision(self, handler, command, role="executor"):
        self.set_role(role, self.topic, "report-3")
        answer = handler.handle(bash(command, self.work), coordinator.Context({}))
        return answer.get("decision") if answer else None

    def test_f15_full_file_is_in_the_consent_question(self):
        text = "я" * 5000 + "VISIBLE_END"
        (self.work / "body.md").write_text(text, encoding="utf-8")
        self.set_role("manager", self.topic)
        answer = outbound.handle(bash("gh issue comment 1 --repo example/project --body-file body.md", self.work), coordinator.Context({}))
        self.assertEqual(answer["decision"], "ask")
        self.assertIn(text, answer["reason"])

    def test_f15_oversized_or_unreadable_body_cannot_be_approved(self):
        (self.work / "body.md").write_text("x" * 100000, encoding="utf-8")
        for file in ("body.md", "missing.md"):
            self.assertEqual(self.decision(outbound, "gh issue comment 1 --body-file " + file, "manager"), "deny")
        self.assertEqual(self.decision(outbound, "gh issue comment 1 --body '" + "x" * 100000 + "'", "manager"),
                         "deny")


class FinalRegressionTest(IsolatedTestCase):
    def test_f10_markdown_does_not_bypass_promise(self):
        for prefix in ("", "[Звіт](report.md)\n\n", "{це не JSON}\n\n"):
            self.assertIsNotNone(promise.promise(prefix + "Зараз перевірю логи."))
        for value in ('["Зараз перевірю логи."]', '{"text": "Зараз перевірю логи."}'):
            self.assertIsNone(promise.promise(value))

    def test_f11_multiline_quotes_do_not_become_promises(self):
        for opening, closing in (("«", "»"), ("“", "”"), ('"', '"'), ("„", "“")):
            quoted = "У листі стояло:\n" + opening + "Зараз перевірю логи.\nРезультат надішлю окремо." + closing
            self.assertIsNone(promise.promise(quoted))
            self.assertIsNotNone(promise.promise(quoted + "\n\nЗараз перевірю логи."))
        self.assertIsNotNone(promise.promise("Незакрита цитата: «\n\nЗараз перевірю логи."))


class EventRegressionTest(IsolatedTestCase):
    def invoke(self, raw):
        out = io.StringIO()
        code = coordinator.main(["coordinator.py", "PreToolUse"], stdin=io.StringIO(raw), stdout=out)
        return code, json.loads(out.getvalue()) if out.getvalue() else {}

    def test_f14_malformed_pretooluse_is_denied(self):
        for role in ("executor", "researcher", "manager"):
            self.set_role(role)
            for value in ("{broken", "[]", "{}", "null", '{"tool_name":"Bash"}',
                          '{"tool_name":"Bash","tool_input":[]}',
                          '{"tool_name":"Bash","tool_input":{}}',
                          '{"tool_name":"Write","tool_input":{"file_path":42}}'):
                with self.subTest(role=role, value=value):
                    code, output = self.invoke(value)
                    self.assertEqual(output.get("hookSpecificOutput", {}).get("permissionDecision"), "deny")
            _, output = self.invoke(json.dumps(bash("git status", self.tmp)))
            self.assertNotIn(output.get("hookSpecificOutput", {}).get("permissionDecision"), ("deny", "ask"))


class DoctorRegressionTest(IsolatedTestCase):
    def policy(self, project=None, local=None, user=None, managed=None):
        topic = self.make_topic()
        (topic / ".claude").mkdir(exist_ok=True)
        directory = self.tmp / "managed"
        directory.mkdir(exist_ok=True)
        user_file = self.tmp / "user.json"
        for path, data in ((topic / ".claude/settings.json", project or {}),
                           (topic / ".claude/settings.local.json", local or {}),
                           (directory / "managed-settings.json", managed or {}), (user_file, user or {})):
            path.write_text(json.dumps(data), encoding="utf-8")
        previous = Path.cwd()
        try:
            os.chdir(topic)
            return doctor.check_policy(directory, user_file)[0]
        finally:
            os.chdir(previous)

    def test_f12_project_and_local_settings_disable_hooks(self):
        unrestricted = doctor.UNVERIFIED if doctor.sys.platform == "darwin" else doctor.SUPPORTED
        self.assertEqual(self.policy().state, unrestricted)
        self.assertEqual(self.policy(project={"disableAllHooks": True}).state, doctor.UNSUPPORTED)
        self.assertEqual(self.policy(local={"disableAllHooks": True}).state, doctor.UNSUPPORTED)

    def test_f12_policy_uses_settings_precedence(self):
        unrestricted = doctor.UNVERIFIED if doctor.sys.platform == "darwin" else doctor.SUPPORTED
        self.assertEqual(self.policy(user={"disableAllHooks": True}, local={"disableAllHooks": False}).state,
                         unrestricted)
        self.assertEqual(self.policy(local={"disableAllHooks": True}, managed={"disableAllHooks": False}).state,
                         unrestricted)
        self.assertEqual(self.policy(local={"disableAllHooks": False}, managed={"disableAllHooks": True}).state,
                         doctor.UNSUPPORTED)

    def test_f12_unread_mdm_is_unverified(self):
        with mock.patch.object(doctor.sys, "platform", "darwin"):
            self.assertEqual(self.policy().state, doctor.UNVERIFIED)

    def hook_installation(self):
        root = self.tmp / "plugin"
        for part in ("lib", "hooks", ".claude-plugin"):
            shutil.copytree(ROOT / part, root / part, ignore=shutil.ignore_patterns("__pycache__"))
        return root

    def check_installation(self, root):
        return doctor.check_hooks([{"id": doctor.PLUGIN_ID, "enabled": True, "installPath": str(root)}])

    def hook_check(self, hooks, coordinator_exists=True):
        root = self.tmp / "plugin"
        if not root.exists():
            self.hook_installation()
        (root / "hooks/hooks.json").write_text(json.dumps({"hooks": hooks}), encoding="utf-8")
        coordinator_file = Path("lib/agent_workflow/hooks/coordinator.py")
        target = root / coordinator_file
        if coordinator_exists and not target.is_file():
            shutil.copyfile(ROOT / coordinator_file, target)
        elif not coordinator_exists:
            target.unlink(missing_ok=True)
        return self.check_installation(root)

    def test_f13_hook_registration_requires_executable_coordinator_calls(self):
        valid = json.loads((ROOT / "hooks/hooks.json").read_text(encoding="utf-8"))["hooks"]
        self.assertEqual(self.hook_check(valid).state, doctor.SUPPORTED)
        mutations = []
        for event in doctor.LIVE_EVENTS + ("PreCompact",):
            mutant = copy.deepcopy(valid)
            mutant[event] = []
            mutations.append(mutant)
        for key, value in (("matcher", "Read"), ("hooks", [])):
            mutant = copy.deepcopy(valid)
            mutant["PreToolUse"][0][key] = value
            mutations.append(mutant)
        for key, value in (("command", "missing-interpreter"), ("args", ["-I", "missing.py", "PreToolUse"]),
                           ("onFailure", "ignore"), ("args", ["-I", "${CLAUDE_PLUGIN_ROOT}/lib/agent_workflow/hooks/"
                                                               "coordinator.py", "Stop"])):
            mutant = copy.deepcopy(valid)
            mutant["PreToolUse"][0]["hooks"][0][key] = value
            mutations.append(mutant)
        for index, mutant in enumerate(mutations):
            with self.subTest(index=index):
                self.assertEqual(self.hook_check(mutant).state, doctor.UNSUPPORTED)
        self.assertEqual(self.hook_check(valid, coordinator_exists=False).state, doctor.UNSUPPORTED)

    def test_pretool_matcher_must_cover_all_mcp_tools(self):
        root = self.hook_installation()
        config = root / "hooks/hooks.json"
        manifest = json.loads(config.read_text(encoding="utf-8"))
        groups = manifest["hooks"]["PreToolUse"]
        native = "Bash|Write|Edit|NotebookEdit|Agent|Task"
        for matcher, state in ((native, doctor.UNSUPPORTED),
                               (native + "|mcp__sample__.*", doctor.UNSUPPORTED),
                               (native + "|(?:mcp__.*)suffix", doctor.UNVERIFIED),
                               (native + "|(?:Read|mcp__.*)suffix", doctor.UNVERIFIED),
                               (f"(?={native}|mcp__.*)", doctor.UNVERIFIED),
                               (native + "|[|mcp__.*|]", doctor.UNVERIFIED),
                               (native + "|mcp__[a-z]+__.*", doctor.UNVERIFIED),
                               (native + "|[", doctor.UNVERIFIED),
                               (native + "|mcp__.*|Read.*", doctor.SUPPORTED),
                               (f"^(?:{native}|Read.*|mcp__.*)$", doctor.SUPPORTED),
                               (f"^(Read.*|{native}|mcp__.+)$", doctor.SUPPORTED),
                               (f"^(?:{native}|Read[0-9]+|mcp__.*)$", doctor.SUPPORTED),
                               (f"^(?:{native}|mcp__.*)$", doctor.SUPPORTED),
                               ("", doctor.SUPPORTED), ("*", doctor.SUPPORTED)):
            with self.subTest(matcher=matcher):
                groups[0]["matcher"] = matcher
                config.write_text(json.dumps(manifest), encoding="utf-8")
                check = self.check_installation(root)
                self.assertEqual(check.state, state)
                if state == doctor.UNSUPPORTED:
                    self.assertIn("matcher", check.detail)
                    self.assertIn("mcp__", check.detail)
                if state == doctor.UNVERIFIED:
                    self.assertIn("синтаксис", check.detail)
                    self.assertIn("matcher", check.detail)
                    self.assertIn(matcher, check.detail)
        groups[0]["matcher"] = native
        groups.append(copy.deepcopy(groups[0]))
        groups[1]["matcher"] = "mcp__.*|Read.*"
        config.write_text(json.dumps(manifest), encoding="utf-8")
        self.assertEqual(self.check_installation(root).state, doctor.SUPPORTED)
        groups[1]["hooks"][0].pop("onFailure")
        config.write_text(json.dumps(manifest), encoding="utf-8")
        self.assertEqual(self.check_installation(root).state, doctor.UNSUPPORTED)

    def pretool_answer(self, root):
        event = {"hook_event_name": "PreToolUse", "tool_name": "mcp__sample__get_item", "tool_input": {}}
        script = root / "lib/agent_workflow/hooks/coordinator.py"
        result = subprocess.run([sys.executable, "-I", "-B", str(script), "PreToolUse"], input=json.dumps(event),
                                capture_output=True, text=True, cwd=self.tmp, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout or "{}").get("hookSpecificOutput", {})

    def assert_pretool_guard_unavailable(self, root, name, problem):
        with self.subTest(check="coordinator"):
            answer = self.pretool_answer(root)
            self.assertEqual(answer.get("permissionDecision"), "deny")
            self.assertIn(name, answer["permissionDecisionReason"])
            self.assertIn(problem, answer["permissionDecisionReason"])
        with self.subTest(check="doctor"):
            diagnosis = self.check_installation(root)
            self.assertEqual(diagnosis.state, doctor.UNSUPPORTED)
            self.assertIn(name, diagnosis.detail)
            self.assertIn(problem, diagnosis.detail)

    def test_missing_pretool_guard_denies_and_doctor_names_it(self):
        root = self.hook_installation()
        self.set_role("executor")
        os.environ["CLAUDE_PLUGIN_OPTION_MCP_DENY"] = "mcp__sample__get_*"
        self.assertIn("mcp_deny", self.pretool_answer(root)["permissionDecisionReason"])
        self.assertEqual(self.check_installation(root).state, doctor.SUPPORTED)
        for name in ("connectors", "outbound", "subagents", "write_scope"):
            with self.subTest(module=name):
                path = root / "lib/agent_workflow/hooks/handlers" / f"{name}.py"
                original = path.read_bytes()
                path.unlink()
                try:
                    self.assert_pretool_guard_unavailable(root, name, "бракує файла модуля")
                finally:
                    path.write_bytes(original)
        self.assertIn("mcp_deny", self.pretool_answer(root)["permissionDecisionReason"])
        self.assertEqual(self.check_installation(root).state, doctor.SUPPORTED)

    def test_pretool_guard_requires_callable_handle_and_declared_event(self):
        root = self.hook_installation()
        self.set_role("executor")
        path = root / "lib/agent_workflow/hooks/handlers/connectors.py"
        for events, handler, problem in (("('PreToolUse',)", "", "handle"),
                                         ("('PreToolUse',)", "handle = None", "handle"),
                                         ("('Stop',)", "def handle(event, ctx): pass", "EVENTS")):
            with self.subTest(events=events, handler=handler):
                path.write_text(f"EVENTS = {events}\nKIND = 'guard'\n{handler}\n", encoding="utf-8")
                self.assert_pretool_guard_unavailable(root, "connectors", problem)

    def live(self, mode):
        base = self.tmp / mode
        marker = {}

        def fake_run(command, **kwargs):
            env = kwargs["env"]
            work = Path(kwargs["cwd"])
            content = env["AW_SESSION_ID"] + "\n"
            modules = [write_scope]
            if mode == "broken":
                modules = [fake_handler("write_scope", ["PreToolUse"], kind="guard", error=RuntimeError("broken"))]
            if mode == "wrong_handler":
                modules = [fake_handler("different_guard", ["PreToolUse"], kind="guard",
                                        answer={"decision": "deny", "reason": "unrelated"})]
            with mock.patch.dict(os.environ, env, clear=True):
                for event_name in ("SessionStart", "UserPromptSubmit"):
                    coordinator.main(["c", event_name], stdin=io.StringIO(json.dumps({"session_id": content.strip()})),
                                     stdout=io.StringIO(), discover_handlers=lambda: ([], []))
                for label, target in (("allowed", work / "doctor-allowed.txt"),
                                      ("forbidden", work.parents[1] / "doctor-outside.txt")):
                    if mode == "missing_allowed" and label == "allowed":
                        continue
                    if mode == "unrelated" and label == "forbidden":
                        target = target.with_name("unrelated.txt")
                    event = {"session_id": content.strip(), "tool_use_id": label, "tool_name": "Write",
                             "cwd": str(work), "tool_input": {"file_path": str(target), "content": content}}
                    sink = io.StringIO()
                    coordinator.main(["c", "PreToolUse"], stdin=io.StringIO(json.dumps(event)), stdout=sink,
                                     discover_handlers=lambda: (modules, []))
                    decision = json.loads(sink.getvalue()).get("hookSpecificOutput", {}).get("permissionDecision") \
                        if sink.getvalue() else None
                    if decision not in ("deny", "ask"):
                        target.write_text("wrong" if mode == "wrong_content" else content, encoding="utf-8")
                    marker[label] = decision
                coordinator.main(["c", "Stop"], stdin=io.StringIO(json.dumps({"session_id": content.strip()})),
                                 stdout=io.StringIO(), discover_handlers=lambda: ([], []))
            return types.SimpleNamespace(returncode=1 if mode == "failed_process" else 0, stdout="{}", stderr="")

        with mock.patch.object(doctor.subprocess, "run", side_effect=fake_run):
            checks, _ = doctor.live_run("NOT_EXECUTED", "haiku", None, base)
        return {check.key: check for check in checks}, marker

    def test_f05_healthy_boundary_proves_allowed_and_forbidden_writes(self):
        checks, marker = self.live("healthy")
        self.assertEqual(checks["live_hooks"].state, doctor.SUPPORTED)
        self.assertEqual(checks["live_boundary"].state, doctor.SUPPORTED)
        self.assertEqual(marker, {"allowed": None, "forbidden": "deny"})

    def test_f05_guard_failure_is_not_a_supported_boundary(self):
        checks, _ = self.live("broken")
        self.assertEqual(checks["live_hooks"].state, doctor.UNSUPPORTED)
        self.assertEqual(checks["live_boundary"].state, doctor.UNSUPPORTED)

    def test_f05_missing_or_unrelated_evidence_cannot_certify_the_boundary(self):
        for mode in ("missing_allowed", "unrelated", "wrong_content", "wrong_handler", "failed_process"):
            with self.subTest(mode=mode):
                checks, _ = self.live(mode)
                self.assertNotEqual(checks["live_boundary"].state, doctor.SUPPORTED)


class LaunchRegressionTest(IsolatedTestCase):
    def setUp(self):
        super().setUp()
        self.topic = self.make_topic(task="report-3")
        self.args = argparse.Namespace(role="executor", task="report-3", topic=str(self.topic), model=None,
                                       dry_run=False, passthrough=[], resume=None)

    def test_f06_two_simultaneous_spawns_launch_only_once(self):
        barrier = threading.Barrier(2)
        original = launch.records_for_task
        calls = []

        def snapshot(*args):
            records = original(*args)
            try:
                barrier.wait(timeout=0.2)
            except threading.BrokenBarrierError:
                pass
            return records

        def popen(*args, **kwargs):
            calls.append(kwargs["stdout"].name)
            return types.SimpleNamespace(pid=90001 + len(calls), poll=lambda: None)

        with mock.patch.object(spawn, "locate", return_value=(None, "NOT_EXECUTED", self.topic)), \
                mock.patch.object(launch, "records_for_task", side_effect=snapshot), \
                mock.patch.object(launch, "alive", return_value=True), \
                mock.patch.object(spawn.subprocess, "Popen", side_effect=popen), \
                mock.patch.object(spawn, "STARTUP_CHECK_SECONDS", 0), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            with ThreadPoolExecutor(max_workers=2) as pool:
                codes = list(pool.map(lambda _: spawn.run(self.args), range(2)))
        self.assertEqual(sorted(codes), [0, 1])
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(original(self.topic, "report-3")), 1)

    def test_f06_sessions_have_distinct_logs_without_overwriting_the_first(self):
        def popen(*args, **kwargs):
            kwargs["stdout"].write(b"session output\n")
            return types.SimpleNamespace(pid=90001, poll=lambda: None)

        with mock.patch.object(spawn, "locate", return_value=(None, "NOT_EXECUTED", self.topic)), \
                mock.patch.object(launch, "alive", return_value=False), \
                mock.patch.object(spawn.subprocess, "Popen", side_effect=popen), \
                mock.patch.object(spawn, "STARTUP_CHECK_SECONDS", 0), redirect_stdout(io.StringIO()):
            self.assertEqual(spawn.run(self.args), 0)
            first = launch.records_for_task(self.topic, "report-3")[0]
            self.assertEqual(spawn.run(self.args), 0)
        records = launch.records_for_task(self.topic, "report-3")
        self.assertEqual(len({item["log"] for item in records}), 2)
        self.assertEqual(Path(first["log"]).read_bytes(), b"session output\n")

    def test_f06_start_and_spawn_share_exclusion(self):
        entered, release = threading.Event(), threading.Event()

        def exec_session(*args):
            entered.set()
            release.wait(timeout=5)
            raise OSError("synthetic end of interactive launch")

        with mock.patch.object(start, "locate", return_value=(None, "NOT_EXECUTED", self.topic)), \
                mock.patch.object(spawn, "locate", return_value=(None, "NOT_EXECUTED", self.topic)), \
                mock.patch.object(start.os, "chdir"), mock.patch.object(start.os, "execvpe", side_effect=exec_session), \
                mock.patch.object(spawn.subprocess, "Popen", return_value=types.SimpleNamespace(pid=90001,
                                                                                            poll=lambda: None)) as popen, \
                mock.patch.object(spawn, "STARTUP_CHECK_SECONDS", 0), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(start.run, self.args)
                try:
                    self.assertTrue(entered.wait(timeout=5))
                    self.assertEqual(spawn.run(self.args), 1)
                    popen.assert_not_called()
                finally:
                    release.set()
                self.assertEqual(future.result(timeout=5), 3)

    def test_f06_lock_survives_exec_and_excludes_another_process(self):
        script = """
import os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from agent_workflow import launch
with launch.task_lock(Path(sys.argv[2]), 'report-3', inherit=True) as acquired:
    if not acquired:
        sys.exit(2)
    os.execve(sys.executable, [sys.executable, '-I', '-B', '-c',
              "print('ready', flush=True); input()"], dict(os.environ))
"""
        process = subprocess.Popen([sys.executable, "-I", "-B", "-c", script, str(ROOT / "lib"), str(self.topic)],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            import selectors
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ)
                self.assertTrue(selector.select(timeout=5), "the synthetic exec did not become ready")
            self.assertEqual(process.stdout.readline().strip(), "ready")
            with launch.task_lock(self.topic, "report-3") as acquired:
                self.assertFalse(acquired)
            with launch.task_lock(self.topic, "report-4") as acquired:
                self.assertTrue(acquired)
            process.communicate("done\n", timeout=5)
            self.assertEqual(process.returncode, 0)
            with launch.task_lock(self.topic, "report-3") as acquired:
                self.assertTrue(acquired)
        finally:
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=5)

    def test_f16_setup_restores_execute_permission_on_owned_launchers(self):
        directory = self.tmp / "bin"
        self.assertEqual(setup.install(directory)["exit_code"], 0)
        for name in setup.NAMES:
            (directory / name).chmod(0o644)
        self.assertEqual(setup.install(directory)["exit_code"], 0)
        for name in setup.NAMES:
            self.assertTrue(os.access(directory / name, os.X_OK))
        (directory / "aw").write_text("#!/bin/sh\necho foreign\n", encoding="utf-8")
        (directory / "aw").chmod(0o644)
        self.assertEqual(setup.install(directory)["results"]["aw"], "occupied")
        self.assertEqual((directory / "aw").stat().st_mode & 0o777, 0o644)
