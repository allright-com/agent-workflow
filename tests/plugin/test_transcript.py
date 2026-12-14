import json

from tests.plugin.helpers import IsolatedTestCase

from agent_workflow import transcript

HUMAN_PROMPT = "p-human"
NOTE_PROMPT = "p-note"


def user_prompt(text, prompt_id, origin=None, turn_origin="sdk"):
    record = {"type": "user", "promptId": prompt_id, "turnOrigin": turn_origin, "timestamp": "2026-10-30T03:00:01.000Z",
              "message": {"role": "user", "content": text}}
    if origin:
        record["origin"] = {"kind": origin}
    return record


def launch(tool_use_id, command, description, background=True):
    return {"type": "assistant", "timestamp": "2026-10-30T03:00:02.000Z", "message": {"role": "assistant", "content": [
        {"type": "tool_use", "id": tool_use_id, "name": "Bash",
         "input": {"command": command, "description": description, "run_in_background": background}}]}}


def result(tool_use_id, task_id, prompt_id, error=False):
    return {"type": "user", "promptId": prompt_id, "toolUseResult": {"backgroundTaskId": task_id},
            "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": tool_use_id, "content": "running", "is_error": error}]}}


def async_agent(tool_use_id, agent_id, prompt_id):
    call = {"type": "assistant", "message": {"role": "assistant", "content": [
        {"type": "tool_use", "id": tool_use_id, "name": "Agent", "input": {"description": "Check the totals"}}]}}
    response = result(tool_use_id, agent_id, prompt_id)
    response["toolUseResult"] = {"isAsync": True, "status": "async_launched", "agentId": agent_id}
    return [call, response]


def handback(agent_id, tool_use_id, prompt_id="handback"):
    text = f'<agent-message from="{agent_id}">[Subagent hand-back]\nFull result.\n</agent-message>'
    record = user_prompt(text, prompt_id, turn_origin="peer")
    record["isMeta"] = True
    record["origin"] = {"kind": "peer", "handback": True, "handbackToolUseId": tool_use_id,
                        "from": agent_id, "senderTaskId": agent_id}
    return record


def notification(task_id, tool_use_id, prompt_id):
    text = (f"<task-notification>\n<task-id>{task_id}</task-id>\n<tool-use-id>{tool_use_id}</tool-use-id>\n"
            "<status>completed</status>\n<summary>Background command \"x\" completed (exit code 0)</summary>\n"
            "</task-notification>")
    return user_prompt(text, prompt_id, origin="task-notification", turn_origin="task_notification")


def final(text):
    return {"type": "assistant", "message": {"role": "assistant", "stop_reason": "end_turn",
                                             "content": [{"type": "text", "text": text}]}}


def taskstop(task_id, error=False, message=None):
    message = message if message is not None else "Successfully stopped task: " + task_id
    return [{"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": "stop-" + task_id, "name": "TaskStop", "input": {"task_id": task_id}}]}},
        {"type": "user", "toolUseResult": {"message": message}, "message": {"content": [
            {"type": "tool_result", "tool_use_id": "stop-" + task_id, "is_error": error, "content": message}]}}]


