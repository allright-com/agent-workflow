import json
import unittest

from tests.registry.helpers import EXEC_A, ROOT, ev, stop, tool

from agent_workflow.registry import states, store

FACTS = {"session_id": EXEC_A, "role": "executor", "task": "report-3", "pid": 4242, "pid_token": "b:1"}


class Run:
    """Applies events in order, one second apart, the way the registry hook does."""

    def __init__(self, continued=None):
        self.record = None
        self.notes = []
        self.now = 1000.0
        self.continued = continued

    def __call__(self, *events, facts=None, gap=1.0):
        for event in events:
            self.now += gap
            new, note = states.apply(self.record, event["hook_event_name"], event, dict(facts or FACTS), self.now,
                                     self.continued)
            if new is not None:
                self.record = new
            if note is not None:
                self.notes.append(note)
        return self.record

    def snapshot(self):
        keys = ("state", "detail", "episode", "wake", "turn", "lifecycle", "stop_turn")
        return {key: self.record.get(key) for key in keys}


def finished_turn(prompt="p1", tool_id="t1"):
    return [ev("SessionStart", source="startup"), ev("UserPromptSubmit", prompt), tool("PreToolUse", prompt, tool_id),
            tool("PostToolUse", prompt, tool_id), stop(prompt)]


class LifecycleTest(unittest.TestCase):
    def test_headless_session_runs_one_turn_and_ends(self):
        run = Run()
        run(ev("SessionStart", source="startup"))
        self.assertEqual(run.record["state"], states.STARTING)
        run(ev("UserPromptSubmit", "p1"))
        self.assertEqual(run.record["state"], states.WORKING)
        run(tool("PreToolUse", "p1", "t1"), tool("PostToolUse", "p1", "t1"), stop("p1"))
        self.assertEqual(run.snapshot()["state"], states.TURN_ENDED)
        self.assertEqual((run.record["episode"], run.record["wake"]), (1, 1))
        run(ev("SessionEnd", "p1", reason="other"))
        self.assertEqual(run.snapshot(), {"state": states.ENDED, "detail": "end:other", "episode": 1, "wake": 1,
                                          "turn": "p1", "lifecycle": 1, "stop_turn": "p1"})

    def test_session_end_while_working_is_a_new_episode(self):
        run = Run()
        run(ev("SessionStart", source="startup"), ev("UserPromptSubmit", "p1"), ev("SessionEnd", "p1", reason="other"))
        self.assertEqual((run.record["state"], run.record["episode"], run.record["wake"]), (states.ENDED, 1, 1))

    def test_background_task_keeps_the_session_working_until_its_turn(self):
        run = Run()
        run(ev("SessionStart", source="startup"), ev("UserPromptSubmit", "p1"),
            stop("p1", tasks=[{"id": "b1", "type": "shell", "status": "running", "description": "tests",
                               "command": "npm test"}]))
        self.assertEqual((run.record["state"], run.record["episode"]), (states.BACKGROUND, 0))
        self.assertEqual(run.record["background"], [{"type": "shell", "description": "tests"}])
        run(ev("UserPromptSubmit", "p2"), stop("p2", message="tests passed"))
        self.assertEqual((run.record["state"], run.record["episode"], run.record["turns"]), (states.TURN_ENDED, 1, 2))

    def test_scheduled_wakeup_is_background_work(self):
        run = Run()
        run(ev("SessionStart", source="startup"), ev("UserPromptSubmit", "p1"),
            ev("Stop", "p1", stop_hook_active=False, last_assistant_message="x", background_tasks=[],
               session_crons=[{"id": "c1", "schedule": "*/5 * * * *", "recurring": True, "prompt": "check"}]))
        self.assertEqual(run.record["state"], states.BACKGROUND)

    def test_background_wait_is_marked(self):
        found = states.pending_work({"background_tasks": [
            {"type": "shell", "command": "agent-workflow wait --children", "description": "wait"},
            {"type": "shell", "command": "/opt/aw/bin/aw wait --task report-3"},
            {"type": "shell", "command": "npm run awaited"}]})
        self.assertEqual([bool(item.get("waits_for_agents")) for item in found], [True, True, False])

    def test_api_error_ends_the_turn(self):
        run = Run()
        run(ev("SessionStart", source="startup"), ev("UserPromptSubmit", "p1"),
            ev("StopFailure", "p1", error="rate_limit", last_assistant_message="API Error"))
        self.assertEqual((run.record["state"], run.record["detail"], run.record["episode"]),
                         (states.TURN_ENDED, "api_error:rate_limit", 1))

    def test_missed_prompt_event_still_starts_the_turn(self):
        run = Run()
        run(tool("PreToolUse", "p1", "t1"))
        self.assertEqual((run.record["state"], run.record["turn"], run.record["turns"]), (states.WORKING, "p1", 1))

    def test_resume_in_a_new_process_starts_a_new_lifecycle(self):
        run = Run()
        run(*finished_turn())
        run(ev("SessionEnd", "p1", reason="other"))
        run(ev("SessionStart", source="resume"), facts=dict(FACTS, pid=5151, pid_token="b:9"))
        self.assertEqual((run.record["state"], run.record["lifecycle"], run.record["episode"], run.record["wake"],
                          run.record["pid"]), (states.STARTING, 2, 2, None, 5151))
        run(ev("UserPromptSubmit", "p2"), stop("p2", message="again"), facts=dict(FACTS, pid=5151, pid_token="b:9"))
        self.assertEqual((run.record["state"], run.record["episode"], run.record["wake"]), (states.TURN_ENDED, 3, 3))

    def test_new_prompt_from_another_process_without_start_opens_a_new_lifecycle(self):
        run = Run()
        run(*finished_turn())
        run(ev("SessionEnd", "p1", reason="other"))
        run(ev("UserPromptSubmit", "p2"), facts=dict(FACTS, pid=7777))
        self.assertEqual((run.record["lifecycle"], run.record["pid"], run.record["state"]), (2, 7777, states.WORKING))

    def test_old_events_from_another_process_neither_revive_nor_repoint(self):
        run = Run(continued=lambda record: False)
        run(*finished_turn())
        run(ev("SessionEnd", "p1", reason="other"))
        before = run.snapshot()
        other = dict(FACTS, pid=9999)
        run(ev("UserPromptSubmit", "p1"), tool("PreToolUse", "p1", "t1"), stop("p1"), facts=other)
        self.assertEqual(run.snapshot(), before)
        self.assertEqual(run.record["pid"], 4242)
        working = Run()
        working(ev("SessionStart", source="startup"), ev("UserPromptSubmit", "p1"))
        working(tool("PreToolUse", "p1", "t7"), facts=other, gap=120)
        self.assertEqual((working.record["pid"], working.record["lifecycle"]), (4242, 1))

    def test_compaction_is_activity_not_a_new_start(self):
        run = Run()
        run(ev("SessionStart", source="startup"), ev("UserPromptSubmit", "p1"), ev("SessionStart", source="compact"))
        self.assertEqual((run.record["state"], run.record["lifecycle"]), (states.WORKING, 1))


