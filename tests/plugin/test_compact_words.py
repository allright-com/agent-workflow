import copy
import io
import json
import os
import time
from unittest import mock

from tests.plugin.helpers import IsolatedTestCase, ROOT

from agent_workflow import compact_words, config
from agent_workflow.hooks import coordinator
from agent_workflow.hooks.handlers import compaction


FIXTURE = ROOT / "tests" / "plugin" / "fixtures" / "compact-transcript.jsonl"


class CompactWordsTest(IsolatedTestCase):
    def setUp(self):
        super().setUp()
        self.records = [json.loads(line) for line in FIXTURE.read_text(encoding="utf-8").splitlines()]
        self.typed = copy.deepcopy(self.records[0])
        self.queued = copy.deepcopy(self.records[1])
        self.topic = self.make_topic(task="notes-3")
        self.set_role("executor", self.topic, "notes-3")

    def write_transcript(self, records):
        path = self.tmp / "session.jsonl"
        path.write_text("\n".join(json.dumps(record) for record in records) + "\n", encoding="utf-8")
        return str(path)

    def context(self, records=None, **event):
        event = dict(source="compact", transcript_path=self.write_transcript(
            self.records if records is None else records), **event)
        ctx = coordinator.Context(event, event_name="SessionStart")
        return compaction.handle(event, ctx)["context"]

    def test_real_shapes_include_typed_and_mid_turn_human_messages_only(self):
        text = self.context()
        self.assertIn("<human_typed content>", text)
        self.assertIn("<human_queued_mid_turn prompt>", text)
        for record in self.records[2:]:
            with self.subTest(kind=record["_kind"]):
                self.assertNotIn("<" + record["_kind"] + " ", text)
        self.assertIn("машина з журналу сесії, не з підсумку", text)

    def test_timestamp_orders_messages_instead_of_transcript_position(self):
        self.queued["timestamp"] = "2026-10-28T00:00:00Z"
        self.queued["attachment"]["timestamp"] = "2026-10-30T00:34:59Z"
        text = self.context([self.queued, self.typed])
        self.assertLess(text.index("<human_typed content>"), text.index("<human_queued_mid_turn prompt>"))

    def test_queue_timestamp_falls_back_to_record_timestamp(self):
        del self.queued["attachment"]["timestamp"]
        self.assertIsNotNone(compact_words.human_word(self.queued))
        self.queued["timestamp"] = "unknown"
        self.assertIsNone(compact_words.human_word(self.queued))

    def test_local_time_is_printed_with_date_and_minute(self):
        if not hasattr(time, "tzset"):
            self.skipTest("tzset is unavailable")
        try:
            with mock.patch.dict(os.environ, {"TZ": "UTC-02"}):
                time.tzset()
                text = self.context()
                self.assertIn("— 30.10 00:19:", text)
                self.assertIn("— 30.10 02:34:", text)
        finally:
            time.tzset()

    def test_text_is_verbatim_including_whitespace_and_line_breaks(self):
        original = "  Keep this decision.\n\nDo this next.  "
        self.typed["message"]["content"] = original
        self.assertIn("«" + original + "»", self.context([self.typed]))

    def test_text_blocks_are_accepted_but_tool_results_are_not(self):
        self.typed["message"]["content"] = [{"type": "text", "text": "first"},
                                            {"type": "text", "text": "second"}]
        self.assertIn("«first\nsecond»", self.context([self.typed]))
        self.typed["message"]["content"].append({"type": "tool_result", "content": "tool output"})
        self.assertIsNone(compact_words.human_word(self.typed))

    def test_summary_meta_and_sidechain_are_rejected_even_with_human_origin(self):
        for flag in ("isCompactSummary", "isMeta", "isSidechain"):
            with self.subTest(flag=flag):
                record = dict(self.typed, **{flag: True})
                self.assertIsNone(compact_words.human_word(record))
        self.queued["attachment"]["isMeta"] = True
        self.assertIsNone(compact_words.human_word(self.queued))

    def test_missing_fields_and_unknown_shapes_do_not_guess_human_origin(self):
        invalid = [[], None, "human", {"kind": "peer"}, {"kind": "task-notification"}, {}]
        for origin in invalid:
            with self.subTest(origin=origin):
                self.assertIsNone(compact_words.human_word(dict(self.typed, origin=origin)))
        for message in (None, "text", {}, {"role": "assistant", "content": "text"},
                        {"role": "user", "content": [{"type": "image"}]},
                        {"role": "user", "content": [None]}, {"role": "user", "content": []}):
            with self.subTest(message=message):
                self.assertIsNone(compact_words.human_word(dict(self.typed, message=message)))
        for stamp in (None, 0, "unknown", "2026-10-30T00:00:00"):
            with self.subTest(timestamp=stamp):
                self.assertIsNone(compact_words.human_word(dict(self.typed, timestamp=stamp)))
        for attachment in (None, [], {}, {"type": "hook_additional_context"},
                           dict(self.queued["attachment"], commandMode="task-notification")):
            with self.subTest(attachment=attachment):
                self.assertIsNone(compact_words.human_word(dict(self.queued, attachment=attachment)))
        unknown = {"type": "future-prompt", "origin": {"kind": "human"}, "content": "unknown"}
        self.assertNotIn(compact_words.HEADER, self.context([unknown]))

    def test_invalid_json_and_non_object_records_are_ignored(self):
        path = self.write_transcript([self.typed])
        with open(path, "ab") as stream:
            stream.write(b'[]\nnull\n{partial\n\xff\n')
        words = compact_words.recent_words(path, 5)
        self.assertEqual([text for _, text in words], ["<human_typed content>"])

    def test_only_latest_five_are_restored_by_default(self):
        records = []
        for index in range(7):
            record = copy.deepcopy(self.typed)
            record["message"]["content"] = f"decision {index}"
            record["timestamp"] = f"2026-10-30T00:00:{index:02d}Z"
            records.append(record)
        text = self.context(list(reversed(records)))
        self.assertNotIn("decision 1", text)
        self.assertIn("decision 2", text)
        self.assertLess(text.index("decision 2"), text.index("decision 6"))
        os.environ["CLAUDE_PLUGIN_OPTION_COMPACT_HUMAN_MESSAGES"] = "20"
        self.assertIn("decision 0", self.context(records))

    def test_disabled_option_does_not_read_the_transcript(self):
        os.environ["CLAUDE_PLUGIN_OPTION_COMPACT_HUMAN_MESSAGES"] = "0"
        with mock.patch.object(compact_words.transcript, "records") as read:
            text = self.context()
            read.assert_not_called()
        self.assertNotIn(compact_words.HEADER, text)

    def test_option_bounds_and_default(self):
        key = "CLAUDE_PLUGIN_OPTION_COMPACT_HUMAN_MESSAGES"
        self.assertEqual(config.load({})["compact_human_messages"], 5)
        for value in ("0", "20"):
            self.assertEqual(config.load({key: value})["compact_human_messages"], int(value))
        for value in ("-1", "21", "unknown"):
            problems = []
            self.assertEqual(config.load({key: value}, problems)["compact_human_messages"], 5)
            self.assertEqual(len(problems), 1)

    def test_all_roles_receive_words(self):
        for role in ("manager", "executor", "researcher"):
            with self.subTest(role=role):
                self.set_role(role, self.topic, "notes-3")
                self.assertIn("<human_queued_mid_turn prompt>", self.context())

    def test_no_role_and_non_compact_events_never_read_words(self):
        event = {"source": "compact", "transcript_path": str(FIXTURE)}
        with mock.patch.object(compact_words.transcript, "records") as read:
            self.assertIn("підсумок", compaction.handle(
                event, coordinator.Context(event, event_name="PreCompact"))["context"])
            self.assertIsNone(compaction.handle(dict(event, source="startup"),
                                               coordinator.Context(event, event_name="SessionStart")))
            os.environ.pop("AW_ROLE")
            self.assertIsNone(compaction.handle(event, coordinator.Context(event, event_name="SessionStart")))
            read.assert_not_called()

    def test_no_transcript_or_unknown_format_preserves_state_recovery(self):
        state = self.topic / "records" / "state" / "notes-3.md"
        state.parent.mkdir(parents=True)
        state.write_text("Next action: check the saved artifact.", encoding="utf-8")
        event = {"source": "compact"}
        expected = compaction.handle(event, coordinator.Context(event, event_name="SessionStart"))
        for path in (None, "", 42, "missing.jsonl", str(self.tmp)):
            event["transcript_path"] = path
            self.assertEqual(compaction.handle(event, coordinator.Context(event, event_name="SessionStart")), expected)
        self.assertEqual(self.context([{"type": "unknown"}]), expected["context"])
        self.assertIn("Next action", expected["context"])

    def test_long_message_has_prefix_original_length_and_second_precision_pointer(self):
        self.typed["message"]["content"] = "a" * 1200
        text = self.context([self.typed])
        self.assertIn("«" + "a" * 500 + "»", text)
        self.assertNotIn("a" * 501, text)
        when, _ = compact_words.human_word(self.typed)
        self.assertIn(f"[усього 1200 знаків — у журналі сесії, {when:%d.%m %H:%M:%S}]", text)

    def test_short_message_fits_without_a_truncation_marker(self):
        word = compact_words.human_word(self.typed)
        text = compact_words.fit_words([word], len(compact_words.HEADER) + 50)
        self.assertIn("<human_typed content>", text)
        self.assertNotIn("усього", text)

    def test_shared_cap_includes_role_state_and_words(self):
        state = self.topic / "records" / "state" / "notes-3.md"
        state.parent.mkdir(parents=True)
        state.write_text("Saved disk state.\n" + "state " * 1000, encoding="utf-8")
        records = []
        for index in range(5):
            record = copy.deepcopy(self.typed)
            record["message"]["content"] = f"decision {index} " + "x" * 2000
            record["timestamp"] = f"2026-10-30T00:00:{index:02d}Z"
            records.append(record)
        event = {"source": "compact", "session_id": "current-session",
                 "transcript_path": self.write_transcript(records)}
        for cap in (500, 1000, 2000, 6000):
            with self.subTest(cap=cap):
                os.environ["CLAUDE_PLUGIN_OPTION_CONTEXT_CAP_CHARS"] = str(cap)
                out = io.StringIO()
                self.assertEqual(coordinator.main(["coordinator.py", "SessionStart"],
                                 stdin=io.StringIO(json.dumps(event)), stdout=out), 0)
                text = json.loads(out.getvalue())["hookSpecificOutput"]["additionalContext"]
                self.assertLessEqual(len(text), cap)
                if cap == 6000:
                    self.assertIn("роль — виконавець", text)
                    self.assertIn("Saved disk state.", text)
                    self.assertIn("decision 0", text)
                    self.assertIn("decision 4", text)
                    self.assertIn("усього 2011 знаків", text)
                    self.assertNotIn("перевищено ліміт довжини підказки", text)
        journal = next((self.tmp / "state" / "logs").glob("hooks-*.jsonl")).read_text(encoding="utf-8")
        self.assertNotIn("decision 4", journal)

    def test_tight_word_budget_keeps_the_newest_message(self):
        older = compact_words.human_word(self.typed)
        newest = compact_words.human_word(self.queued)
        text = compact_words.fit_words([older, newest], len(compact_words.HEADER) + 52)
        self.assertNotIn("<human_typed content>", text)
        self.assertIn("<human_queued_mid_turn prompt>", text)

    def test_known_secret_formats_are_replaced_before_clipping(self):
        private = "-----" + "BEGIN RSA PRIVATE " + "KEY-----\nprivate-material\n-----END RSA PRIVATE KEY-----"
        secrets = [
            ("Anthropic", "sk-" + "ant-" + "A" * 30),
            ("OpenAI", "sk-" + "proj-" + "B" * 30),
            ("GitHub", "gh" + "p_" + "C" * 30),
            ("GitHub", "github_" + "pat_" + "D" * 30),
            ("Google API", "AI" + "za" + "E" * 35),
            ("AWS access key ID", "AKIA" + "F" * 16),
            ("AWS access key ID", "ASIA" + "G" * 16),
            ("Slack", "xo" + "xb-" + "H" * 30),
            ("JWT", "eyJ" + "a" * 10 + "." + "b" * 10 + "." + "c" * 10),
            ("приватний ключ", private),
        ]
        for kind, secret in secrets:
            with self.subTest(kind=kind):
                self.typed["message"]["content"] = secret + " " + "x" * 1000
                text = self.context([self.typed])
                self.assertNotIn(secret, text)
                self.assertIn(f"[секрет: {kind}, {len(secret)} знаків]", text)

    def test_named_aws_secret_values_and_incomplete_private_keys_are_redacted(self):
        value = "aB/1" * 10
        for name in ("AWS_SECRET_ACCESS_KEY", "aws_session_token"):
            text = compact_words.redact_secrets(f'{name}="{value}"')
            self.assertNotIn(value, text)
            self.assertIn("[секрет: AWS, 40 знаків]", text)
        private = "-----" + "BEGIN PRIVATE " + "KEY-----\nprivate-material"
        self.assertNotIn("private-material", compact_words.redact_secrets(private))
