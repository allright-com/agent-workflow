import io
import json
import os
import shlex
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from itertools import product
from unittest import mock

from tests.plugin.helpers import IsolatedTestCase
from tests.records.support import APOSTROPHES, COLON_SPACES

from agent_workflow.hooks import coordinator
from agent_workflow.hooks.handlers import brief_reread


TASK = "report-1"
SESSION = "11111111-1111-4111-8111-111111111111"
BOUNDARY = {"type": "system", "subtype": "compact_boundary", "compactMetadata": {"trigger": "auto"}}
CARD = "Перша дія після стиснення — прочитай цілком своє доручення"
DENIAL = "Після стиснення перша дія — прочитай цілком своє доручення"
STAMP = "2026-01-15T18:19:20Z"


class CompactionCase(IsolatedTestCase):
    def setUp(self):
        super().setUp()
        self.topic = self.make_topic(name="sample topic", task=TASK)
        self.brief = self.topic / "records" / TASK / "brief.md"
        self.log = self.tmp / "session.jsonl"
        self.log.touch()

    def append(self, *records):
        with self.log.open("a", encoding="utf-8") as stream:
            for record in records:
                stream.write(json.dumps(record) + "\n")

    def run_hook(self, name, **fields):
        event = dict({"hook_event_name": name, "session_id": SESSION, "transcript_path": str(self.log),
                      "cwd": str(self.topic)}, **fields)
        out = io.StringIO()
        self.assertEqual(coordinator.main(["coordinator.py", name], stdin=io.StringIO(json.dumps(event)), stdout=out), 0)
        return json.loads(out.getvalue())["hookSpecificOutput"] if out.getvalue() else {}

    def compact(self, **fields):
        return self.run_hook("SessionStart", **dict({"source": "compact"}, **fields)).get("additionalContext", "")