class StopContinuationTest(unittest.TestCase):
    def test_blocked_stop_then_tools_then_final_stop_gives_two_episodes(self):
        run = Run(continued=lambda record: True)
        run(ev("SessionStart", source="startup"), ev("UserPromptSubmit", "p1"), stop("p1", message="first"))
        self.assertEqual(run.record["episode"], 1)
        run(tool("PreToolUse", "p1", "t9"))
        self.assertEqual((run.record["state"], run.record["detail"]), (states.WORKING, "continued"))
        run(tool("PostToolUse", "p1", "t9"), stop("p1", message="second", active=True))
        self.assertEqual((run.record["state"], run.record["episode"], run.record["wake"]), (states.TURN_ENDED, 2, 2))

    def test_text_only_continuation_ends_with_a_new_episode(self):
        run = Run()
        run(ev("SessionStart", source="startup"), ev("UserPromptSubmit", "p1"), stop("p1", message="a"),
            stop("p1", message="b", active=True))
        self.assertEqual((run.record["state"], run.record["episode"]), (states.TURN_ENDED, 2))

    def test_identical_continuation_stop_after_tools_still_ends_the_turn(self):
        run = Run(continued=lambda record: True)
        run(ev("SessionStart", source="startup"), ev("UserPromptSubmit", "p1"), stop("p1", message="ok"),
            stop("p1", message="ok", active=True), tool("PreToolUse", "p1", "t2"), stop("p1", message="ok", active=True))
        self.assertEqual((run.record["state"], run.record["episode"]), (states.TURN_ENDED, 3))

    def test_unknown_transcript_counts_a_tool_after_stop_as_continuation(self):
        run = Run(continued=lambda record: None)
        run(*finished_turn())
        run(tool("PreToolUse", "p1", "t5"))
        self.assertEqual(run.record["state"], states.WORKING)


