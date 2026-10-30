import io
import json
import os
import time
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from tests.registry.helpers import EXEC_A, EXEC_B, MANAGER, RegistryTestCase, ev, stop, tool

from agent_workflow import cli
from agent_workflow.hooks import coordinator
from agent_workflow.hooks.handlers import manager_alarm
from agent_workflow.registry import notices, process, recorder, states, store, view
from agent_workflow.commands import wait as wait_command


def context(event, **env):
    environ = {key: value for key, value in env.items() if value is not None}
    return coordinator.Context(event, environ)


def role_env(role, session, parent=None, task=None, topic=None):
    env = {"AW_ROLE": role, "AW_SESSION_ID": session, "AW_PARENT_SESSION": parent, "AW_TASK": task}
    if topic is not None:
        env["AW_TOPIC"] = str(topic)
        if task:
            env["AW_WORKDIR"] = str(Path(topic) / "work" / task)
    return env


def feed(event, now=None, pid=None, **env):
    ctx = context(event, **env)
    with mock.patch("os.getppid", return_value=pid or 4242), \
            mock.patch.object(process, "identity", lambda value: f"tok-{value}"):
        return recorder.record_event(event, ctx, environ=env, now=now)


def alive(pairs):
    return {pair: process.ALIVE for pair in pairs}


def gone(pairs):
    return {pair: process.GONE for pair in pairs}


class RecorderTest(RegistryTestCase):
    def test_record_is_keyed_by_session_and_times_are_utc_iso(self):
        topic = self.make_topic()
        env = role_env("executor", EXEC_A, MANAGER, "report-3", topic)
        feed(ev("SessionStart", source="startup", transcript_path="/t.jsonl"), now=1_700_000_000.0, **env)
        feed(ev("UserPromptSubmit", "p1"), now=1_700_000_001.5, **env)
        data = json.loads(store.record_path(EXEC_A).read_text(encoding="utf-8"))
        self.assertEqual((data["role"], data["task"], data["parent_session"], data["state"], data["topic"]),
                         ("executor", "report-3", MANAGER, "working", str(topic)))
        self.assertEqual(data["state_since"], "2023-11-14T22:13:21.500Z")
        self.assertEqual(data["pid"], 4242)
        lines = store.journal_path(EXEC_A).read_text(encoding="utf-8").splitlines()
        self.assertEqual([json.loads(line)["effect"] for line in lines], ["starting", "working"])

    def test_nested_session_gets_its_own_record_and_parent(self):
        env = role_env("executor", EXEC_A, MANAGER, "report-3")
        feed(ev("SessionStart", source="startup", session_id=EXEC_A), pid=100, **env)
        feed(ev("UserPromptSubmit", "p1", session_id=EXEC_A), pid=100, **env)
        nested = "dddddddd-0000-4000-8000-000000000004"
        feed(ev("SessionStart", source="startup", session_id=nested), pid=200, **env)
        feed(ev("UserPromptSubmit", "n1", session_id=nested), pid=200, **env)
        feed(stop("n1", session_id=nested), pid=200, **env)
        feed(ev("SessionEnd", "n1", reason="other", session_id=nested), pid=200, **env)
        parent = store.load(EXEC_A)
        child = store.load(nested)
        self.assertEqual((parent["state"], parent["episode"], parent["nested"]), ("working", 0, False))
        self.assertEqual((child["state"], child["nested"], child["parent_session"]), ("ended", True, EXEC_A))

    def test_clear_in_the_same_process_is_not_nested(self):
        env = role_env("manager", MANAGER)
        feed(ev("SessionStart", source="startup", session_id=MANAGER), pid=100, **env)
        cleared = "eeeeeeee-0000-4000-8000-000000000005"
        feed(ev("SessionEnd", reason="clear", session_id=MANAGER), pid=100, **env)
        feed(ev("SessionStart", source="clear", session_id=cleared), pid=100, **env)
        record = store.load(cleared)
        self.assertEqual((record["nested"], record["previous_session"], record["role"]), (False, MANAGER, "manager"))

    def test_events_without_a_session_or_unknown_name_are_skipped(self):
        self.assertIsNone(feed({"hook_event_name": "PreCompact", "session_id": EXEC_A}))
        self.assertFalse(store.record_path(EXEC_A).exists())

    def test_prune_removes_long_untouched_sessions_once_per_period(self):
        feed(ev("SessionStart", source="startup"), now=1000.0)
        removed = store.prune(now=1000.0 + 15 * 86400)
        self.assertEqual(removed, 1)
        self.assertFalse(store.record_path(EXEC_A).exists())
        self.assertEqual(store.prune(now=1000.0 + 15 * 86400 + 60), 0)

    def test_session_id_never_escapes_the_registry(self):
        stem = store.file_stem("../../etc/passwd")
        self.assertNotIn("/", stem)
        self.assertTrue(stem.startswith("x"))

    def test_stop_continued_reads_the_stop_hook_summary(self):
        path = self.tmp / "t.jsonl"
        stamp = lambda moment: store.iso(moment)
        rows = [{"type": "system", "subtype": "stop_hook_summary", "timestamp": stamp(100.0), "hasOutput": True,
                 "hookAdditionalContext": []}]
        path.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
        record = {"transcript": str(path), "stop_at": 99.5}
        self.assertIs(recorder.stop_continued(record), True)
        rows.append({"type": "system", "subtype": "stop_hook_summary", "timestamp": stamp(105.0), "hasOutput": False,
                     "hookAdditionalContext": []})
        path.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
        self.assertIs(recorder.stop_continued({"transcript": str(path), "stop_at": 104.0}), False)
        self.assertIsNone(recorder.stop_continued({"transcript": str(path), "stop_at": 500.0}))
        self.assertIsNone(recorder.stop_continued({"transcript": str(self.tmp / "missing"), "stop_at": 1.0}))