class RereadTest(CompactionCase):
    def setUp(self):
        super().setUp()
        self.work = self.topic / "work" / TASK
        self.work.mkdir(parents=True)
        self.set_role("executor", self.topic, TASK, session=SESSION)
        self.append(BOUNDARY)

    def arm(self, **fields):
        self.assertTrue(self.compact(**fields).startswith(CARD))
        markers = list((self.tmp / "state" / "brief-reread").glob("*.json"))
        self.assertEqual(len(markers), 1)
        return markers[0]

    def pre(self, name="Bash", fields=None, **event):
        return self.run_hook("PreToolUse", tool_name=name,
                             tool_input=fields if fields is not None else {"command": "pwd"}, **event)

    def denied(self, name="Bash", fields=None, **event):
        result = self.pre(name, fields, **event)
        self.assertEqual(result.get("permissionDecision"), "deny", result)
        self.assertIn(f"{DENIAL} `{self.brief}`", result["permissionDecisionReason"])

    def use(self, name, call_id, fields, **record):
        return dict({"type": "assistant", "cwd": str(self.topic), "message": {"content": [
            {"type": "tool_use", "id": call_id, "name": name, "input": fields},
        ]}}, **record)

    def result(self, call_id, **fields):
        return {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": call_id,
             "content": self.brief.read_text(encoding="utf-8"), **fields},
        ]}}

    def read(self, call_id, file, content=None, **fields):
        if content is None:
            first = file["startLine"] - 1
            lines = self.brief.read_text(encoding="utf-8").splitlines(keepends=True)
            content = "".join(lines[first:first + file["numLines"]])
        fields = dict(file_path=str(self.brief), **fields)
        self.assertEqual(self.pre("Read", fields, tool_use_id=call_id), {})
        result = self.result(call_id, content=content)
        result["toolUseResult"] = {"type": "text", "file": file}
        self.append(self.use("Read", call_id, fields), result)

    def test_card_first_and_mutating_tools_wait_in_both_task_roles(self):
        for role in ("executor", "researcher"):
            with self.subTest(role=role):
                self.set_role(role, self.topic, TASK, session=SESSION)
                self.assertNotIn(CARD, self.compact(source="startup"))
                self.assertEqual(self.pre(), {})
                self.arm(agent_type="task-reader")
                for name in ("Read", "Grep", "Glob", "WebSearch"):
                    self.assertEqual(self.pre(name, {}), {})
                self.denied("Bash", {"command": "pwd"})
                self.denied("Edit", {"file_path": str(self.work / "output.md")})
                self.denied("Write", {"file_path": str(self.work / "output.md")})
                self.denied("NotebookEdit", {"notebook_path": str(self.work / "output.ipynb")})
                self.denied("mcp__sample__get", {})
                self.assertEqual(self.pre(), {})

    def test_latest_boundary_and_successful_unbounded_read(self):
        target = {"file_path": str(self.brief)}
        self.append(self.use("Read", "previous", target), self.result("previous"), BOUNDARY)
        marker = self.arm()
        self.denied()
        for label, fields in (("offset", dict(target, offset=0)), ("limit", dict(target, limit=9999)),
                              ("sidechain", target), ("wrong", {"file_path": str(self.topic / "topic.md")})):
            self.append(self.use("Read", label, fields, isSidechain=label == "sidechain"), self.result(label))
        self.denied()
        self.append(self.use("Read", "failed", target), self.result("failed", is_error=True))
        self.denied()
        self.append(self.use("Read", "current", target))
        self.denied()
        self.append(self.result("current"))
        self.assertEqual(self.pre(), {})
        self.assertFalse(marker.exists())

    def test_truncated_unbounded_read_reports_missing_lines_and_accepts_complete_chunks(self):
        self.brief.write_text("line\n" * 2003, encoding="utf-8")
        marker = self.arm()
        self.read("page-one", {"startLine": 1, "numLines": 2000, "totalLines": 2003})
        result = self.pre()
        self.assertEqual(result.get("permissionDecision"), "deny", result)
        self.assertIn("2001–2003", result["permissionDecisionReason"])
        self.assertIn("частинами", result["permissionDecisionReason"])
        self.assertIn("`cat`", result["permissionDecisionReason"])
        self.read("page-three", {"startLine": 2003, "numLines": 1, "totalLines": 2003},
                  offset=2003, limit=1)
        result = self.pre()
        self.assertEqual(result.get("permissionDecision"), "deny", result)
        self.assertIn("2001–2002", result["permissionDecisionReason"])
        self.read("page-two", {"startLine": 2001, "numLines": 2, "totalLines": 2003},
                  offset=2001, limit=2)
        self.assertEqual(self.pre(), {})
        self.assertFalse(marker.exists())

    def test_truncation_flag_keeps_gate_until_a_complete_result(self):
        self.brief.write_text("a\nb\nc\nd\n", encoding="utf-8")
        self.arm()
        self.read("truncated", {"startLine": 1, "numLines": 4, "totalLines": 4, "truncated": True})
        result = self.pre()
        self.assertEqual(result.get("permissionDecision"), "deny", result)
        self.assertIn("1–4", result["permissionDecisionReason"])
        command = f"cat -- {shlex.quote(str(self.brief))}"
        self.assertEqual(self.pre(fields={"command": command}), {})
        self.denied()
        self.append(self.use("Bash", "full-cat", {"command": command}), self.result("full-cat"))
        self.assertEqual(self.pre(), {})

    def test_read_reminders_require_every_current_numbered_line(self):
        self.brief.write_text("a\nb\nc\nd\n", encoding="utf-8")
        full = {"startLine": 1, "numLines": 4, "totalLines": 4}
        numbered = "     1→a\n     2→b\n     3→c\n     4→d"
        reminder = "<system-reminder>\nSome tool guidance.\n</system-reminder>"
        additions = (reminder, reminder.replace("<system-reminder>", '<system-reminder source="a>b">'),
                     f"{reminder}\n\n{reminder}")
        for addition, split, complete in product(additions, (False, True), (False, True)):
            with self.subTest(addition=addition, split=split, complete=complete):
                self.append(BOUNDARY)
                marker = self.arm()
                lines = numbered if complete else numbered.rsplit("\n", 1)[0]
                content = ([{"type": "text", "text": lines}, {"type": "text", "text": addition}]
                           if split else f"{lines}\n\n{addition}")
                self.read("r", dict(full, numLines=4 if complete else 3), content=content)
                if complete:
                    self.assertEqual(self.pre(), {})
                    self.assertFalse(marker.exists())
                else:
                    self.denied()
                    self.assertTrue(marker.exists())

    def test_read_rejects_ambiguous_suffix_and_truncation_flags(self):
        self.brief.write_text("a\nb", encoding="utf-8")
        full = {"startLine": 1, "numLines": 2, "totalLines": 2}
        numbered = "1→a\n2→b"
        reminder = "<system-reminder>Tool guidance.</system-reminder>"
        for metadata, content in (
            (full, f"1→a\n2→old\n{reminder}"),
            (full, f"{numbered}\n<system-reminder>Unclosed"),
            (full, f"{numbered}\n<system-reminder-extra/>"),
            (full, f"{numbered}\n{reminder}\nunexpected trailing line"),
            (full, f"{numbered}\n<system-reminder/>"),
            (full, f"{numbered}\n<persisted-output>Preview</persisted-output>"),
            (full, f"{numbered}\n<truncated-output>Preview</truncated-output>"),
            (dict(full, truncatedByTokenCap=True), f"{numbered}\n{reminder}"),
        ):
            with self.subTest(metadata=metadata, content=content):
                self.append(BOUNDARY)
                self.arm()
                self.read("r", metadata, content=content)
                self.denied()

    def test_truncation_markers_at_the_start_of_visible_read_results(self):
        self.brief.write_text("a\nb\nc\nd\n", encoding="utf-8")
        full = {"startLine": 1, "numLines": 4, "totalLines": 4, "content": "a\nb\nc\nd\n"}
        for tag in ("persisted-output", "truncated-output"):
            for prefix in ("", "\n \t", "\n ```xml\n  ", "~~~\n"):
                preview = prefix + f"<{tag}>\nPreview: a\n</{tag}>"
                for content in (preview, [{"type": "text", "text": preview}]):
                    with self.subTest(tag=tag, prefix=prefix, as_block=isinstance(content, list)):
                        self.append(BOUNDARY)
                        self.arm()
                        self.read("preview", full, content=content)
                        self.denied()
                        self.read("full", full, content="     1→a\n     2→b\n     3→c\n     4→d")
                        self.assertEqual(self.pre(), {})
        block = {"type": "text", "text": "a\nb\nc\nd", "truncated": True}
        self.assertTrue(brief_reread.truncated_result({"content": [block]}, {}, full))
        self.assertTrue(brief_reread.truncated_result(
            {"content": '  <persisted-output source="read">'}, {}, full))
        self.assertTrue(brief_reread.truncated_result({"content": ""}, {}, dict(full, truncatedByTokenCap=True)))
        self.assertFalse(brief_reread.truncated_result({"content": "<persisted-output-example>"}, {}, {}))

    def test_assignment_edit_resets_partial_reads_even_with_the_same_line_count_and_mtime(self):
        for changed_line in (0, 3):
            for checked_between_parts in (False, True):
                with self.subTest(changed_line=changed_line, checked_between_parts=checked_between_parts):
                    self.brief.write_text("a\nb\nc\nd\n", encoding="utf-8")
                    self.append(BOUNDARY)
                    marker = self.arm()
                    start = {"startLine": 1, "numLines": 2, "totalLines": 4}
                    end = dict(start, startLine=3)
                    self.read("before-edit", start, limit=2)
                    if checked_between_parts:
                        self.denied()
                    stat = self.brief.stat()
                    lines = ["a", "b", "c", "d"]
                    lines[changed_line] = "changed"
                    self.brief.write_text("\n".join(lines) + "\n", encoding="utf-8")
                    os.utime(self.brief, ns=(stat.st_atime_ns, stat.st_mtime_ns))

                    self.read("end-after-edit", end, offset=3, limit=2)
                    refusal = self.pre()
                    self.assertEqual(refusal.get("permissionDecision"), "deny", refusal)
                    self.assertIn("1–2", refusal["permissionDecisionReason"])
                    self.read("start-after-edit", start, limit=2)
                    self.assertEqual(self.pre(), {})
                    self.assertFalse(marker.exists())

    def test_full_read_and_cat_must_show_the_current_assignment(self):
        for name in ("Read", "Bash"):
            with self.subTest(name=name):
                self.brief.write_text("old\n", encoding="utf-8")
                self.append(BOUNDARY)
                self.arm()
                fields = ({"file_path": str(self.brief)} if name == "Read" else
                          {"command": f"cat -- {shlex.quote(str(self.brief))}"})
                self.append(self.use(name, "old", fields), self.result("old"))
                self.brief.write_text("new\n", encoding="utf-8")
                self.denied()
                self.append(self.use(name, "new", fields), self.result("new"))
                self.assertEqual(self.pre(), {})

    def test_connector_allow_waits_for_the_brief_reread(self):
        tool = "mcp__sample__update_item"
        os.environ["CLAUDE_PLUGIN_OPTION_MCP_ALLOW"] = tool
        self.assertEqual(self.pre(tool, {}).get("permissionDecision"), "allow")
        self.arm()
        self.denied(tool, {})
        self.append(self.use("Read", "brief", {"file_path": str(self.brief)}), self.result("brief"))
        self.assertEqual(self.pre(tool, {}).get("permissionDecision"), "allow")

    def test_standalone_cat_can_read_but_other_shell_commands_keep_waiting(self):
        marker = self.arm()
        command = f"cat -- {shlex.quote(str(self.brief))}"
        self.denied(fields={"command": command + " | head -1"})
        self.denied(fields={"command": command + " && pwd"})
        self.denied(fields={"command": f"cat {self.brief.name}"})
        self.assertEqual(self.pre(fields={"command": command}), {})
        self.append(self.use("Bash", "cat", {"command": command}))
        self.denied()
        self.append(self.result("cat"))
        self.assertEqual(self.pre("mcp__sample__get", {}).get("permissionDecision"), "allow")
        self.assertFalse(marker.exists())

    def test_subagent_can_share_the_parent_session_id_without_the_card_or_denial(self):
        self.arm()
        subagent = {"agent_id": "agent-01", "agent_type": "task-reader"}
        self.assertNotIn(CARD, self.compact(**subagent))
        self.assertEqual(self.pre(**subagent), {})
        self.denied()
        other_session = "22222222-2222-4222-8222-222222222222"
        self.assertNotIn(CARD, self.compact(session_id=other_session, **subagent))
        self.assertEqual(len(list((self.tmp / "state" / "brief-reread").glob("*.json"))), 1)

    def test_faults_in_the_gate_allow_the_action_even_with_a_live_marker(self):
        self.arm()
        self.denied()
        # The real coordinator still runs the other guards on the same event.
        reread = next(module for module in coordinator.discover()[0] if module.__name__.endswith(".brief_reread"))
        with mock.patch.object(reread, "after_compaction", side_effect=RuntimeError("cannot read log")):
            self.assertEqual(self.pre(), {})
        self.denied()

    def test_stale_and_unreadable_markers_are_discarded(self):
        for problem in ("stale", "nonfinite", "invalid-json"):
            with self.subTest(problem=problem):
                marker = self.arm()
                self.denied()
                original = json.loads(marker.read_text(encoding="utf-8"))
                original["created"] = time.time() - 45 * 60 - 1 if problem == "stale" else float("nan")
                marker.write_text("{" if problem == "invalid-json" else json.dumps(original), encoding="utf-8")
                self.assertEqual(self.pre(), {})
                self.assertFalse(marker.exists())

    def test_missing_assignment_log_or_boundary_releases_the_gate(self):
        marker = self.arm()
        self.denied()
        self.assertEqual(self.pre(transcript_path=str(self.tmp / "missing.jsonl")), {})
        self.assertFalse(marker.exists())

        marker = self.arm()
        self.append({"type": "user", "content": {"subtype": "compact_boundary"}, "padding": "x" * (8 << 20)})
        self.assertEqual(self.pre(), {})
        self.assertFalse(marker.exists())

        marker = self.arm()
        self.brief.unlink()
        self.assertEqual(self.pre(), {})
        self.assertFalse(marker.exists())
        self.assertNotIn(CARD, self.compact())

    def test_parallel_requests_have_five_denials_and_then_release(self):
        marker = self.arm()
        with ThreadPoolExecutor(max_workers=8) as workers:
            outcomes = list(workers.map(lambda _: self.pre("mcp__sample__get", {}), range(8)))
        self.assertEqual([answer.get("permissionDecision") for answer in outcomes].count("deny"), 5)
        self.assertFalse(marker.exists())


