"""Ask task roles to reread their assignment after compaction before changing anything."""
from __future__ import annotations

import fcntl
import hashlib
import json
import re
import time
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Optional

from agent_workflow import paths, transcript
from agent_workflow.hooks import shell
from agent_workflow.records.documents import revision
from agent_workflow.records.storage import read_bytes

EVENTS = ("SessionStart", "PreToolUse")
ORDER = 5
# An import failure must leave the other guards in charge.
KIND = "advisory"

MARKER_TTL = 45 * 60
MAX_DENIALS = 5
SCAN_BYTES = 8 << 20
TOOLS = {"Bash", "Edit", "Write", "NotebookEdit"}
PREVIEW = re.compile(r"\s*(?:(?:`{3,}|~{3,})[^\n]*\n\s*)?<(?:persisted|truncated)-output(?=[ \t\r\n]|/?>)")
LINE_NUMBER = re.compile(r" *([1-9][0-9]*)(?:\t→?|→)")


def handle(event: dict, ctx):
    try:
        if ctx.role not in ("executor", "researcher") or event.get("agent_id"):
            return None
        session_id = event.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            return None
        name = hashlib.sha256(session_id.encode("utf-8")).hexdigest()
        marker = ctx.state_dir / "brief-reread" / f"{name}.json"
        if ctx.event_name == "SessionStart" and event.get("source") == "compact":
            return arm(marker, event, ctx)
        tool = event.get("tool_name", "")
        if (ctx.event_name == "PreToolUse" and marker.is_file()
                and (tool == "Read" or tool in TOOLS or tool.startswith("mcp__"))):
            with marker_lock(marker.parent):
                return check(marker, event)
    except Exception:
        # Rereading is a recovery aid. Storage and transcript failures must allow the tool through.
        return None
    return None


@contextmanager
def marker_lock(directory: Path):
    with (directory / ".lock").open("a") as lock:
        deadline = time.monotonic() + 1
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)
        yield


def arm(marker: Path, event: dict, ctx):
    if ctx.topic_root is None or not paths.valid_task_id(ctx.task):
        return None
    brief = paths.TaskPaths(ctx.topic_root, ctx.task).brief.resolve()
    if not brief.is_file() or not transcript_path(event):
        return None
    marker.parent.mkdir(parents=True, exist_ok=True)
    with marker_lock(marker.parent):
        now = time.time()
        for old in marker.parent.glob("*.json"):
            with suppress(OSError):
                if now - old.stat().st_mtime > MARKER_TTL:
                    old.unlink()
        paths.atomic_write_json(marker, {"brief": str(brief), "created": now, "denials": 0,
                                         "revision": revision(read_bytes(brief)[0])})
    return {"context": (f"Перша дія після стиснення — прочитай цілком своє доручення `{brief}` через Read без offset "
                        "і limit. До цього брамка відхиляє команди, правки й дії через конектори.")}


def transcript_path(event: dict):
    value = event.get("transcript_path")
    return value if isinstance(value, str) and value and Path(value).is_file() else None