class ViewTest(RegistryTestCase):
    def seed(self, session, events, *, start=1000.0, pid=4242, **env):
        moment = start
        for event in events:
            event = dict(event, session_id=session)
            feed(event, now=moment, pid=pid, **env)
            moment += 1
        return moment

    def test_vanished_process_is_a_crash_and_a_new_episode(self):
        self.seed(EXEC_A, [ev("SessionStart", source="startup"), ev("UserPromptSubmit", "p1")],
                  **role_env("executor", EXEC_A, MANAGER, "report-3"))
        found = view.collect(now=2000.0, statuses=gone, continued=lambda record: None)
        session = found[0]
        self.assertEqual((session.state, session.wake, session.label), (states.CRASHED, 1, "аварія"))
        self.assertIn("посеред ходу", session.note)

    def test_crash_after_a_finished_turn_keeps_its_episode(self):
        self.seed(EXEC_A, [ev("SessionStart", source="startup"), ev("UserPromptSubmit", "p1"), stop("p1")])
        session = view.collect(now=2000.0, statuses=gone, continued=lambda record: False)[0]
        self.assertEqual((session.state, session.wake), (states.CRASHED, 1))

    def test_long_silence_without_a_live_process_is_unknown_never_finished(self):
        self.seed(EXEC_A, [ev("SessionStart", source="startup"), ev("UserPromptSubmit", "p1")])
        stopped = lambda pairs: {pair: process.STOPPED for pair in pairs}
        early = view.collect(now=1100.0, statuses=stopped, continued=lambda record: None)[0]
        self.assertEqual(early.state, states.WORKING)
        self.assertIn("призупинено", early.note)
        late = view.collect(now=1000.0 + 3 * 3600, statuses=stopped, continued=lambda record: None)[0]
        self.assertEqual((late.state, late.wake, late.label), (states.UNKNOWN, None, "невідомо"))
        unreadable = lambda pairs: {pair: process.UNKNOWN for pair in pairs}
        self.assertEqual(view.collect(now=1000.0 + 3 * 3600, statuses=unreadable)[0].state, states.UNKNOWN)
        awake = view.collect(now=1001.0 + 3 * 3600, statuses=alive, continued=lambda record: None)[0]
        self.assertEqual(awake.state, states.WORKING)
        self.assertIn("3 год без подій", awake.note)

    def test_turn_end_waits_for_evidence_instead_of_aging_into_confirmation(self):
        self.seed(EXEC_A, [ev("SessionStart", source="startup"), ev("UserPromptSubmit", "p1"), stop("p1")])
        continued = view.collect(now=1010.0, statuses=alive, continued=lambda record: True)[0]
        self.assertEqual((continued.state, continued.wake), (states.WORKING, None))
        ended = view.collect(now=1003.0, statuses=alive, continued=lambda record: False)[0]
        self.assertEqual((ended.state, ended.confirmed, ended.wake), (states.TURN_ENDED, True, 1))
        early = view.collect(now=1003.0, statuses=alive, continued=lambda record: None)[0]
        self.assertFalse(early.confirmed)
        later = view.collect(now=4603.0, statuses=alive, continued=lambda record: None)[0]
        self.assertFalse(later.confirmed)

    def test_interactive_session_without_a_prompt_waits_for_a_person(self):
        env = dict(role_env("executor", EXEC_A), CLAUDE_CODE_SESSION_ATTENDED="1")
        self.seed(EXEC_A, [ev("SessionStart", source="startup")], **env)
        session = view.collect(now=1001.0, statuses=alive)[0]
        self.assertEqual((session.label, session.note, session.pending), ("чекає людину", "ще без першого повідомлення", False))

    def test_launch_without_events_is_starting_then_unknown_or_crashed(self):
        launches = self.tmp / "state" / "launches"
        launches.mkdir(parents=True)
        launch = {"format": 1, "launch_id": "l1", "session_id": EXEC_B, "role": "executor", "task": "report-4",
                  "topic": "/x", "workdir": "/x/work/report-4", "parent_session": MANAGER, "mode": "headless",
                  "pid": 999999, "log": "/x/work/report-4/session.jsonl", "profile": "executor@abc",
                  "started_at": store.iso(1000.0)}
        (launches / "l1.json").write_text(json.dumps(launch), encoding="utf-8")
        starting = view.collect(now=1010.0, statuses=alive)[0]
        self.assertEqual((starting.state, starting.parent_session, starting.pending), (states.STARTING, MANAGER, True))
        crashed = view.collect(now=1010.0, statuses=gone)[0]
        self.assertEqual((crashed.state, crashed.wake), (states.CRASHED, 1))
        launch["mode"] = "interactive"
        (launches / "l1.json").write_text(json.dumps(launch), encoding="utf-8")
        silent = view.collect(now=1000.0 + 600, statuses=gone)[0]
        self.assertEqual(silent.state, states.UNKNOWN)
        self.assertIn("плагін", silent.note)

    def test_delivery_on_disk_is_a_hint(self):
        topic = self.make_topic()
        (topic / "records" / "report-3").mkdir(parents=True)
        (topic / "records" / "report-3" / "delivery.md").write_text("x", encoding="utf-8")
        self.seed(EXEC_A, [ev("SessionStart", source="startup"), ev("UserPromptSubmit", "p1"), stop("p1")],
                  **role_env("executor", EXEC_A, MANAGER, "report-3", topic))
        session = view.collect(now=1100.0, statuses=alive, continued=lambda record: False)[0]
        self.assertEqual(session.delivery, topic / "records" / "report-3" / "delivery.md")
        self.assertNotIn("прийнят", json.dumps(session.to_json(), ensure_ascii=False))

    def test_caller_ids_in_nested_and_cleared_sessions(self):
        env = role_env("manager", MANAGER)
        self.seed(MANAGER, [ev("SessionStart", source="startup")], pid=100, **env)
        nested = "dddddddd-0000-4000-8000-000000000004"
        self.seed(nested, [ev("SessionStart", source="startup")], pid=200, **env)
        cleared = "eeeeeeee-0000-4000-8000-000000000005"
        self.seed(cleared, [ev("SessionStart", source="clear")], pid=100, **env)
        sessions = view.collect(now=1010.0, statuses=alive)
        self.assertEqual(view.caller_sessions(sessions, {"CLAUDE_CODE_SESSION_ID": nested, "AW_SESSION_ID": MANAGER}),
                         [nested])
        self.assertEqual(view.caller_sessions(sessions, {"CLAUDE_CODE_SESSION_ID": cleared, "AW_SESSION_ID": MANAGER}),
                         [cleared, MANAGER])
        self.assertEqual(view.caller_sessions(sessions, {}), [])