class RepeatAndReorderTest(unittest.TestCase):
    def test_every_event_delivered_twice_changes_nothing(self):
        once, twice = Run(), Run()
        events = finished_turn() + [ev("UserPromptSubmit", "p2"), tool("PreToolUse", "p2", "t2"),
                                    ev("Notification", "p2", notification_type="permission_prompt", message="perm"),
                                    tool("PostToolUse", "p2", "t2"), stop("p2", message="end"),
                                    ev("SessionEnd", "p2", reason="other")]
        once(*events)
        for event in events:
            twice(event, gap=0.5)
            twice(event, gap=0.01)
        self.assertEqual(once.snapshot(), twice.snapshot())
        self.assertTrue(any(note.get("why") == "repeat" for note in twice.notes))

    def test_replayed_turn_after_its_end_changes_nothing(self):
        run = Run(continued=lambda record: False)
        run(*finished_turn())
        before = run.snapshot()
        run(*finished_turn()[1:])
        self.assertEqual(run.snapshot(), before)
        whys = [note.get("why") for note in run.notes if note.get("effect") == "ignored"]
        self.assertIn("turn already started", whys)
        self.assertIn("tool event after a stop that ended the turn", whys)

    def test_late_stop_of_an_older_turn_does_not_end_the_new_one(self):
        run = Run()
        run(ev("SessionStart", source="startup"), ev("UserPromptSubmit", "p1"), stop("p1"), ev("UserPromptSubmit", "p2"),
            stop("p1", message="late copy"))
        self.assertEqual((run.record["state"], run.record["turn"], run.record["episode"]), (states.WORKING, "p2", 1))
        self.assertEqual(run.notes[-1]["why"], "older turn")

    def test_late_stop_after_session_end_does_not_revive(self):
        run = Run()
        run(ev("SessionStart", source="startup"), ev("UserPromptSubmit", "p1"), ev("SessionEnd", "p1", reason="other"),
            stop("p1"), tool("PostToolUse", "p1", "t1"), ev("UserPromptSubmit", "p1"))
        self.assertEqual((run.record["state"], run.record["episode"]), (states.ENDED, 1))
        self.assertEqual({note["why"] for note in run.notes[-3:]}, {"after session end"})

    def test_new_prompt_of_the_same_owner_reopens_a_closed_conversation_without_a_start(self):
        run = Run()
        run(*finished_turn(), ev("SessionEnd", "p1", reason="clear"))
        run(ev("UserPromptSubmit", "p2"))
        self.assertEqual((run.record["state"], run.record["turn"], run.record["lifecycle"],
                          run.record["wake"], run.record["stop_at"], run.record["background"]),
                         (states.WORKING, "p2", 2, None, None, []))
        before = dict(run.record)
        run(ev("UserPromptSubmit", "p2"), ev("SessionStart", source="startup"))
        self.assertEqual(run.record, before)

    def test_reopening_needs_a_new_prompt_and_the_same_process_token_and_launch(self):
        facts = dict(FACTS, launch_id="stable-launch")
        for event, incoming in ((ev("UserPromptSubmit", "p1"), facts),
                                (ev("UserPromptSubmit"), facts),
                                (tool("PostToolUse", "p2", "t2"), facts),
                                (stop("p2"), facts),
                                (ev("UserPromptSubmit", "p2"), dict(facts, pid=None)),
                                (ev("UserPromptSubmit", "p2"), dict(facts, pid_token=None)),
                                (ev("UserPromptSubmit", "p2"), dict(facts, launch_id="other-launch"))):
            with self.subTest(event=event, facts=incoming):
                run = Run()
                run(*finished_turn(), ev("SessionEnd", "p1", reason="clear"), facts=facts)
                before = dict(run.record)
                run(event, facts=incoming)
                self.assertEqual(run.record, before)

    def test_an_evicted_prompt_replay_cannot_reopen_or_transfer_a_closed_session(self):
        owners = (FACTS, dict(FACTS, pid=5151, pid_token="new-owner", launch_id="new-launch"))
        for owner in owners:
            with self.subTest(owner=owner):
                run = Run()
                run(ev("SessionStart", source="startup"))
                for number in range(18):
                    prompt = "prompt-" + str(number)
                    run(ev("UserPromptSubmit", prompt), stop(prompt))
                run(ev("SessionEnd", reason="clear"))
                closed = dict(run.record)
                self.assertNotIn("prompt-0", closed["recent_turns"])
                run(ev("UserPromptSubmit", "prompt-0"), facts=owner, gap=120)
                self.assertEqual(run.record, closed)
                run(ev("UserPromptSubmit", "new-request"), facts=owner)
                self.assertEqual((run.record["state"], run.record["turn"], run.record["lifecycle"], run.record["pid"]),
                                 (states.WORKING, "new-request", 2, owner["pid"]))

    def test_reordered_turns_end_in_the_same_state(self):
        ordered, shuffled = Run(), Run()
        start = [ev("SessionStart", source="startup")]
        ordered(*start, ev("UserPromptSubmit", "p1"), stop("p1"), ev("UserPromptSubmit", "p2"), stop("p2", message="b"))
        shuffled(*start, ev("UserPromptSubmit", "p1"), ev("UserPromptSubmit", "p2"), stop("p1"), stop("p2", message="b"))
        self.assertEqual(ordered.record["state"], states.TURN_ENDED)
        self.assertEqual(shuffled.record["state"], states.TURN_ENDED)
        self.assertEqual(shuffled.record["turn"], "p2")

    def test_repeated_first_stop_of_a_stopped_turn_is_ignored(self):
        run = Run()
        run(*finished_turn())
        run(stop("p1", message="a different text, same turn"))
        self.assertEqual(run.record["episode"], 1)
        self.assertEqual(run.notes[-1]["why"], "first stop of a turn that has already stopped")


