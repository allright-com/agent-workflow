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

    def test_notification_fields(self):
        fields = transcript.notification_fields(notification("b9", "toolu_9", "p")["message"]["content"])
        self.assertEqual((fields["task-id"], fields["tool-use-id"], fields["status"]), ("b9", "toolu_9", "completed"))

    def test_last_assistant_text(self):
        entries = [user_prompt("зроби", HUMAN_PROMPT), final("Перше."), final("Друге.")]
        self.assertEqual(transcript.last_assistant_text(entries), "Друге.")