class WaitTest(RegistryTestCase):
    def setUp(self):
        super().setUp()
        self.topic = self.make_topic()
        self.clock = [1000.0]
        patches = [mock.patch.object(view.process, "statuses", alive),
                   mock.patch.object(view, "cached_continued", lambda record: False),
                   mock.patch.object(wait_command.time, "time", lambda: self.clock[0]),
                   mock.patch.object(wait_command.time, "monotonic", lambda: self.clock[0]),
                   mock.patch.object(wait_command.time, "sleep", self.tick),
                   mock.patch.object(view.time, "time", lambda: self.clock[0])]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.script = []
        os.environ["CLAUDE_CODE_SESSION_ID"] = MANAGER

    def tick(self, seconds):
        self.clock[0] += seconds
        while self.script and self.script[0][0] <= self.clock[0]:
            _, action = self.script.pop(0)
            action()

    def child(self, session, task, events, at):
        env = role_env("executor", session, MANAGER, task, self.topic)
        moment = at
        for event in events:
            feed(dict(event, session_id=session), now=moment, pid=hash(session) % 10000 + 10, **env)
            moment += 0.5

    def wait(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["wait", *argv])
        return code, out.getvalue(), err.getvalue()

    def start_two(self):
        self.child(EXEC_A, "report-3", [ev("SessionStart", source="startup"), ev("UserPromptSubmit", "a1")], 990.0)
        self.child(EXEC_B, "report-4", [ev("SessionStart", source="startup"), ev("UserPromptSubmit", "b1")], 990.0)

    def test_first_wait_wakes_on_first_finish_second_on_second_without_repeats(self):
        self.start_two()
        self.script = [(1010.0, lambda: self.child(EXEC_A, "report-3", [stop("a1")], 1009.0))]
        code, out, _ = self.wait("--children")
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith("виконавець report-3 (bbbbbbbb): хід завершено"), out)
        self.assertIn("Ще в роботі: 1", out)
        self.assertIn("не приймання", out)
        self.script = [(1100.0, lambda: self.child(EXEC_B, "report-4", [stop("b1")], 1099.0))]
        code, out, _ = self.wait("--children")
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith("виконавець report-4 (cccccccc): хід завершено"), out)
        code, out, _ = self.wait("--children", "--timeout", "1")
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith("Чекати нема на кого"), out)

    def test_finish_before_the_wait_is_reported_once(self):
        self.start_two()
        self.child(EXEC_A, "report-3", [stop("a1")], 995.0)
        code, out, _ = self.wait("--children")
        self.assertEqual(code, 0)
        self.assertIn("до початку очікування", out)
        self.clock[0] += 1
        code, out, _ = self.wait("--children", "--timeout", "0.1")
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith("За "), out)
        self.assertIn("report-4", out)

    def test_two_parallel_waits_of_one_waiter_report_an_episode_once(self):
        ledger = notices.Ledger(MANAGER)
        self.assertEqual(ledger.claim([(EXEC_A, 1)], now=1.0), [(EXEC_A, 1)])
        self.assertEqual(notices.Ledger(MANAGER).claim([(EXEC_A, 1)], now=2.0), [])
        self.assertEqual(notices.Ledger("terminal").claim([(EXEC_A, 1)], now=2.0), [(EXEC_A, 1)])
        self.assertEqual(ledger.claim([(EXEC_A, 2)], now=3.0), [(EXEC_A, 2)])

    def test_crash_wakes_and_says_the_work_is_not_closed(self):
        self.start_two()
        crashed = lambda pairs: {pair: (process.GONE if pair[0] == hash(EXEC_A) % 10000 + 10 else process.ALIVE)
                                 for pair in pairs}
        with mock.patch.object(view.process, "statuses", crashed):
            code, out, _ = self.wait("--task", "report-3", "--topic", str(self.topic))
        self.assertEqual(code, 0)
        self.assertIn("аварія", out)
        self.assertIn("Перевір, що встигла зробити сесія", out)

    def test_dialog_wakes_and_the_end_of_that_turn_wakes_again(self):
        self.start_two()
        self.child(EXEC_A, "report-3", [tool("PreToolUse", "a1", "t1"),
                                        ev("Notification", "a1", notification_type="permission_prompt", message="m")],
                   1000.0)
        code, out, _ = self.wait("--session", EXEC_A[:8])
        self.assertEqual(code, 0)
        self.assertIn("чекає людину", out)
        self.assertIn("лише людина", out)
        self.assertNotIn("не приймання", out)
        self.script = [(1050.0, lambda: self.child(EXEC_A, "report-3", [tool("PostToolUse", "a1", "t1"), stop("a1")],
                                                   1049.0))]
        code, out, _ = self.wait("--session", EXEC_A)
        self.assertEqual(code, 0)
        self.assertIn("хід завершено", out)

    def test_timeout_names_who_still_works(self):
        self.start_two()
        code, out, _ = self.wait("--children", "--timeout", "0.2", "--json")
        data = json.loads(out)
        self.assertEqual((code, data["result"], len(data["pending"])), (0, "timeout", 2))

    def test_usage_errors(self):
        os.environ.pop("CLAUDE_CODE_SESSION_ID")
        code, _, err = self.wait()
        self.assertEqual(code, 2)
        self.assertIn("--task або --session", err)
        self.assertEqual(self.wait("--session", "nope")[0], 2)
        self.assertEqual(self.wait("--task", "bad id")[0], 2)
        self.assertEqual(self.wait("--timeout", "0", "--task", "report-3")[0], 2)


