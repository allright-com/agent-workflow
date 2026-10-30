from __future__ import annotations

import io
import json
import os
import time
import uuid
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from tests.registry.helpers import EXEC_A, MANAGER, RegistryTestCase, ev, stop
from tests.registry.test_registry import alive, context, feed, role_env

from agent_workflow import cli
from agent_workflow.commands import wait as wait_command
from agent_workflow.hooks.handlers import manager_alarm
from agent_workflow.registry import process, states, store, view


class SessionSwitchTest(RegistryTestCase):
    def setUp(self):
        super().setUp()
        self.now = time.time()
        self.manager = dict(role_env("manager", MANAGER), AW_LAUNCH_ID="manager-launch")
        self.executor = dict(role_env("executor", EXEC_A, "middle"), AW_LAUNCH_ID="child-launch")

    def manager_event(self, name, sid=MANAGER, **fields):
        self.now += 1
        return feed(ev(name, session_id=sid, **fields), now=self.now, **self.manager)

    def command(self, live, *args):
        elapsed = [0.0]

        def sleep(seconds):
            elapsed[0] += seconds

        output, errors = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, dict(AW_SESSION_ID=MANAGER, CLAUDE_CODE_SESSION_ID=live)), \
                mock.patch.object(process, "statuses", alive), \
                mock.patch.object(wait_command.time, "time", lambda: self.now + elapsed[0]), \
                mock.patch.object(wait_command.time, "monotonic", lambda: elapsed[0]), \
                mock.patch.object(wait_command.time, "sleep", sleep), \
                redirect_stdout(output), redirect_stderr(errors):
            code = cli.main([*args, "--json"])
        self.assertEqual((code, errors.getvalue()), (0, ""))
        return json.loads(output.getvalue())

    def wait(self, live, *selector):
        return self.command(live, "wait", *selector, "--timeout", "0.001")

    def clear_with_child(self):
        self.manager_event("SessionStart", source="startup")
        self.manager_event("SessionEnd", reason="clear")
        self.manager_event("SessionStart", "middle", source="clear")
        feed(ev("SessionStart", source="startup"), pid=5050, now=self.now, **self.executor)
        feed(ev("UserPromptSubmit", "child-turn"), pid=5050, now=self.now, **self.executor)

    def test_n1_return_to_launch_keeps_children_and_their_notice_owner(self):
        self.clear_with_child()
        self.manager_event("SessionEnd", "middle", reason="resume")
        self.manager_event("SessionStart", source="resume")
        self.manager_event("UserPromptSubmit", prompt_id="manager-return")
        self.assertEqual(self.wait(MANAGER, "--session", EXEC_A)["result"], "timeout")
        result = self.wait(MANAGER, "--children")
        self.assertEqual((result["result"], [row["session_id"] for row in result["pending"]]),
                         ("timeout", [EXEC_A]))
        self.assertEqual([row["session_id"] for row in self.command(MANAGER, "agents", "--mine")["sessions"]],
                         [EXEC_A])
        event = stop("manager-return", session_id=MANAGER)
        with mock.patch.object(process, "statuses", alive):
            self.assertEqual(manager_alarm.handle(event, context(event, **self.manager))["decision"], "block")
        feed(ev("SessionEnd", reason="other"), pid=5050, now=self.now, **self.executor)
        self.assertEqual(self.wait("middle", "--children")["result"], "event")
        self.assertEqual(self.wait(MANAGER, "--children")["result"], "idle")

    def test_n1_links_in_both_directions_reject_other_processes_launches_and_nested_sessions(self):
        self.clear_with_child()
        sessions = view.collect(statuses=alive)
        original = store.load(MANAGER)
        bad_facts = ({"pid": 9090}, {"pid_token": "reused-pid"}, {"launch_id": "other-launch"},
                     {"nested": True}, {"pid_token": None})
        for changed in bad_facts:
            bridge = dict(original, session_id="bridge", previous_session=MANAGER, **changed)
            tip = dict(original, session_id="tip", previous_session="bridge")
            with self.subTest(changed=changed), mock.patch.dict(os.environ, {}):
                callers = view.caller_sessions(sessions + [view.Session(bridge, None), view.Session(tip, None)],
                                               {"AW_SESSION_ID": MANAGER, "CLAUDE_CODE_SESSION_ID": MANAGER})
                self.assertEqual(set(callers), {MANAGER, "middle"})
                self.assertEqual(callers[-1], MANAGER)

    def test_n1_repeated_switches_keep_every_conversation_connected(self):
        self.manager_event("SessionStart", source="startup")
        current = MANAGER
        visited = {MANAGER}
        for target in ("middle", "third", "middle", "fourth", "fifth", "fourth"):
            source = "resume" if target in visited else "clear"
            self.manager_event("SessionEnd", current, reason=source)
            self.manager_event("SessionStart", target, source=source)
            visited.add(target)
            current = target
        sessions = view.collect(statuses=alive)
        callers = view.caller_sessions(sessions, {"AW_SESSION_ID": MANAGER, "CLAUDE_CODE_SESSION_ID": current})
        self.assertEqual(set(callers), {MANAGER, "middle", "third", "fourth", "fifth"})

    def test_n2_each_return_after_another_conversation_starts_a_lifecycle(self):
        self.manager_event("SessionStart", source="startup")
        self.manager_event("UserPromptSubmit", prompt_id="p1")
        for target, source, prompt in (("second", "resume", "p2"), ("third", "clear", "p3")):
            self.manager_event("SessionEnd", reason=source)
            self.manager_event("SessionStart", target, source=source)
            self.manager_event("SessionEnd", target, reason="resume")
            self.now += 100
            self.manager_event("SessionStart", source="resume")
            self.manager_event("UserPromptSubmit", prompt_id=prompt)
            record = store.load(MANAGER)
            self.assertEqual((record["state"], record["turn"], record["lifecycle"]),
                             (states.WORKING, prompt, 2 if prompt == "p2" else 3))

    def test_n2_resume_replay_needs_a_fresh_return_from_another_conversation(self):
        self.manager_event("SessionStart", source="startup")
        self.manager_event("SessionEnd", reason="resume")
        self.manager_event("SessionStart", "middle", source="resume")
        self.manager_event("SessionEnd", "middle", reason="resume")
        self.manager_event("SessionStart", source="resume")
        self.manager_event("UserPromptSubmit", prompt_id="p2")
        self.now += 100
        self.manager_event("SessionStart", source="resume")
        self.assertEqual(store.load(MANAGER)["lifecycle"], 2)
        self.manager_event("SessionEnd", reason="clear")
        self.now += 100
        self.manager_event("SessionStart", source="resume")
        closed = store.load(MANAGER)
        self.assertEqual((closed["state"], closed["lifecycle"]), (states.ENDED, 2))
        self.manager_event("SessionStart", "third", source="clear")
        self.manager_event("SessionEnd", "third", reason="resume")
        self.manager_event("SessionStart", "middle", source="resume")
        self.manager_event("SessionEnd", "middle", reason="resume")
        self.manager_event("SessionStart", source="resume")
        self.manager_event("UserPromptSubmit", prompt_id="p3")
        record = store.load(MANAGER)
        self.assertEqual((record["state"], record["turn"], record["lifecycle"]), (states.WORKING, "p3", 3))

    def second_return(self, predecessor_end_before_prompt):
        self.manager_event("SessionStart", source="startup")
        self.manager_event("UserPromptSubmit", prompt_id="a1")
        self.manager_event("SessionEnd", reason="resume")
        self.manager_event("SessionStart", "second", source="resume")
        self.manager_event("UserPromptSubmit", "second", prompt_id="b1")
        self.manager_event("SessionEnd", "second", reason="resume")
        self.manager_event("SessionStart", source="resume")
        self.manager_event("UserPromptSubmit", prompt_id="a2")
        self.assertEqual(store.load(MANAGER)["lifecycle"], 2)
        self.manager_event("SessionEnd", reason="clear")
        self.manager_event("SessionStart", "third", source="clear")
        self.manager_event("UserPromptSubmit", "third", prompt_id="c1")
        closed = store.load(MANAGER)
        self.now += 120
        self.manager_event("SessionStart", source="resume")
        if predecessor_end_before_prompt:
            self.manager_event("SessionEnd", "third", reason="resume")
        self.manager_event("UserPromptSubmit", prompt_id="a3")
        current = store.load(MANAGER)
        self.assertEqual((current["state"], current["turn"], current["lifecycle"], current["wake"]),
                         (states.WORKING, "a3", 3, None))
        for key in ("pid", "pid_token", "launch_id", "previous_session"):
            self.assertEqual(current[key], closed[key])
        waiting = self.wait(MANAGER, "--session", MANAGER)
        self.assertEqual((waiting["result"], waiting["events"]), ("timeout", []))
        self.assertEqual([(row["state"], row["wake"]) for row in waiting["pending"]],
                         [(states.WORKING, None)])
        if not predecessor_end_before_prompt:
            self.manager_event("SessionEnd", "third", reason="resume")
        self.manager_event("SessionStart", source="resume")
        self.manager_event("SessionStart", source="startup")
        self.manager_event("UserPromptSubmit", prompt_id="a3")
        self.assertEqual(store.load(MANAGER), current)
        self.assertEqual(self.wait(MANAGER, "--session", MANAGER)["result"], "timeout")

    def test_n2b_new_prompt_reopens_when_the_predecessor_end_is_missing(self):
        self.second_return(predecessor_end_before_prompt=False)

    def test_n2c_new_prompt_reopens_when_the_predecessor_end_follows_the_start(self):
        self.second_return(predecessor_end_before_prompt=True)

    def long_conversation(self):
        self.manager_event("SessionStart", source="startup")
        for number in range(18):
            prompt = "prompt-" + str(number)
            self.manager_event("UserPromptSubmit", prompt_id=prompt)
            self.manager_event("Stop", prompt_id=prompt, last_assistant_message="done",
                               background_tasks=[], session_crons=[])
        record = store.load(MANAGER)
        self.assertNotIn("prompt-0", record["recent_turns"])
        mark = states.fingerprint("UserPromptSubmit", ev("UserPromptSubmit", "prompt-0"), {})
        self.assertTrue(states._seen(record, "UserPromptSubmit", mark, self.now + 120))

    def test_n4_evicted_prompt_replay_preserves_the_closed_record_and_delivered_notice(self):
        self.long_conversation()
        self.manager_event("SessionEnd", reason="clear")
        closed = store.load(MANAGER)
        waiting = self.wait(MANAGER, "--session", MANAGER)
        self.assertEqual(waiting["result"], "event")
        self.assertEqual([(row["state"], row["confirmed"]) for row in waiting["events"]],
                         [(states.ENDED, True)])
        self.manager_event("SessionStart", "after-clear", source="clear")
        self.manager_event("UserPromptSubmit", "after-clear", prompt_id="another-conversation")
        self.now += 120
        self.manager_event("UserPromptSubmit", prompt_id="prompt-0")
        self.assertEqual(store.load(MANAGER), closed)
        self.assertEqual(self.wait(MANAGER, "--session", MANAGER)["result"], "idle")
        self.manager_event("UserPromptSubmit", prompt_id="new-return")
        current = store.load(MANAGER)
        self.assertEqual((current["state"], current["turn"], current["lifecycle"], current["wake"]),
                         (states.WORKING, "new-return", 2, None))
        self.assertEqual(self.wait(MANAGER, "--session", MANAGER)["result"], "timeout")

    def test_n4_evicted_prompt_replay_preserves_an_active_turn(self):
        self.long_conversation()
        self.manager_event("UserPromptSubmit", prompt_id="current-turn")
        current = store.load(MANAGER)
        self.now += 120
        self.manager_event("UserPromptSubmit", prompt_id="prompt-0")
        self.assertEqual(store.load(MANAGER), current)
        self.assertEqual(self.wait(MANAGER, "--session", MANAGER)["result"], "timeout")
        self.manager_event("UserPromptSubmit", prompt_id="next-turn")
        self.assertEqual((store.load(MANAGER)["turn"], store.load(MANAGER)["lifecycle"]), ("next-turn", 1))

    def replay_at_boundary(self, stop_last, changed_text=False):
        self.manager_event("SessionStart", source="startup")
        for number in range(24):
            prompt = str(uuid.UUID(int=number + 1, version=4))
            self.manager_event("UserPromptSubmit", prompt_id=prompt, prompt="request-" + str(number))
            if stop_last or number < 23:
                self.manager_event("Stop", prompt_id=prompt, last_assistant_message="done",
                                   background_tasks=[], session_crons=[])
        self.manager_event("SessionEnd", reason="clear")
        closed = store.load(MANAGER)
        original = dict(prompt_id=str(uuid.UUID(int=1, version=4)), prompt="request-0")
        mark = states.fingerprint("UserPromptSubmit", original, {})
        self.assertEqual(len(closed["seen"]), 48)
        self.assertNotIn(original["prompt_id"], closed["recent_turns"])
        self.assertEqual(states._seen(closed, "UserPromptSubmit", mark, self.now + 120), not stop_last)
        self.assertEqual(self.wait(MANAGER, "--session", MANAGER)["result"], "event")
        replay = dict(original, prompt="a different request") if changed_text else dict(original)
        self.assertEqual(replay["prompt_id"], original["prompt_id"])
        self.assertEqual(replay != original, changed_text)
        self.now += 120
        self.manager_event("UserPromptSubmit", **replay)
        self.assertEqual(store.load(MANAGER), closed)
        self.assertEqual(self.wait(MANAGER, "--session", MANAGER)["result"], "idle")
        fresh = str(uuid.UUID(int=100, version=4))
        self.manager_event("UserPromptSubmit", prompt_id=fresh)
        current = store.load(MANAGER)
        self.assertEqual((current["state"], current["turn"], current["lifecycle"], current["wake"]),
                         (states.WORKING, fresh, 2, None))
        self.assertEqual(self.wait(MANAGER, "--session", MANAGER)["result"], "timeout")

    def test_b1_prompt_replay_preserves_closure_at_the_rolling_boundary(self):
        self.replay_at_boundary(stop_last=False)

    def test_b2_prompt_replay_preserves_closure_after_fifty_events(self):
        self.replay_at_boundary(stop_last=True)

    def test_r1_the_same_uuid_is_a_replay_even_with_different_text_after_fifty_events(self):
        self.replay_at_boundary(stop_last=True, changed_text=True)