class HumanTest(unittest.TestCase):
    def test_permission_dialog_is_an_episode_and_answer_resumes_work(self):
        run = Run()
        run(ev("SessionStart", source="startup"), ev("UserPromptSubmit", "p1"), tool("PreToolUse", "p1", "t1"),
            ev("Notification", "p1", notification_type="permission_prompt", message="Claude needs your permission"))
        self.assertEqual((run.record["state"], run.record["detail"], run.record["episode"]),
                         (states.NEEDS_HUMAN, "dialog:permission_prompt", 1))
        run(tool("PostToolUse", "p1", "t1"))
        self.assertEqual(run.record["state"], states.WORKING)
        run(stop("p1"))
        self.assertEqual((run.record["state"], run.record["episode"]), (states.TURN_ENDED, 2))

    def test_dialog_outside_a_running_turn_is_ignored(self):
        run = Run()
        run(*finished_turn())
        run(ev("Notification", "p1", notification_type="permission_prompt", message="late"))
        self.assertEqual(run.record["state"], states.TURN_ENDED)

    def test_idle_after_stop_refines_the_same_episode(self):
        run = Run()
        run(*finished_turn())
        run(ev("Notification", "p1", notification_type="idle_prompt", message="waiting"), gap=60)
        self.assertEqual((run.record["state"], run.record["detail"], run.record["episode"], run.record["wake"]),
                         (states.NEEDS_HUMAN, "idle", 1, 1))
        run(ev("SessionEnd", "p1", reason="prompt_input_exit"))
        self.assertEqual((run.record["state"], run.record["episode"]), (states.ENDED, 1))

    def test_idle_without_stop_means_an_interrupted_turn(self):
        run = Run()
        run(ev("SessionStart", source="startup"), ev("UserPromptSubmit", "p1"),
            ev("Notification", "p1", notification_type="idle_prompt", message="waiting"))
        self.assertEqual((run.record["state"], run.record["episode"]), (states.NEEDS_HUMAN, 1))

    def test_late_idle_of_an_older_turn_is_ignored(self):
        run = Run()
        run(*finished_turn())
        run(ev("UserPromptSubmit", "p2"), ev("Notification", "p1", notification_type="idle_prompt", message="w"))
        self.assertEqual(run.record["state"], states.WORKING)

    def test_repeated_notification_counts_after_the_window(self):
        run = Run()
        run(ev("SessionStart", source="startup"), ev("UserPromptSubmit", "p1"), tool("PreToolUse", "p1", "t1"),
            ev("Notification", "p1", notification_type="permission_prompt", message="perm"),
            tool("PostToolUse", "p1", "t1"), tool("PreToolUse", "p1", "t2"))
        run(ev("Notification", "p1", notification_type="permission_prompt", message="perm"), gap=10)
        self.assertEqual((run.record["state"], run.record["episode"]), (states.NEEDS_HUMAN, 2))

    def test_other_notifications_change_nothing(self):
        run = Run()
        run(ev("SessionStart", source="startup"), ev("UserPromptSubmit", "p1"))
        new, note = states.apply(run.record, "Notification", ev("Notification", "p1", notification_type="auth_success"),
                                 FACTS, run.now + 1)
        self.assertIsNone(new)
        self.assertEqual(note["effect"], "noted")