class AgentsTest(RegistryTestCase):
    def setUp(self):
        super().setUp()
        patch = mock.patch.object(view.process, "statuses", alive)
        patch.start()
        self.addCleanup(patch.stop)
        self.topic = self.make_topic("my topic")

    def run_agents(self, *argv, cwd=None):
        out, err = io.StringIO(), io.StringIO()
        previous = os.getcwd()
        os.chdir(cwd or self.topic)
        try:
            with redirect_stdout(out), redirect_stderr(err):
                code = cli.main(["agents", *argv])
        finally:
            os.chdir(previous)
        return code, out.getvalue(), err.getvalue()

    def test_table_lists_role_task_state_folder_and_short_id(self):
        now = time.time()
        env = role_env("executor", EXEC_A, MANAGER, "report-3", self.topic)
        feed(dict(ev("SessionStart", source="startup"), session_id=EXEC_A), now=now - 120, **env)
        feed(dict(ev("UserPromptSubmit", "p1"), session_id=EXEC_A), now=now - 60, **env)
        other = self.make_topic("other")
        feed(dict(ev("SessionStart", source="startup"), session_id=EXEC_B), now=now - 30,
             **role_env("researcher", EXEC_B, None, "research-1", other))
        code, out, _ = self.run_agents()
        self.assertEqual(code, 0)
        first, _, header, row = out.splitlines()[:4]
        self.assertEqual(first, "Сесій у темі my topic: 1 (працює: 1).")
        self.assertEqual(header.split(), ["роль", "робота", "стан", "відколи", "тека", "сесія"])
        self.assertIn("виконавець", row)
        self.assertIn("report-3", row)
        self.assertIn("work/report-3", row)
        self.assertIn("bbbbbbbb", row)
        code, out, _ = self.run_agents("--all")
        self.assertTrue(out.startswith("Сесій у всіх темах: 2"), out)

    def test_mine_lists_children_of_the_current_session(self):
        now = time.time()
        feed(dict(ev("SessionStart", source="startup"), session_id=EXEC_A), now=now,
             **role_env("executor", EXEC_A, MANAGER, "report-3", self.topic))
        feed(dict(ev("SessionStart", source="startup"), session_id=EXEC_B), now=now,
             **role_env("executor", EXEC_B, "ffffffff-0000-4000-8000-000000000009", "report-4", self.topic))
        os.environ["CLAUDE_CODE_SESSION_ID"] = MANAGER
        code, out, _ = self.run_agents("--mine", "--json")
        data = json.loads(out)
        self.assertEqual([item["session_id"] for item in data["sessions"]], [EXEC_A])
        self.assertEqual(data["sessions"][0]["state"], "starting")
        os.environ.pop("CLAUDE_CODE_SESSION_ID")
        self.assertEqual(self.run_agents("--mine")[0], 2)

    def test_empty_registry_and_missing_topic(self):
        code, out, _ = self.run_agents()
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith("Сесій у темі my topic: немає."))
        self.assertEqual(self.run_agents("--topic", str(self.tmp / "nowhere"))[0], 3)

    def test_old_finished_and_nested_sessions_are_hidden_by_default(self):
        now = time.time()
        env = role_env("executor", EXEC_A, MANAGER, "report-3", self.topic)
        feed(dict(ev("SessionStart", source="startup"), session_id=EXEC_A), now=now - 3 * 86400, **env)
        feed(dict(ev("SessionEnd", reason="other"), session_id=EXEC_A), now=now - 3 * 86400 + 5, **env)
        code, out, _ = self.run_agents()
        self.assertIn("Ще 1 сесію сховано", out)


