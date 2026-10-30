"""Prompt identities survive event-window eviction, lifecycle changes, and stored snapshots."""
import copy
import json
import unittest
import uuid

from tests.registry.helpers import ev, stop, tool
from tests.registry.test_states import FACTS, Run

from agent_workflow.registry import states, store


def prompt_id(number):
    return str(uuid.UUID(int=number + 1, version=4))


class PromptHistoryTest(unittest.TestCase):
    def test_history_survives_a_thousand_turns_disk_roundtrip_and_a_new_lifecycle(self):
        for initial in (ev("UserPromptSubmit", prompt_id(0)), tool("PreToolUse", prompt_id(0), "inferred-turn")):
            with self.subTest(initial=initial):
                run = Run()
                run(ev("SessionStart", source="startup"), initial, stop(prompt_id(0)))
                for number in range(1, 1001):
                    run(ev("UserPromptSubmit", prompt_id(number)), stop(prompt_id(number)))
                run(ev("SessionEnd", reason="clear"))
                mark = states.fingerprint("UserPromptSubmit", initial, {})
                self.assertFalse(states._seen(run.record, "UserPromptSubmit", mark, run.now))
                run.record = store.from_disk(json.loads(json.dumps(store.to_disk(run.record))))
                owner = dict(FACTS, pid=5151, pid_token="next-process", launch_id="next-launch")
                run(ev("SessionStart", source="resume"), facts=owner)
                before = copy.deepcopy(run.record)
                run(ev("UserPromptSubmit", prompt_id(0)), facts=owner, gap=120)
                self.assertEqual(run.record, before)
                run(ev("UserPromptSubmit", prompt_id(1001)), facts=owner)
                self.assertEqual((run.record["state"], run.record["turn"], run.record["lifecycle"], run.record["pid"]),
                                 (states.WORKING, prompt_id(1001), 2, 5151))

    def test_upgrade_retains_prompt_fingerprints_from_the_legacy_event_window(self):
        run = Run()
        run(ev("SessionStart", source="startup"))
        for number in range(18):
            run(ev("UserPromptSubmit", prompt_id(number)), stop(prompt_id(number)))
        self.assertNotIn(prompt_id(0), run.record["recent_turns"])
        run.record.pop("seen_prompts", None)
        for number in range(18, 70):
            run(ev("UserPromptSubmit", prompt_id(number)), stop(prompt_id(number)))
        run(ev("SessionEnd", reason="clear"))
        before = copy.deepcopy(run.record)
        run(ev("UserPromptSubmit", prompt_id(0)), gap=120)
        self.assertEqual(run.record, before)

    def test_upgrade_retains_recent_prompt_ids_when_the_legacy_window_is_missing(self):
        run = Run()
        run(ev("SessionStart", source="startup"), ev("UserPromptSubmit", prompt_id(0)))
        run.record.pop("seen_prompts", None)
        run.record.pop("seen", None)
        for number in range(1, 70):
            run(ev("UserPromptSubmit", prompt_id(number)), stop(prompt_id(number)))
        run(ev("SessionEnd", reason="clear"))
        before = copy.deepcopy(run.record)
        run(ev("UserPromptSubmit", prompt_id(0)), gap=120)
        self.assertEqual(run.record, before)

    def test_applying_a_new_prompt_does_not_mutate_the_previous_snapshot(self):
        run = Run()
        run(ev("SessionStart", source="startup"), ev("UserPromptSubmit", prompt_id(0)))
        original = run.record
        before = copy.deepcopy(original)
        run(ev("UserPromptSubmit", prompt_id(1)))
        self.assertEqual(original, before)
        self.assertEqual(run.record["turn"], prompt_id(1))