def check(marker: Path, event: dict):
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
        brief, created, denials = Path(data["brief"]), data["created"], data["denials"]
        valid = (brief.is_absolute() and type(created) in (float, int) and 0 <= time.time() - created <= MARKER_TTL
                 and type(denials) is int and 0 <= denials < MAX_DENIALS
                 and ("read_ids" not in data or isinstance(data["read_ids"], list)))
    except (OSError, ValueError, KeyError, TypeError):
        valid = False
    if not valid or not brief.is_file():
        marker.unlink(missing_ok=True)
        return None

    cwd = Path(event.get("cwd") or Path.cwd())
    tool, fields = event["tool_name"], event.get("tool_input") or {}
    call_id = event.get("tool_use_id")
    if tool == "Read" and (not isinstance(call_id, str) or not is_brief(fields.get("file_path"), brief, cwd)):
        return None

    content, _ = read_bytes(brief)
    current = revision(content)
    changed = data.get("revision") != current
    if changed:
        # A fragment can still match after an edit elsewhere. Require new calls for a new revision.
        data.update(revision=current, read_ids=[])
    read_ids = data.get("read_ids")
    if tool == "Read":
        if read_ids is not None and call_id not in read_ids:
            read_ids.append(call_id)
            paths.atomic_write_json(marker, data)
        return None

    log = transcript_path(event)
    records = after_compaction(log) if log else None
    complete, unread = ((True, "") if records is None
                        else finished_read(records, brief, cwd, content, read_ids))
    if complete and (records is None or content == read_bytes(brief)[0]):
        marker.unlink(missing_ok=True)
        return None
    if tool == "Bash" and whole_cat(fields, brief, cwd):
        if changed:
            paths.atomic_write_json(marker, data)
        return None

    data["denials"] = denials + 1
    paths.atomic_write_json(marker, data)
    reason = f"Після стиснення перша дія — прочитай цілком своє доручення `{brief}` через Read без offset і limit."
    if unread:
        reason += f" {unread} Прочитай пропущені рядки частинами або виконай окремий `cat` цього файла."
    return {"decision": "deny", "reason": reason + " Потім повтори дію."}


def after_compaction(log: str):
    entries = transcript.records(log, SCAN_BYTES)
    for index in range(len(entries) - 1, -1, -1):
        entry = entries[index]
        if entry.get("type") == "system" and entry.get("subtype") == "compact_boundary" and not entry.get("isSidechain"):
            return entries[index + 1:]
    return None


def read_results(entries: list, brief: Path, cwd: Path):
    # Tool calls can share a batch. Wait for a successful result before releasing other calls.
    reads = {}
    for entry in entries:
        if entry.get("isSidechain"):
            continue
        message = entry.get("message")
        parts = message.get("content") if isinstance(message, dict) else None
        if not isinstance(parts, list):
            continue
        if entry.get("type") == "assistant":
            location = Path(entry.get("cwd") or cwd)
            for part in parts:
                if not isinstance(part, dict) or part.get("type") != "tool_use":
                    continue
                fields, call_id = part.get("input"), part.get("id")
                if not isinstance(fields, dict) or not isinstance(call_id, str):
                    continue
                tool = part.get("name")
                if tool == "Read" and is_brief(fields.get("file_path"), brief, location):
                    reads[call_id] = (tool, "offset" not in fields and "limit" not in fields)
                if tool == "Bash" and whole_cat(fields, brief, location):
                    reads[call_id] = (tool, True)
        elif entry.get("type") == "user":
            results = [part for part in parts if isinstance(part, dict) and part.get("type") == "tool_result"]
            result = entry.get("toolUseResult")
            if not isinstance(result, dict):
                result = {}
            # Entry-level metadata is ambiguous when the record holds several results.
            metadata = None if result and len(results) > 1 else result
            for part in results:
                call_id = part.get("tool_use_id")
                if not isinstance(call_id, str):
                    continue
                read = reads.pop(call_id, None)
                if read is not None and not part.get("is_error"):
                    yield call_id, *read, part, metadata


def finished_read(entries: list, brief: Path, cwd: Path, content: bytes,
                  read_ids: Optional[list[str]]) -> tuple[bool, str]:
    current = text_lines(content.decode("utf-8"))
    total = len(current)
    covered = []
    incomplete = False
    for call_id, tool, unbounded, part, result in read_results(entries, brief, cwd):
        incomplete = True
        if result is None:
            continue
        file = result.get("file")
        if not isinstance(file, dict):
            file = {}
        if ("filePath" in file and not is_brief(file["filePath"], brief, cwd)) or truncated_result(part, result, file):
            continue
        if tool == "Bash":
            first, count, size = 1, total, total
        else:
            first = file.get("startLine", 1 if unbounded else None)
            count = file.get("numLines", total if unbounded else None)
            size = file.get("totalLines", total if unbounded else None)
        if (type(first) is not int or type(count) is not int or type(size) is not int
                or size != total or not 1 <= first <= size + 1 or not 0 <= count <= size - first + 1):
            continue
        whole_file = first == 1 and count == size
        if not matches_read(part, current[first - 1:first - 1 + count], first, numbered=tool == "Read",
                            allow_reminders=whole_file):
            continue
        if whole_file:
            return True, ""
        if count and (read_ids is None or call_id in read_ids):
            covered.append((first, first + count - 1))
    if incomplete and total:
        gaps = missing_ranges(covered, total)
        if not gaps:
            return True, ""
        return False, f"Не підтверджено читання рядків {', '.join(gaps)}."
    if incomplete:
        return False, "Журнал позначає читання неповним і не дає визначити пропущені рядки."
    return False, ""


