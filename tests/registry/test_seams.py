"""Exercise the same wait across turn classification, caller changes and queued results."""
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from contextlib import redirect_stdout

from tests.registry.helpers import EXEC_A, EXEC_B, MANAGER, RegistryTestCase
from tests.plugin.test_transcript import launch, notification, result, taskstop, user_prompt

from agent_workflow import cli, transcript
from agent_workflow.hooks import coordinator
from agent_workflow.hooks.handlers import answer_first, manager_alarm, promise
from agent_workflow.registry import process, states, store, view, watch


class RegistrySeamTest(RegistryTestCase):
    def setUp(self):
        super().setUp()
        self.topic = self.make_topic()
        os.environ.update(AW_ROLE="manager", AW_SESSION_ID=MANAGER, AW_LAUNCH_ID="manager-launch",
                          AW_TOPIC=str(self.topic), CLAUDE_CODE_SESSION_ID=MANAGER)
        self.path = self.tmp / "synthetic.jsonl"

    def write(self, entries):
        self.path.write_text("\n".join(json.dumps(entry) for entry in entries) + "\n", encoding="utf-8")

    def start(self, session_id=EXEC_A, parent=MANAGER, **extra):
        facts = dict(session_id=session_id, parent_session=parent, role="executor", nested=False,
                     pid=os.getpid(), pid_token=process.identity(os.getpid()), launch_id=session_id,
                     transcript=str(self.path), **extra)
        record, _ = states.apply(None, "UserPromptSubmit", {"prompt_id": "human"}, facts, time.time())
        store.write(record)
        return record, facts

    def stop(self, record, facts, event):
        now = time.time()
        record, _ = states.apply(record, "Stop", event, facts, now)
        store.write(record)
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"type": "system", "subtype": "stop_hook_summary",
                                     "timestamp": store.iso(now), "hasOutput": False}) + "\n")
        return record

    def wait(self, session=EXEC_A, timeout="0.05"):
        output = io.StringIO()
        with redirect_stdout(output):
            code = cli.main(["wait", "--session", session, "--timeout", timeout, "--json"])
        self.assertEqual(code, 0)
        return json.loads(output.getvalue())

    def test_f7_wrapped_wait_returns_the_full_human_result_and_survives_the_time_limit(self):
        self.start()
        sessions = view.collect()
        child = next(session for session in sessions if session.session_id == EXEC_A)
        for command in ("aw wait --children", "command aw wait --children", "env aw wait --children",
                        "env AW_PROFILE=audit aw wait --children", "command -- env aw wait --children"):
            with self.subTest(command=command):
                self.write([user_prompt("Підготуй звіт.", "human"), launch("use", command, ""),
                            result("use", "task", "human")])
                event = {"session_id": MANAGER, "hook_event_name": "UserPromptSubmit", "prompt_id": "note",
                         "prompt": notification("task", "use", "note")["message"]["content"],
                         "transcript_path": str(self.path)}
                ctx = coordinator.Context(event)
                state = {"format": 1, "current": "human", "turns": {
                    "human": {"kind": "human", "at": time.time() - 120}}}
                answer_first.save(ctx, state)
                self.assertTrue(manager_alarm.waits_in_background({"background_tasks": [
                    {"command": command, "status": "running"}]}, sessions, [child], self.topic))
                self.assertEqual(answer_first.classify_notification(event["prompt"], str(self.path), state)[0], "result")
                self.assertIn("повний результат", answer_first.handle(event, ctx)["context"])
                self.assertEqual(answer_first.load(ctx)["turns"]["note"]["kind"], "result")
                answer_first.save(ctx, state)
                ctx.config["turn_time_limit_min"] = 1
                self.assertIsNone(answer_first.time_limit({"tool_name": "Bash", "tool_input": {
                    "command": command, "run_in_background": True}}, ctx))

    def test_f7_command_text_without_an_executed_wait_remains_service_work(self):
        for command in ("echo aw wait --children", "aw wait --children; sleep 600"):
            with self.subTest(command=command):
                self.write([user_prompt("Підготуй звіт.", "human"), launch("use", command, ""),
                            result("use", "task", "human")])
                note = notification("task", "use", "note")["message"]["content"]
                self.assertIsNone(watch.selection(command))
                state = {"turns": {"human": {"kind": "human", "at": time.time()}}}
                self.assertEqual(answer_first.classify_notification(note, str(self.path), state)[0], "service")

    def test_f8_running_wait_follows_related_conversations_after_its_initial_selection(self):
        self.running_wait_follows_children()

    def test_f8_running_wait_follows_the_launch_when_the_live_id_is_unavailable(self):
        os.environ.pop("CLAUDE_CODE_SESSION_ID")
        self.running_wait_follows_children()

    def running_wait_follows_children(self):
        self.write([])
        first_facts = dict(session_id=MANAGER, role="manager", pid=os.getpid(), nested=False,
                           pid_token=process.identity(os.getpid()), launch_id="manager-launch")
        first, _ = states.apply(None, "UserPromptSubmit", {"prompt_id": "first"}, first_facts, time.time())
        store.write(first)
        self.start()
        ready = self.tmp / "ready.json"
        worker_code = '''import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from agent_workflow import cli
from agent_workflow.commands import wait
original = wait._selector
def select(args, sessions, callers):
    selected = original(args, sessions, callers)
    Path(sys.argv[2]).write_text(json.dumps(list(callers)))
    return selected
wait._selector = select
wait.POLL_SEC = 0.01
raise SystemExit(cli.main(["wait", "--children", "--timeout", "0.015", "--json"]))
'''
        worker = subprocess.Popen([sys.executable, "-B", "-c", worker_code,
                                   str(Path(__file__).resolve().parents[2] / "lib"), str(ready)],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            deadline = time.monotonic() + 5
            while not ready.exists() and worker.poll() is None and time.monotonic() < deadline:
                time.sleep(0.005)
            self.assertTrue(ready.exists())
            self.assertEqual(json.loads(ready.read_text()), [MANAGER])
            second = "next-conversation"
            next_facts = dict(first_facts, session_id=second, previous_session=MANAGER)
            next_record, _ = states.apply(None, "UserPromptSubmit", {"prompt_id": "next"}, next_facts, time.time())
            store.write(next_record)
            first, _ = states.apply(first, "SessionEnd", {"reason": "clear"}, first_facts, time.time())
            store.write(first)
            new, new_facts = self.start(EXEC_B, second)
            os.environ["CLAUDE_CODE_SESSION_ID"] = second
            sessions = view.collect()
            child = next(session for session in sessions if session.session_id == EXEC_B)
            self.assertIn(second, view.caller_sessions(sessions))
            self.assertTrue(watch.covers("aw wait --children", child, sessions, self.topic))
            event = {"session_id": second, "background_tasks": [{"command": "aw wait --children"}],
                     "last_assistant_message": "Готово."}
            self.assertIsNone(manager_alarm.handle(event, coordinator.Context(event, event_name="Stop")))
            self.stop(new, new_facts, {"prompt_id": "human", "background_tasks": []})
            output, errors = worker.communicate(timeout=5)
            self.assertEqual((worker.returncode, errors), (0, ""))
            actual = json.loads(output)
            self.assertEqual(actual["result"], "event", actual)
            self.assertEqual([entry["session_id"] for entry in actual["events"]], [EXEC_B])
            self.assertTrue(actual["events"][0]["confirmed"])
            self.assertEqual([entry["session_id"] for entry in actual["pending"]], [EXEC_A])
            self.assertEqual(self.wait(EXEC_B)["result"], "idle")
        finally:
            if worker.poll() is None:
                worker.kill()
                worker.communicate(timeout=5)

    def test_f9_queued_result_keeps_the_registry_pending_until_delivery(self):
        self.write([user_prompt("Підготуй звіт.", "human"), launch("use", "sleep 1", "aw-followup:result"),
                    result("use", "task", "human")])
        record, facts = self.start()
        event = {"session_id": EXEC_A, "prompt_id": "human", "transcript_path": str(self.path),
                 "background_tasks": [], "session_crons": [], "last_assistant_message": "Перевірю результат."}
        self.assertEqual(self.wait(timeout="0.0001")["result"], "timeout")
        self.assertTrue(transcript.wakeup_tasks(event))
        self.assertIsNone(promise.handle(event, coordinator.Context(event, event_name="Stop")))
        record = self.stop(record, facts, event)
        pending = self.wait(timeout="0.0001")
        self.assertEqual(pending["result"], "timeout", pending)
        self.assertEqual(pending["events"], [])
        self.assertEqual(pending["pending"][0]["state"], "background")
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(notification("task", "use", "delivered")) + "\n")
        self.assertFalse(transcript.wakeup_tasks(event))
        record, _ = states.apply(record, "UserPromptSubmit", {"prompt_id": "delivered"}, facts, time.time())
        event.update(prompt_id="delivered", last_assistant_message="Звіт готовий.")
        self.stop(record, facts, event)
        finished = self.wait()
        self.assertEqual(finished["result"], "event", finished)
        self.assertTrue(finished["events"][0]["confirmed"])
        self.assertEqual(finished["pending"], [])

    def test_n3_overlapping_background_sources_count_one_task_until_delivery(self):
        for index, (key, task_id) in enumerate((("id", "wait-task"), ("task_id", "wait-task"),
                                                ("taskId", "wait-task"), ("id", " wait-task "))):
            with self.subTest(key=key, task_id=task_id):
                self.write([user_prompt("Підготуй звіт.", "human"), launch("use", "aw wait --children", "same"),
                            result("use", "wait-task", "human")])
                sid = "overlapping-child-" + str(index)
                record, facts = self.start(sid)
                event = {"session_id": sid, "prompt_id": "human", "transcript_path": str(self.path),
                         "background_tasks": [{key: task_id, "type": "shell", "status": "running",
                                               "command": "aw wait --children", "description": "same"}],
                         "session_crons": [], "last_assistant_message": "Звіт готовий."}
                self.assertEqual(len(transcript.wakeup_tasks(event)), 1)
                record = self.stop(record, facts, event)
                self.assertEqual((record["state"], record["detail"]), ("background", "bg:1"))
                self.assertEqual(len(record["background"]), 1)
                session = next(item for item in view.collect() if item.session_id == sid)
                self.assertIn("фонові задачі: 1", session.note)
                actual = self.wait(sid, timeout="0.0001")
                self.assertEqual(actual["result"], "timeout")
                self.assertEqual(len(actual["pending"][0]["background"]), 1)
                with self.path.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(notification("wait-task", "use", "delivered")) + "\n")
                event.update(prompt_id="delivered", background_tasks=[])
                self.assertEqual(transcript.wakeup_tasks(event), [])
                record, _ = states.apply(record, "UserPromptSubmit", {"prompt_id": "delivered"}, facts, time.time())
                record = self.stop(record, facts, event)
                self.assertEqual(record["background"], [])
                finished = self.wait(sid)
                self.assertEqual(finished["result"], "event")
                self.assertTrue(finished["events"][0]["confirmed"])
                self.assertEqual(self.wait(sid)["result"], "idle")

    def test_f9_taskstop_changes_the_registry_only_after_confirmed_cancellation(self):
        for failed in (False, True):
            with self.subTest(failed=failed):
                self.write([user_prompt("Підготуй звіт.", "human"), launch("use", "sleep 1", ""),
                            result("use", "task", "human"), *taskstop("task", error=failed)])
                sid = EXEC_B if failed else EXEC_A
                record, facts = self.start(sid)
                event = {"session_id": sid, "prompt_id": "human", "transcript_path": str(self.path),
                         "background_tasks": [], "session_crons": []}
                self.assertEqual(bool(transcript.wakeup_tasks(event)), failed)
                self.stop(record, facts, event)
                actual = self.wait(sid, timeout="0.0001" if failed else "0.05")
                self.assertEqual(actual["result"], "timeout" if failed else "event", actual)
                self.assertEqual(bool(actual["pending"]), failed)