class WriteFrequencyTest(unittest.TestCase):
    def test_tool_events_write_only_as_a_heartbeat(self):
        run = Run()
        run(ev("SessionStart", source="startup"), ev("UserPromptSubmit", "p1"))
        writes = 0
        for index in range(30):
            run.now += 5
            new, note = states.apply(run.record, "PostToolUse", tool("PostToolUse", "p1", f"t{index}"), FACTS, run.now)
            self.assertIsNone(note)
            if new is not None:
                writes += 1
                run.record = new
        self.assertEqual(writes, 2)

    def test_old_start_is_still_a_repeat_after_many_tools_and_serialization(self):
        run = Run()
        run(ev("UserPromptSubmit", "p1"), tool("PreToolUse", "p1", "first"))
        for index in range(states.SEEN_KEEP + 1):
            run(tool("PreToolUse", "p1", f"later-{index}"))
        run(ev("Interrupt", "p1", reason="stop"))
        run.record = store.from_disk(json.loads(json.dumps(store.to_disk(run.record))))
        before = run.record
        run(tool("PreToolUse", "p1", "first"))
        self.assertEqual(run.record, before)

    def test_tool_start_history_is_bounded_and_replays_respect_turns(self):
        run = Run()
        for index in range(1001):
            run(tool("PreToolUse", "first-turn", f"call-{index}"))
            run.record = store.from_disk(json.loads(json.dumps(store.to_disk(run.record), sort_keys=True)))
        self.assertEqual(len(run.record["seen_tool_starts"]), 256)
        run(ev("Interrupt", "first-turn", reason="stop"))
        run(tool("PreToolUse", "first-turn", "call-800"))
        self.assertEqual(run.record["state"], states.INTERRUPTED)
        run(tool("PreToolUse", "first-turn", "call-0"))
        self.assertEqual(run.record["state"], states.WORKING)
        for index in range(20):
            run(ev("UserPromptSubmit", f"next-{index}"))
        run(ev("Interrupt", "next-19", reason="stop"))
        run(tool("PreToolUse", "first-turn", "call-0"))
        self.assertEqual((run.record["state"], run.record["turn"]), (states.INTERRUPTED, "next-19"))
        run(tool("PreToolUse", "next-19", "call-1000"))
        self.assertEqual(run.record["state"], states.INTERRUPTED)
        run(tool("PreToolUse", "next-19", "new-call"))
        self.assertEqual(run.record["state"], states.WORKING)

    def test_missing_tool_id_cannot_resume_the_interrupted_turn_and_is_documented(self):
        run = Run()
        run(ev("UserPromptSubmit", "p1"), ev("PreToolUse", "p1"), ev("Interrupt", "p1", reason="stop"))
        for prompt in ("p1", None):
            with self.subTest(prompt=prompt):
                run(ev("PreToolUse", prompt))
                self.assertEqual(run.record["state"], states.INTERRUPTED)
        run(ev("PreToolUse", "p2"))
        self.assertEqual((run.record["state"], run.record["turn"]), (states.WORKING, "p2"))
        docs = (ROOT / "docs/plugin.md").read_text(encoding="utf-8")
        self.assertIn("`PreToolUse` без `tool_use_id` у перерваному ході залишає стан", docs)

    def test_no_prompt_or_message_text_is_kept(self):
        run = Run()
        run(ev("SessionStart", source="startup"), ev("UserPromptSubmit", "p1", prompt="секретний текст"),
            stop("p1", message="секретна відповідь"))
        self.assertNotIn("секрет", repr(run.record))
        self.assertNotIn("секрет", repr(run.notes))


if __name__ == "__main__":
    unittest.main()