def truncated_result(part: dict, result: dict, file: dict) -> bool:
    blocks = result_blocks(part)
    return (any(data.get(flag) is True for data in (part, result, file, *blocks)
                for flag in ("truncated", "isTruncated", "is_truncated", "truncatedByTokenCap"))
            or any(PREVIEW.match(text) for text in visible_text(blocks)))


def result_blocks(part: dict) -> list:
    content = part.get("content")
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return [block for block in content if isinstance(block, dict)] if isinstance(content, list) else []


def visible_text(blocks: list) -> list:
    return [block["text"] for block in blocks
            if block.get("type") == "text" and isinstance(block.get("text"), str)]


def text_lines(text: str) -> list[str]:
    return text.replace("\r\n", "\n").removesuffix("\n").split("\n") if text else []


def matches_read(part: dict, expected: list[str], first: int, *, numbered: bool, allow_reminders: bool) -> bool:
    texts = visible_text(result_blocks(part))
    if not texts:
        return False
    actual = text_lines("\n".join(texts))
    if actual == expected:
        return True
    if not numbered or len(actual) < len(expected):
        return False
    for number, (line, wanted) in enumerate(zip(actual, expected), first):
        prefix = LINE_NUMBER.match(line)
        if not prefix or prefix[1] != str(number) or line[prefix.end():] != wanted:
            return False
    suffix = actual[len(expected):]
    return not suffix or (allow_reminders and bool(expected) and only_read_reminders("\n".join(suffix)))


def only_read_reminders(text: str) -> bool:
    remaining = text.strip()
    found = False
    while remaining:
        opening = transcript.XML_OPENING.match(remaining)
        if not opening or opening[1] != "system-reminder" or opening[0].endswith("/>"):
            return False
        _, closing, tail = remaining[opening.end():].partition("</system-reminder>")
        if not closing:
            return False
        found = True
        remaining = tail.strip()
    return found


def missing_ranges(covered: list, total: int) -> list:
    gaps = []
    next_line = 1
    for first, last in sorted(covered):
        if first > next_line:
            gaps.append((next_line, first - 1))
        next_line = max(next_line, last + 1)
    if next_line <= total:
        gaps.append((next_line, total))
    return [str(first) if first == last else f"{first}–{last}" for first, last in gaps]


def whole_cat(fields: dict, brief: Path, cwd: Path) -> bool:
    command = fields.get("command")
    if not isinstance(command, str) or fields.get("run_in_background"):
        return False
    try:
        tokens = shell.tokens(command.strip())
    except ValueError:
        return False
    if any(operator for _, operator in tokens):
        return False
    argv = [word for word, _ in tokens]
    if argv[:2] == ["cat", "--"]:
        argv.pop(1)
    if len(argv) != 2 or argv[0] != "cat" or argv[1].startswith(("-", "~")):
        return False
    return not any(char in argv[1] for char in "$`*?[") and is_brief(argv[1], brief, cwd)


def is_brief(value: object, brief: Path, cwd: Path) -> bool:
    if not isinstance(value, str) or not value:
        return False
    try:
        return (cwd / value).resolve() == brief
    except (OSError, ValueError, RuntimeError):
        return False