class TranscriptTest(IsolatedTestCase):
    def test_f07_only_successful_taskstop_removes_the_matching_pending_task(self):
        entries = [launch("first", "aw wait --children", ""), result("first", "one", "human"),
                   launch("second", "sleep 1", ""), result("second", "two", "human")]
        for error, message in ((True, "Successfully stopped task: one"), (False, "Task not found")):
            with self.subTest(error=error, message=message):
                pending = transcript.pending_background_tasks(self.write(entries + taskstop("one", error, message)))
                self.assertEqual([task["task_id"] for task in pending], ["one", "two"])
        pending = transcript.pending_background_tasks(self.write(entries + taskstop("one")))
        self.assertEqual([task["task_id"] for task in pending], ["two"])

    def test_f09_every_notification_in_one_prompt_closes_its_task(self):
        entries = [launch("first", "sleep 1", "service"), result("first", "one", "human"),
                   launch("second", "aw wait --children", "aw-followup:result"), result("second", "two", "human")]
        combined = "\n".join(notification(task, tool, "note")["message"]["content"]
                             for task, tool in (("one", "first"), ("two", "second")))
        entries.append(user_prompt(combined, "note"))
        self.assertEqual(set(transcript.notified_tasks(entries)), {"one", "two"})
        self.assertEqual(transcript.pending_background_tasks(self.write(entries)), [])

    def write(self, entries, garbage_first=False):
        path = self.tmp / "session.jsonl"
        lines = [json.dumps(entry) for entry in entries]
        if garbage_first:
            lines.insert(0, '{"type": "user", "trunc')
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return str(path)

    def test_pending_until_notification_arrives(self):
        entries = [user_prompt("зроби", HUMAN_PROMPT), launch("toolu_1", "sleep 4", "aw-followup:result"),
                   result("toolu_1", "b1", HUMAN_PROMPT), final("Почав.")]
        pending = transcript.pending_background_tasks(self.write(entries))
        self.assertEqual([task["task_id"] for task in pending], ["b1"])
        self.assertEqual(pending[0]["prompt_id"], HUMAN_PROMPT)
        entries.append(notification("b1", "toolu_1", NOTE_PROMPT))
        self.assertEqual(transcript.pending_background_tasks(self.write(entries)), [])

    def test_pending_task_closes_when_notification_has_attributes(self):
        entries = [launch("toolu_1", "sleep 1", "service"), result("toolu_1", "b1", HUMAN_PROMPT)]
        note = notification("b1", "toolu_1", NOTE_PROMPT)
        body = note["message"]["content"]
        ordinary = transcript.notified_tasks(entries + [note])
        self.assertEqual(ordinary["b1"]["status"], "completed")
        for tag in ('<task-notification source="queue">',
                    """<task-notification\n source='task>queue' status="ready">"""):
            with self.subTest(tag=tag):
                attributed = body.replace("<task-notification>", tag)
                records = entries + [user_prompt(attributed, NOTE_PROMPT)]
                self.assertEqual(transcript.notified_tasks(records), ordinary)
                self.assertEqual(transcript.pending_background_tasks(self.write(records)), [])

        for tag in ("<task-notification-extra>", '<task-notification source="queue"/>'):
            with self.subTest(tag=tag):
                empty = body.replace("<task-notification>", tag)
                self.assertEqual(transcript.notification_blocks(empty), [])

    def test_only_service_completion_closes_a_task(self):
        entries = [launch("call", "sleep 1", "service"), result("call", "one", HUMAN_PROMPT)]
        body = notification("one", "call", NOTE_PROMPT)["message"]["content"]
        for opening in ("<task-notification>", "<task-notification source='queue > client'>"):
            tagged = body.replace("<task-notification>", opening)
            for kind in (None, "human", "task-notification", "unrecognized"):
                for form in (f"Can you explain this log?\n{tagged}", f"\ufeff \t{tagged}"):
                    with self.subTest(opening=opening, kind=kind, form=form):
                        expected_closed = kind == "task-notification" or (kind is None and form.startswith("\ufeff"))
                        record = user_prompt(form, NOTE_PROMPT, origin=kind)
                        path = self.write(entries + [record])
                        self.assertEqual(bool(transcript.pending_background_tasks(path)), not expected_closed)
                        self.assertEqual(bool(transcript.wakeup_tasks({"transcript_path": path})), not expected_closed)

    def test_only_terminal_status_accounts_for_service_completion(self):
        entries = [launch("call", "sleep 1", "service"), result("call", "one", HUMAN_PROMPT)]
        body = notification("one", "call", NOTE_PROMPT)["message"]["content"]
        for status in ("completed", "failed", "stopped", "running", "unknown", ""):
            for kind in (None, "task-notification"):
                with self.subTest(status=status, kind=kind):
                    text = body.replace("<status>completed</status>", f"<status>{status}</status>" if status else "")
                    path = self.write(entries + [user_prompt(text, NOTE_PROMPT, origin=kind)])
                    self.assertEqual(bool(transcript.pending_background_tasks(path)),
                                     status not in ("completed", "failed", "stopped"))

    def test_ambiguous_service_blocks_and_queued_user_quotes_do_not_end_work(self):
        entries = [launch("call", "sleep 1", "service"), result("call", "one", HUMAN_PROMPT)]
        body = notification("one", "call", NOTE_PROMPT)["message"]["content"]
        for text in (body + "\nWhat does this mean?",
                     body.replace("<task-notification>", "<task-notification unverified>"),
                     body.replace("<status>completed</status>", "<unknown><status>completed</status></unknown>"),
                     body.replace("<status>completed</status>", "<status>completed</status><status>running</status>"),
                     body.replace("<status>completed</status>", "<result><status>completed</status></result>")):
            with self.subTest(text=text):
                record = user_prompt(text, NOTE_PROMPT)
                self.assertTrue(transcript.pending_background_tasks(self.write(entries + [record])))
        queued = {"type": "attachment", "origin": {"kind": "human"},
                  "attachment": {"type": "queued_command", "prompt": body, "commandMode": "prompt"}}
        self.assertTrue(transcript.pending_background_tasks(self.write(entries + [queued])))

    def test_wakeup_tasks_keep_distinct_and_missing_ids_with_identical_text(self):
        entries = [launch("first", "sleep 1", "same"), result("first", "one", "human"),
                   launch("second", "sleep 1", "same"), result("second", "ONE", "human")]
        common = {"command": "sleep 1", "description": "same", "status": "running"}
        live = [dict(common, id="one"), dict(common, taskId="ONE"), dict(common), dict(common)]
        event = {"background_tasks": live, "transcript_path": self.write(entries)}
        before = json.loads(json.dumps(event))
        pending = transcript.wakeup_tasks(event)
        self.assertEqual(len(pending), 4)
        self.assertEqual([task["task_id"] for task in pending[:2]], ["one", "ONE"])
        self.assertEqual(pending[2:], live[2:])
        self.assertEqual(event, before)

    def test_wakeup_tasks_keep_launch_metadata_when_the_live_entry_is_sparse(self):
        entries = [launch("use", "aw wait --children", "wait"), result("use", "one", "human")]
        event = {"background_tasks": [{"id": "one", "type": "shell", "status": "running"}],
                 "transcript_path": self.write(entries)}
        before = json.loads(json.dumps(event))
        pending = transcript.wakeup_tasks(event)
        self.assertEqual(len(pending), 1)
        self.assertEqual((pending[0]["command"], pending[0]["description"], pending[0]["type"]),
                         ("aw wait --children", "wait", "shell"))
        self.assertEqual(event, before)

    def test_wakeup_tasks_keep_queued_work_after_the_live_entry_has_finished(self):
        entries = [launch("use", "sleep 1", ""), result("use", "one", "human")]
        event = {"background_tasks": [{"id": "one", "command": "sleep 1", "status": "completed"},
                                      {"id": "service", "type": "service", "status": "running"}],
                 "transcript_path": self.write(entries)}
        pending = transcript.wakeup_tasks(event)
        self.assertEqual([task["task_id"] for task in pending], ["one"])

    def test_subagent_that_went_to_background_is_pending(self):
        call = {"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "tool_use", "id": "toolu_a", "name": "Agent",
             "input": {"prompt": "x", "subagent_type": "general-purpose"}}]}}
        answer = {"type": "user", "promptId": HUMAN_PROMPT,
                  "toolUseResult": {"isAsync": True, "status": "async_launched", "agentId": "a1"},
                  "message": {"role": "user", "content": [
                      {"type": "tool_result", "tool_use_id": "toolu_a", "content": "ok"}]}}
        entries = [user_prompt("зроби", HUMAN_PROMPT), call, answer]
        self.assertEqual([task["task_id"] for task in transcript.pending_background_tasks(self.write(entries))], ["a1"])
        entries.append(notification("a1", "toolu_a", NOTE_PROMPT))
        self.assertEqual(transcript.pending_background_tasks(self.write(entries)), [])

    def test_handback_closes_only_its_async_subagent(self):
        entries = async_agent("agent-call", "a1", HUMAN_PROMPT) + async_agent("other-call", "a2", HUMAN_PROMPT)
        live = [{"id": agent_id, "type": "subagent"} for agent_id in ("a1", "a2")]
        by_call = handback("a1", "agent-call")
        by_call["origin"].pop("from")
        by_call["origin"].pop("senderTaskId")
        by_sender = handback("a1", "different-client-id")
        for end in (by_call, by_sender):
            with self.subTest(origin=end["origin"]):
                path = self.write(entries + [end])
                self.assertEqual([task["task_id"] for task in transcript.pending_background_tasks(path)], ["a2"])
                event = {"transcript_path": path, "background_tasks": live}
                self.assertEqual([task["id"] for task in transcript.wakeup_tasks(event)], ["a2"])

    def test_handback_with_unverified_origin_or_conflicting_ids_keeps_the_tasks(self):
        entries = async_agent("agent-call", "a1", HUMAN_PROMPT) + async_agent("other-call", "a2", HUMAN_PROMPT)
        for origin in ({}, {"kind": "human", "handback": True, "handbackToolUseId": "agent-call"},
                       {"kind": "peer", "handback": "true", "handbackToolUseId": "agent-call"},
                       handback("a1", "other-call")["origin"], handback("unknown", "missing")["origin"]):
            with self.subTest(origin=origin):
                end = dict(handback("a1", "agent-call"), origin=origin)
                path = self.write(entries + [end])
                self.assertEqual([task["task_id"] for task in transcript.pending_background_tasks(path)], ["a1", "a2"])

    def test_failed_or_foreground_calls_are_not_pending(self):
        entries = [user_prompt("зроби", HUMAN_PROMPT), launch("toolu_1", "false", "x"),
                   result("toolu_1", "b1", HUMAN_PROMPT, error=True), launch("toolu_2", "ls", "y", background=False),
                   result("toolu_2", None, HUMAN_PROMPT)]
        self.assertEqual(transcript.pending_background_tasks(self.write(entries)), [])

    def test_unreadable_or_partial_transcript(self):
        self.assertEqual(transcript.records(str(self.tmp / "missing.jsonl")), [])
        path = self.write([user_prompt("зроби", HUMAN_PROMPT)], garbage_first=True)
        self.assertEqual(len(transcript.records(path)), 1)

    def test_prompt_sources(self):
        self.assertEqual(transcript.prompt_source("Привіт"), "human")
        self.assertEqual(transcript.prompt_source("<task-notification>\n<task-id>x</task-id>"), "notification")
        self.assertEqual(transcript.prompt_source("<system-reminder>x"), "other")
        self.assertIsNone(transcript.prompt_source("   "))

    def test_launch_and_its_turn(self):
        entries = [user_prompt("зроби", HUMAN_PROMPT), launch("toolu_1", "agent-workflow wait --children", "wait"),
                   result("toolu_1", "b1", HUMAN_PROMPT), final("Чекаю."), notification("b1", "toolu_1", NOTE_PROMPT)]
        found = transcript.launch_of(entries, tool_use_id="toolu_1")
        self.assertEqual(found["command"], "agent-workflow wait --children")
        prompts = transcript.prompt_records(entries)
        self.assertEqual(prompts[found["prompt_id"]]["source"], "human")
        self.assertEqual(prompts[NOTE_PROMPT]["source"], "notification")
        self.assertEqual(prompts[NOTE_PROMPT]["task_id"], "b1")

    def test_duplicate_tool_use_id_keeps_its_first_launch_and_matching_result(self):
        first = launch("tool-one", "sleep 1", "first")
        second = launch("tool-two", "sleep 2", "second")
        copy = launch("tool-one", "sleep 3", "replayed tool use")
        entries = [first, second, result("tool-one", "task-one", "first-prompt"), copy,
                   result("tool-two", "task-two", "second-prompt")]
        launches = transcript.background_launches(entries)
        self.assertEqual([(call["record_index"], call["task_id"], call["prompt_id"], call["command"])
                          for call in launches], [(0, "task-one", "first-prompt", "sleep 1"),
                                                 (1, "task-two", "second-prompt", "sleep 2")])

    def test_enqueue_and_delivery_represent_one_message_even_with_identical_text(self):
        start = user_prompt("Review the report.", "main", origin="human")
        adjust = "Check the totals too."
        queued = {"type": "queue-operation", "operation": "enqueue", "content": adjust,
                  "timestamp": "2026-10-30T03:00:03.000Z"}
        removed = {"type": "queue-operation", "operation": "remove", "content": adjust,
                   "reason": "absorbed_mid_turn", "commandUuid": "command-queued", "deliveryId": "delivery-queued"}
        joined = {"type": "attachment", "attachment": {"type": "queued_command", "commandMode": "prompt",
                  "source_uuid": "command-queued", "delivery_id": "delivery-queued", "prompt": adjust,
                  "origin": {"kind": "human"}, "timestamp": "2026-10-30T03:00:03.000Z"},
                  "timestamp": "2026-10-30T03:00:03.000Z"}
        entries = [start, queued, removed, joined, joined, dict(queued, timestamp="2026-10-30T03:00:04.000Z")]
        self.assertEqual([index for index, _ in transcript.prompt_entries(entries)], [0, 3, 5])
        self.assertEqual([entry["record_index"] for entry in transcript.turns(entries)], [0])
        self.assertEqual(transcript.turns([start, queued])[0]["joined_by_human_at"], transcript.timestamp(queued))
        self.assertEqual(transcript.prompt_records(entries)["main"]["record_index"], 0)

    def test_dequeued_message_delivered_as_a_user_record_counts_once(self):
        direct = user_prompt("Check totals.", "prompt", origin="human")
        queued = {"type": "queue-operation", "operation": "enqueue", "content": "Check totals."}
        dequeued = {"type": "queue-operation", "operation": "dequeue"}
        entries = [queued, dequeued, direct, user_prompt("Check totals.", "second", origin="human")]
        self.assertEqual([index for index, _ in transcript.prompt_entries(entries)], [2, 3])

    def test_enqueued_completion_remains_pending_until_delivered(self):
        entries = [user_prompt("Review the report.", HUMAN_PROMPT), launch("tool", "sleep 1", "check"),
                   result("tool", "task", HUMAN_PROMPT)]
        delivered = notification("task", "tool", NOTE_PROMPT)
        entries.append({"type": "queue-operation", "operation": "enqueue",
                        "content": delivered["message"]["content"]})
        self.assertEqual([call["task_id"] for call in transcript.pending_background_tasks(self.write(entries))], ["task"])
        entries += [{"type": "queue-operation", "operation": "dequeue"}, delivered]
        self.assertEqual(transcript.pending_background_tasks(self.write(entries)), [])

    def test_notification_fields(self):
        fields = transcript.notification_fields(notification("b9", "toolu_9", "p")["message"]["content"])
        self.assertEqual((fields["task-id"], fields["tool-use-id"], fields["status"]), ("b9", "toolu_9", "completed"))

    def test_last_assistant_text(self):
        entries = [user_prompt("зроби", HUMAN_PROMPT), final("Перше."), final("Друге.")]
        self.assertEqual(transcript.last_assistant_text(entries), "Друге.")