def finding(source, threat, limit, closure=""):
    return (f"### Зауваження ревʼю\nДжерело: {source}\nЗагроза: {threat}\nМежа обіцянки: {limit}\n"
            f"{closure}\n")


class RecoveryTest(CompactionCase):
    def setUp(self):
        super().setUp()
        self.set_role("manager", self.topic, session=SESSION)

    def human_message(self, text):
        self.append({"type": "user", "origin": {"kind": "human"}, "timestamp": STAMP,
                     "message": {"role": "user", "content": text}})

    def test_manager_recovers_written_findings_even_if_the_summary_claims_closure(self):
        kept = finding("review.md#reader", "duplicate rows", "current report only")
        fenced = "```md\nЗакрито: [evidence](example.md)\n" + finding("example", "example only", "example only") + "```\n"
        closed = finding("review.md#writer", "stale count", "one reader", "Закрито: [доказ](checks.md)")
        empty = finding("review.md#order", "wrong order", "manual sort", "Закрито:   ")
        self.brief.write_text(kept + fenced + closed + empty, encoding="utf-8")
        self.append({"type": "user", "isCompactSummary": True, "message": {"role": "user", "content": "All fixed."}})
        restored = self.compact()
        self.assertIn("records/report-1/brief.md:1", restored)
        self.assertIn("Джерело: review.md#reader · Загроза: duplicate rows · Межа обіцянки: current report only", restored)
        self.assertIn("wrong order", restored)
        self.assertNotIn("stale count", restored)
        self.assertNotIn("example only", restored)
        self.assertNotIn("duplicate rows", self.compact(source="resume"))

        resolved = empty.replace("Закрито:   ", "Закрито: [доказ сортування](checks.md)")
        self.brief.write_text(kept + fenced + closed + resolved, encoding="utf-8")
        restored = self.compact()
        self.assertIn("duplicate rows", restored)
        self.assertNotIn("wrong order", restored)
        self.set_role("researcher", self.topic, TASK, session=SESSION)
        self.assertNotIn("duplicate rows", self.compact())

    def test_review_closure_needs_an_evidence_pointer(self):
        (self.brief.parent / "checks.txt").write_text("3\n", encoding="utf-8")
        (self.brief.parent / "check results.txt").write_text("3\n", encoding="utf-8")
        for proof, open_review in (("ще ні", True), ("—", True), ("виправлено", True), ("2/3", True),
                                   ("[доказ](<шлях>)", True), ("[доказ](...)", True), ("[доказ](TODO)", True),
                                   ("[доказ](checks.md)", False), ("[акт](#рішення)", False), ("[звіт](results)", False),
                                   ("[доказ](<check results.md>)", False), ("`check results.txt`", False),
                                   ("`checks.txt:1`", False), ("checks.txt", False), ("checks.md", True),
                                   ("a1b2c3d", True), ("коміт a1b2c3d", True), ("акт checks.txt", True)):
            with self.subTest(proof=proof):
                self.brief.write_text(finding("review.md", "duplicate rows", "one report", f"Закрито: {proof}"),
                                      encoding="utf-8")
                self.assertEqual("duplicate rows" in self.compact(), open_review)

    def test_open_review_survives_heading_and_closure_label_variants(self):
        (self.brief.parent / "checks.md").write_text("доказ\n", encoding="utf-8")
        closed = finding("review.md", "stale count", "one report", "Закрито: [доказ](checks.md)")
        for apostrophe, space, ending in product(APOSTROPHES, COLON_SPACES, ("", " ###", " #", ":")):
            with self.subTest(apostrophe=apostrophe, space=space, ending=ending):
                opened = finding("review.md", "duplicate rows", "one report", f"Закрито{space}: ще ні")
                opened = opened.replace("### Зауваження ревʼю", f"### Зауваження  рев{apostrophe}ю{ending}")
                self.brief.write_text(closed + opened, encoding="utf-8")
                restored = self.compact()
                self.assertIn("duplicate rows", restored)
                self.assertNotIn("stale count", restored)
                self.assertNotIn("Відкритих зауважень ревʼю немає", restored)
                self.brief.write_text(closed + opened.replace("ще ні", "`checks.md:3`"), encoding="utf-8")
                self.assertIn("Відкритих зауважень ревʼю немає", self.compact())

    def test_open_closure_status_wins_over_a_pointer(self):
        (self.brief.parent / "checks.md").write_text("доказ\n", encoding="utf-8")
        for status in ("ще ні", "НІ", "н/д", "—", "–", "-", "немає", "не перевірено", "так/ні",
                       "ще не закрито", "не закрито", "відкрито", "не пройшло"):
            for proof in (status, f"{status}, checks.md", f"checks.md — {status}",
                          f"{status} [доказ](checks.md)", f"[{status}](checks.md)"):
                with self.subTest(proof=proof):
                    review = finding("review.md", "duplicate rows", "one report", f"Закрито: {proof}")
                    self.brief.write_text(review, encoding="utf-8")
                    self.assertIn("duplicate rows", self.compact())
        review = finding("review.md", "duplicate rows", "one report", "Закрито: `checks.md` (ще ні)")
        self.brief.write_text(review, encoding="utf-8")
        self.assertIn("duplicate rows", self.compact())

    def test_only_one_plain_closure_field_can_close_a_finding(self):
        correct = "Закрито: [доказ](checks.md)"
        cases = ((f"- {correct}", 5), (f"\u00a0{correct}", 5), (f"\t{correct}", 5),
                 (correct.replace("Закрито:", "**Закрито:**"), 5),
                 (f"Закрито: ще ні\n{correct}", 6), (f"{correct}\n- Закрито: ще ні", 6),
                 (f"{correct}\n{correct}", 6))
        for closure, number in cases:
            with self.subTest(closure=closure):
                self.brief.write_text(finding("review.md", "duplicate rows", "one report", closure), encoding="utf-8")
                restored = self.compact()
                self.assertIn("duplicate rows", restored)
                self.assertIn(f'Не розпізнано "Закрито:" у рядку {number}', restored)
                self.assertNotIn("Відкритих зауважень ревʼю немає", restored)

    def test_after_compact_reports_when_the_last_review_finding_is_closed(self):
        closed = "Відкритих зауважень ревʼю немає"
        self.assertNotIn(closed, self.compact())
        review = finding("review.md", "duplicate rows", "one report")
        self.brief.write_text(review, encoding="utf-8")
        self.assertIn("duplicate rows", self.compact())
        with self.brief.open("a", encoding="utf-8") as stream:
            stream.write("Закрито: [доказ](checks.md)\n")
        restored = self.compact()
        self.assertIn(closed, restored)
        self.assertNotIn("duplicate rows", restored)

    def test_tight_cap_keeps_review_and_saved_message_pointers(self):
        os.environ["CLAUDE_PLUGIN_OPTION_SAVE_PASTES"] = "true"
        self.brief.write_text(finding("review.md", "duplicate rows", "current report"), encoding="utf-8")
        message = "abcd" * 901
        saved = self.run_hook("UserPromptSubmit", prompt=message)["additionalContext"]
        path = next((self.topic / "input" / "pastes").glob("*.md"))
        relative = path.relative_to(self.topic)
        self.assertIn(str(relative), saved)
        self.assertEqual(path.read_text(encoding="utf-8"), message)
        self.human_message(message)
        self.assertIn("«" + message[:500] + "»", self.compact())

        os.environ["CLAUDE_PLUGIN_OPTION_CONTEXT_CAP_CHARS"] = "500"
        restored = self.compact()
        when = datetime.fromisoformat(STAMP.replace("Z", "+00:00")).astimezone()
        self.assertLessEqual(len(restored), 500)
        self.assertIn("Джерело: review.md · Загроза: duplicate rows · Межа обіцянки: current report", restored)
        self.assertIn(f"[усього {len(message)} знаків — у журналі сесії, {when:%d.%m %H:%M:%S}, "
                      f"збережена вставка `{relative}`]", restored)
        self.assertNotIn(message[:500], restored)

    def test_saved_path_exists_only_when_the_saved_copy_is_available(self):
        os.environ["CLAUDE_PLUGIN_OPTION_SAVE_PASTES"] = "true"
        message = "word " * 640
        self.run_hook("UserPromptSubmit", prompt=message)
        saved = next((self.topic / "input" / "pastes").glob("*.md"))
        relative = str(saved.relative_to(self.topic))
        self.human_message(message)
        self.assertIn(relative, self.compact())

        os.environ["CLAUDE_PLUGIN_OPTION_SAVE_PASTES"] = "false"
        self.assertNotIn(relative, self.compact())
        os.environ["CLAUDE_PLUGIN_OPTION_SAVE_PASTES"] = "true"
        saved.unlink()
        restored = self.compact()
        self.assertNotIn(relative, restored)
        self.assertIn("усього 3200 знаків — у журналі сесії", restored)

    def test_review_overflow_points_to_the_records(self):
        for number in range(1, 6):
            relative = self.topic / "records" / f"report-{number}" / "brief.md"
            relative.parent.mkdir(exist_ok=True)
            relative.write_text(finding(f"review.md#{number}", "details " * 100, "current report"), encoding="utf-8")
        os.environ["CLAUDE_PLUGIN_OPTION_CONTEXT_CAP_CHARS"] = "500"
        restored = self.compact()
        self.assertIn("records/report-1/brief.md:1", restored)
        self.assertIn("Ще 4 у дорученнях в `records/`.", restored)
        self.assertLessEqual(len(restored), 500)
