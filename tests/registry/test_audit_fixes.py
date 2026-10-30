from __future__ import annotations

import fcntl
import io
import json
import os
import subprocess
import sys
import time
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from tests.registry.helpers import EXEC_A, EXEC_B, MANAGER, ROOT, RegistryTestCase, ev, stop
from tests.registry.test_registry import alive, context, feed, role_env
from tests.plugin.test_transcript import final, launch, notification, result, user_prompt

from agent_workflow import cli, paths
from agent_workflow.commands import wait as wait_command
from agent_workflow.hooks.handlers import manager_alarm
from agent_workflow.registry import notices, process, states, store, view


class AuditFixTest(RegistryTestCase):
    def setUp(self):
        super().setUp()
        self.topic = self.make_topic()
        self.now = time.time()
        self.env = role_env("executor", EXEC_A, MANAGER, "report-3", self.topic)
        self.manager = role_env("manager", MANAGER, topic=self.topic)

    def start(self, sid=EXEC_A, env=None, pid=4242, at=None):
        env = self.env if env is None else env
        at = self.now if at is None else at
        feed(ev("SessionStart", session_id=sid, source="startup"), now=at, pid=pid, **env)
        feed(ev("UserPromptSubmit", "p1", session_id=sid), now=at + 1, pid=pid, **env)

    def alarm(self, tasks=None, path=None, sid=MANAGER):
        event = stop("m1", session_id=sid, tasks=tasks, transcript_path=path)
        with mock.patch.object(process, "statuses", alive):
            return manager_alarm.handle(event, context(event, **self.manager))

    def command(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(list(args))
        return code, json.loads(out.getvalue()) if out.getvalue() else None, err.getvalue()

    def test_f1_continuation_never_expires_into_a_confirmed_end(self):
        self.start()
        feed(stop("p1"), now=self.now + 2, **self.env)
        for age in (599, 601, 3600):
            session = view.collect(now=self.now + 2 + age, statuses=alive, continued=lambda _: True)[0]
            self.assertEqual(session.state, states.WORKING)
            self.assertIsNone(session.wake)
            self.assertFalse(session.confirmed)
        session = view.collect(now=self.now + 4000, statuses=alive, continued=lambda _: None)[0]
        self.assertFalse(session.confirmed)
        control = view.collect(now=self.now + 4000, statuses=alive, continued=lambda _: False)[0]
        self.assertEqual(control.wake, 1)
        self.assertTrue(control.confirmed)

    def test_f2_children_survive_multiple_clears_without_including_nested_sessions(self):
        parent = MANAGER
        for index, sid in enumerate((MANAGER, "clear-one", "clear-two", "clear-three")):
            if index:
                feed(ev("SessionEnd", session_id=parent, reason="clear"), now=self.now + index * 3, **self.manager)
            feed(ev("SessionStart", session_id=sid, source="clear" if index else "startup"),
                 now=self.now + index * 3 + 1, **self.manager)
            if sid == "clear-one":
                child = dict(self.env, AW_PARENT_SESSION=sid)
                self.start(env=child, pid=5050, at=self.now + 5)
            parent = sid
        sessions = view.collect(now=self.now + 20, statuses=alive)
        env = {"AW_SESSION_ID": MANAGER, "CLAUDE_CODE_SESSION_ID": parent}
        callers = view.caller_sessions(sessions, env)
        self.assertEqual(set(callers), {MANAGER, "clear-one", "clear-two", "clear-three"})
        self.assertEqual([s.session_id for s in view.children(sessions, callers)], [EXEC_A])
        self.assertIsNotNone(self.alarm(sid=parent))
        with mock.patch.dict(os.environ, env), mock.patch.object(process, "statuses", alive):
            self.assertEqual([s["session_id"] for s in self.command("agents", "--mine", "--json")[1]["sessions"]], [EXEC_A])
        feed(ev("SessionStart", session_id="nested", source="startup"), pid=9090, **self.manager)
        nested = view.collect(statuses=alive)
        self.assertEqual(view.caller_sessions(nested, dict(env, CLAUDE_CODE_SESSION_ID="nested")), ["nested"])
        feed(ev("SessionEnd", session_id="nested", reason="clear"), pid=9090, **self.manager)
        feed(ev("SessionStart", session_id="nested-clear", source="clear"), pid=9090, **self.manager)
        self.assertTrue(store.load("nested-clear")["nested"])
        self.assertEqual(view.caller_sessions(view.collect(statuses=alive),
                                            dict(env, CLAUDE_CODE_SESSION_ID="nested-clear")), ["nested-clear"])

    def test_f3_resume_refreshes_parent_launch_mode_and_transcript(self):
        old = dict(self.env, AW_LAUNCH_ID="old", CLAUDE_CODE_SESSION_ATTENDED="0")
        self.start(env=old)
        feed(ev("SessionEnd", reason="other"), now=self.now + 3, **old)
        new = dict(old, AW_PARENT_SESSION="new-parent", AW_LAUNCH_ID="new", CLAUDE_CODE_SESSION_ATTENDED="1")
        feed(ev("SessionStart", source="resume", transcript_path="new.jsonl"), now=self.now + 4, pid=5050, **new)
        record = store.load(EXEC_A)
        self.assertEqual((record["parent_session"], record["launch_id"], record["attended"], record["transcript"]),
                         ("new-parent", "new", True, "new.jsonl"))
        session = view.collect(statuses=alive)[0]
        self.assertEqual(session.state, states.NEEDS_HUMAN)
        self.assertEqual(session.mode, "interactive")
        feed(ev("SessionEnd", reason="other"), now=self.now + 5, **old)
        self.assertEqual(store.load(EXEC_A)["pid"], 5050)
        self.assertNotEqual(store.load(EXEC_A)["state"], states.ENDED)

    def test_f3_unknown_prompt_from_a_retired_process_cannot_take_over_resume(self):
        old = dict(self.env, AW_LAUNCH_ID="old")
        self.start(env=old)
        feed(ev("SessionEnd", reason="other"), now=self.now + 3, **old)
        new = dict(old, AW_LAUNCH_ID="new", AW_PARENT_SESSION="new-parent")
        feed(ev("SessionStart", source="resume"), now=self.now + 4, pid=5050, **new)
        feed(ev("UserPromptSubmit", "late-unseen-prompt"), now=self.now + 5, **old)
        self.assertEqual(store.load(EXEC_A)["pid"], 5050)
        self.assertEqual(store.load(EXEC_A)["parent_session"], "new-parent")

    def test_f4_delayed_start_duplicate_cannot_reopen_a_closed_session(self):
        self.start()
        feed(ev("SessionEnd", reason="clear"), now=self.now + 3, **self.env)
        closed = store.load(EXEC_A)
        feed(ev("SessionStart", source="startup"), now=self.now + 100, **self.env)
        current = store.load(EXEC_A)
        self.assertEqual((current["state"], current["lifecycle"], current["wake"]),
                         (states.ENDED, closed["lifecycle"], closed["wake"]))
        new = dict(self.env, AW_LAUNCH_ID="resumed")
        feed(ev("SessionStart", source="resume"), now=self.now + 101, pid=5050, **new)
        feed(ev("SessionStart", source="startup"), now=self.now + 200, **self.env)
        self.assertEqual(store.load(EXEC_A)["pid"], 5050)

    def test_f4_legacy_records_also_reject_the_same_process_startup_replay(self):
        self.start()
        feed(ev("SessionEnd", reason="clear"), now=self.now + 3, **self.env)
        legacy = store.load(EXEC_A)
        for key in ("start_identity", "past_starts", "seen"):
            legacy.pop(key, None)
        store.write(legacy)
        feed(ev("SessionStart", source="startup"), now=self.now + 100, **self.env)
        self.assertEqual(store.load(EXEC_A)["state"], states.ENDED)

    def test_f5_only_executed_waits_covering_own_children_silence_alarm(self):
        self.start()
        self.start(EXEC_B, dict(self.env, AW_SESSION_ID=EXEC_B, AW_PARENT_SESSION="other"), pid=5050)
        for command in ("echo aw wait; sleep 600", "aw wait --session " + EXEC_B,
                        "aw wait --task report-9", "aw wait --children; sleep 600", "aw wait --unknown"):
            with self.subTest(command=command):
                self.assertIsNotNone(self.alarm([{"command": command, "status": "running"}]))
        for command in ("aw wait --children", "agent-workflow wait --session " + EXEC_A,
                        'aw wait --task report-3 --topic "' + str(self.topic) + '"'):
            with self.subTest(command=command):
                self.assertIsNone(self.alarm([{"command": command, "status": "running"}]))
        self.assertIsNotNone(self.alarm([{"command": "aw wait --children", "status": "failed"}]))

    def test_f6_pruning_cannot_replace_a_held_lock_or_delete_a_live_record(self):
        self.start(at=self.now - 16 * 86400)
        with store.Locked(EXEC_A) as held, mock.patch.object(process, "status", return_value=process.GONE):
            inode = os.fstat(held.stream.fileno()).st_ino
            self.assertEqual(store.prune(now=self.now), 0)
            self.assertEqual(store.lock_path(EXEC_A).stat().st_ino, inode)
            self.assertIsNotNone(store.load(EXEC_A))
            with store.lock_path(EXEC_A).open("a") as other:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(other.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        with mock.patch.object(process, "status", return_value=process.ALIVE):
            self.assertEqual(store.prune(now=self.now + store.PRUNE_EVERY_SEC + 1), 0)

    def test_f6_pruning_rechecks_freshness_and_retains_lock_inode(self):
        self.start(at=self.now - 16 * 86400)
        old = store.load(EXEC_A)
        lock_inode = store.lock_path(EXEC_A).stat().st_ino
        feed(ev("UserPromptSubmit", "p2"), now=self.now, **self.env)
        with mock.patch.object(store, "load_all", return_value=[old]), \
                mock.patch.object(process, "status", return_value=process.GONE):
            self.assertEqual(store.prune(now=self.now), 0)
        with mock.patch.object(process, "status", return_value=process.GONE):
            self.assertEqual(store.prune(now=self.now + 16 * 86400), 1)
        self.assertIsNone(store.load(EXEC_A))
        self.assertEqual(store.lock_path(EXEC_A).stat().st_ino, lock_inode)

    def test_f7_permission_wait_still_requires_an_alarm_after_announcement(self):
        self.start()
        feed(ev("Notification", "p1", notification_type="permission_prompt"), now=self.now + 2, **self.env)
        self.assertIsNotNone(self.alarm())
        notices.Ledger(MANAGER).claim([(EXEC_A, 1)])
        self.assertIsNotNone(self.alarm())
        self.assertIsNone(self.alarm([{"command": "aw wait --children", "status": "running"}]))

    def test_f8_idle_preserves_failure_and_quota_fired_resumes_until_new_end(self):
        self.start()
        feed(ev("StopFailure", "p1", error="rate_limit"), now=self.now + 2, **self.env)
        feed(ev("Notification", "p1", notification_type="idle_prompt"), now=self.now + 63, **self.env)
        session = view.collect(statuses=alive, continued=lambda _: False)[0]
        self.assertIn("ліміт запитів", session.note)
        feed(ev("Notification", "p1", notification_type="quota_auto_resume_fired"), now=self.now + 64, **self.env)
        resumed = view.collect(statuses=alive)[0]
        self.assertEqual(resumed.state, states.WORKING)
        self.assertIsNone(resumed.wake)
        self.assertNotIn("ліміт запитів", resumed.note)
        feed(ev("Notification", "p1", notification_type="idle_prompt"), now=self.now + 65, **self.env)
        self.assertEqual(store.load(EXEC_A)["state"], states.WORKING)
        feed(ev("Notification", "p1", notification_type="quota_auto_resume_disabled"), now=self.now + 66, **self.env)
        self.assertEqual(store.load(EXEC_A)["state"], states.NEEDS_HUMAN)

    def test_f9_ps_failure_and_second_precision_are_unknown(self):
        stamp = "Fri Oct 30 12:00:00 2026"
        failed = subprocess.CompletedProcess([], 2, stdout="", stderr="inspection failed")
        row = subprocess.CompletedProcess([], 0, stdout=f"{os.getpid()} S {stamp}\n", stderr="")
        with mock.patch.object(process, "use_proc", return_value=False):
            with mock.patch.object(subprocess, "run", return_value=failed):
                self.assertEqual(process.status(os.getpid(), stamp), process.UNKNOWN)
            with mock.patch.object(subprocess, "run", return_value=row):
                self.assertEqual(process.status(os.getpid(), stamp), process.UNKNOWN)
                self.assertEqual(process.status(os.getpid(), "different start"), process.GONE)

    def test_f10_private_modes_include_existing_directories_journals_and_locks(self):
        old_mask = os.umask(0o022)
        try:
            store.sessions_dir().mkdir(parents=True)
            store.journal_path(EXEC_A).touch(mode=0o644)
            store.lock_path(EXEC_A).touch(mode=0o644)
            self.start()
            ledger = notices.Ledger(MANAGER)
            ledger.path.parent.mkdir(parents=True)
            ledger.path.with_suffix(".lock").touch(mode=0o644)
            ledger.claim([(EXEC_A, 1)])
        finally:
            os.umask(old_mask)
        for path in (paths.state_dir(), store.sessions_dir(), ledger.path.parent):
            self.assertEqual(path.stat().st_mode & 0o777, 0o700, str(path))
        for path in (store.record_path(EXEC_A), store.journal_path(EXEC_A), store.lock_path(EXEC_A),
                     ledger.path, ledger.path.with_suffix(".lock")):
            self.assertEqual(path.stat().st_mode & 0o777, 0o600, str(path))

    def test_f11_task_wait_requires_a_topic_even_without_an_explicit_flag(self):
        self.start()
        previous = os.getcwd()
        os.chdir(self.tmp)
        self.addCleanup(os.chdir, previous)
        with mock.patch.object(process, "statuses", alive):
            code, output, error = self.command("wait", "--task", "report-3", "--timeout", "0.001", "--json")
        self.assertEqual((code, output), (3, None))
        self.assertIn("тему не знайдено", error)

    def test_f12_timeout_uses_elapsed_time_despite_wall_clock_rollback(self):
        self.start()
        wall, elapsed = [self.now], [0.0]

        def tick(seconds):
            elapsed[0] += seconds
            wall[0] = self.now + elapsed[0] - 300

        with mock.patch.object(process, "statuses", alive), \
                mock.patch.object(wait_command.time, "time", lambda: wall[0]), \
                mock.patch.object(wait_command.time, "monotonic", lambda: elapsed[0]), \
                mock.patch.object(wait_command.time, "sleep", tick):
            code, output, _ = self.command("wait", "--session", EXEC_A, "--timeout", "0.001", "--json")
        self.assertEqual((code, output["result"]), (0, "timeout"))
        self.assertAlmostEqual(elapsed[0], 0.06)
        self.assertGreaterEqual(output["waited_sec"], 0)

    def test_f13_notice_lock_cannot_exceed_wait_deadline_or_consume_the_episode(self):
        self.start()
        feed(ev("SessionEnd", reason="other"), now=self.now + 2, **self.env)
        ledger = notices.Ledger("terminal")
        ledger.path.parent.mkdir(parents=True)
        with ledger.path.with_suffix(".lock").open("a") as held:
            fcntl.flock(held.fileno(), fcntl.LOCK_EX)
            started = time.monotonic()
            completed = subprocess.run([sys.executable, "-I", str(ROOT / "lib/agent_workflow/cli.py"), "wait",
                                        "--session", EXEC_A, "--timeout", "0.001", "--json"],
                                       capture_output=True, text=True, timeout=2)
            self.assertLess(time.monotonic() - started, 1)
            self.assertEqual(json.loads(completed.stdout)["result"], "timeout")
            self.assertEqual(ledger.announced(), {})
        self.assertEqual(self.command("wait", "--session", EXEC_A, "--json")[1]["result"], "event")

    def test_f13_expired_deadline_never_consumes_an_episode_even_with_a_free_lock(self):
        ledger = notices.Ledger(MANAGER)
        with self.assertRaises(TimeoutError):
            ledger.claim([(EXEC_A, 1)], deadline=time.monotonic() - 1)
        self.assertEqual(ledger.announced(), {})

    def test_f14_only_services_do_not_hide_the_end_but_finite_work_does(self):
        for index, tasks in enumerate((
                [{"type": "shell", "command": "python3 -m http.server 8000"}],
                [{"type": "service", "command": "custom-preview --port 8000"}],
                [{"type": "shell", "command": "python3 -m http.server 8000"},
                 {"type": "shell", "command": "python3 -m unittest"}])):
            sid = f"service-case-{index}"
            env = dict(self.env, AW_SESSION_ID=sid)
            self.start(sid, env)
            feed(stop("p1", session_id=sid, tasks=tasks), now=self.now + 2, **env)
            session = next(s for s in view.collect(statuses=alive, continued=lambda _: False) if s.session_id == sid)
            self.assertEqual(session.state, states.BACKGROUND if index == 2 else states.TURN_ENDED)
            self.assertEqual(session.wake, None if index == 2 else 1)

    def test_f14_http_server_help_is_finite_work(self):
        self.start()
        feed(stop("p1", tasks=[{"command": "python3 -m http.server --help"}]), now=self.now + 2, **self.env)
        self.assertEqual(store.load(EXEC_A)["state"], states.BACKGROUND)

    def test_f08_queued_wait_silences_alarm_even_with_an_empty_live_task_list(self):
        self.start()
        path = self.tmp / "queued.jsonl"
        entries = [user_prompt("Підготуй звіт", "human"), launch("wait", "aw wait --children", ""),
                   result("wait", "task-wait", "human"), final("Чекаю.")]
        path.write_text("\n".join(json.dumps(e) for e in entries), encoding="utf-8")
        self.assertIsNone(self.alarm([], str(path)))
        entries.append(notification("task-wait", "wait", "note"))
        path.write_text("\n".join(json.dumps(e) for e in entries), encoding="utf-8")
        self.assertIsNotNone(self.alarm([], str(path)))