class AlarmTest(RegistryTestCase):
    def setUp(self):
        super().setUp()
        patch = mock.patch.object(view.process, "statuses", alive)
        patch.start()
        self.addCleanup(patch.stop)
        self.topic = self.make_topic()
        self.manager_env = role_env("manager", MANAGER, None, None, self.topic)

    def child_working(self):
        env = role_env("executor", EXEC_A, MANAGER, "report-3", self.topic)
        now = time.time()
        feed(dict(ev("SessionStart", source="startup"), session_id=EXEC_A), now=now - 5, **env)
        feed(dict(ev("UserPromptSubmit", "a1"), session_id=EXEC_A), now=now - 4, **env)

    def stop_event(self, tasks=None, active=False):
        return stop("m1", session_id=MANAGER, tasks=tasks, active=active)

    def alarm(self, event, env=None):
        return manager_alarm.handle(event, context(event, **(env or self.manager_env)))

    def test_manager_with_a_working_child_and_no_wait_is_blocked_once(self):
        self.child_working()
        answer = self.alarm(self.stop_event())
        self.assertEqual(answer["decision"], "block")
        self.assertIn("agent-workflow wait --children", answer["reason"])
        self.assertIn("виконавець report-3", answer["reason"])
        self.assertIsNone(self.alarm(self.stop_event(active=True)))

    def test_background_wait_silences_the_alarm(self):
        self.child_working()
        tasks = [{"id": "x", "type": "shell", "status": "running", "command": "agent-workflow wait --children"}]
        self.assertIsNone(self.alarm(self.stop_event(tasks=tasks)))
        other = [{"id": "y", "type": "shell", "status": "running", "command": "sleep 600"}]
        self.assertIsNotNone(self.alarm(self.stop_event(tasks=other)))

    def test_transcript_answers_when_the_event_has_no_task_list(self):
        self.child_working()
        path = self.tmp / "m.jsonl"
        rows = [{"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "u1", "name": "Bash",
                 "input": {"command": "aw wait --children", "run_in_background": True}}]}},
                {"type": "user", "toolUseResult": {"backgroundTaskId": "bt1"},
                 "message": {"content": [{"type": "tool_result", "tool_use_id": "u1"}]}}]
        path.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
        event = {"hook_event_name": "Stop", "session_id": MANAGER, "stop_hook_active": False,
                 "transcript_path": str(path)}
        self.assertIsNone(self.alarm(event))

    def test_no_alarm_for_other_roles_finished_children_or_nested_managers(self):
        self.assertIsNone(self.alarm(self.stop_event()))
        self.child_working()
        executor_env = role_env("executor", MANAGER, None, "report-9", self.topic)
        self.assertIsNone(self.alarm(self.stop_event(), env=executor_env))
        feed(dict(stop("a1"), session_id=EXEC_A), now=time.time(),
             **role_env("executor", EXEC_A, MANAGER, "report-3", self.topic))
        with mock.patch.object(view, "cached_continued", lambda record: False):
            self.assertIsNone(self.alarm(self.stop_event()))

    def test_coordinator_turns_the_alarm_into_one_stop_feedback(self):
        self.child_working()
        for key, value in self.manager_env.items():
            if value is not None:
                os.environ[key] = value
        out = io.StringIO()
        event = self.stop_event()
        coordinator.main(["coordinator.py", "Stop"], stdin=io.StringIO(json.dumps(event)), stdout=out)
        answer = json.loads(out.getvalue())
        self.assertIn("agent-workflow wait --children", answer["hookSpecificOutput"]["additionalContext"])
        out = io.StringIO()
        event["stop_hook_active"] = True
        coordinator.main(["coordinator.py", "Stop"], stdin=io.StringIO(json.dumps(event)), stdout=out)
        self.assertEqual(out.getvalue(), "")


class ProcessTest(RegistryTestCase):
    def test_own_process_is_alive_and_its_token_is_stable(self):
        pid = os.getpid()
        token = process.identity(pid)
        self.assertIsNotNone(token)
        self.assertEqual(process.identity(pid), token)
        self.assertEqual(process.status(pid, token), process.ALIVE if process.use_proc() else process.UNKNOWN)
        self.assertEqual(process.status(pid, "another-start"), process.GONE)

    def test_missing_pid_is_gone_and_no_pid_is_unknown(self):
        self.assertEqual(process.status(2 ** 22 + 12345, None), process.GONE)
        self.assertEqual(process.status(None, None), process.UNKNOWN)

    def test_ps_fallback_reads_state_and_start(self):
        with mock.patch.object(process, "use_proc", lambda: False):
            pid = os.getpid()
            token = process.identity(pid)
            self.assertTrue(token)
            self.assertEqual(process.status(pid, token), process.UNKNOWN)
            self.assertEqual(process.status(2 ** 22 + 12345, token), process.GONE)
