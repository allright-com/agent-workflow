"""Ask task roles to reread their assignment after compaction before changing anything."""
from __future__ import annotations

import fcntl
import hashlib
import json
import time
from contextlib import contextmanager, suppress
from pathlib import Path

from agent_workflow import paths, transcript
from agent_workflow.hooks import shell

EVENTS = ("SessionStart", "PreToolUse")
ORDER = 5
# An import failure must leave the other guards in charge.
KIND = "advisory"

MARKER_TTL = 45 * 60
MAX_DENIALS = 5
SCAN_BYTES = 8 << 20
TOOLS = {"Bash", "Edit", "Write", "NotebookEdit"}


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
        if ctx.event_name == "PreToolUse" and (tool in TOOLS or tool.startswith("mcp__")) and marker.is_file():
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
        paths.atomic_write_json(marker, {"brief": str(brief), "created": now, "denials": 0})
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
                 and type(denials) is int and 0 <= denials < MAX_DENIALS)
    except (OSError, ValueError, KeyError, TypeError):
        valid = False
    if not valid or not brief.is_file():
        marker.unlink(missing_ok=True)
        return None

    log = transcript_path(event)
    records = after_compaction(log) if log else None
    cwd = Path(event.get("cwd") or Path.cwd())
    if records is None or finished_read(records, brief, cwd):
        marker.unlink(missing_ok=True)
        return None
    if event["tool_name"] == "Bash" and whole_cat(event["tool_input"], brief, cwd):
        return None

    data["denials"] = denials + 1
    paths.atomic_write_json(marker, data)
    return {"decision": "deny", "reason": (
        f"Після стиснення перша дія — прочитай цілком своє доручення `{brief}` через Read без offset і limit. "
        "Потім повтори дію.")}


def after_compaction(log: str):
    entries = transcript.records(log, SCAN_BYTES)
    for index in range(len(entries) - 1, -1, -1):
        entry = entries[index]
        if entry.get("type") == "system" and entry.get("subtype") == "compact_boundary" and not entry.get("isSidechain"):
            return entries[index + 1:]
    return None


def finished_read(entries: list, brief: Path, cwd: Path) -> bool:
    # Tool calls can share a batch. Wait for a successful result before releasing other calls.
    reads = set()
    for entry in entries:
        if entry.get("isSidechain"):
            continue
        message = entry.get("message")
        parts = message.get("content") if isinstance(message, dict) else None
        if not isinstance(parts, list):
            continue
        for part in parts:
            if not isinstance(part, dict):
                continue
            if entry.get("type") == "assistant" and part.get("type") == "tool_use":
                fields, call_id = part.get("input"), part.get("id")
                if not isinstance(fields, dict) or not isinstance(call_id, str):
                    continue
                location = Path(entry.get("cwd") or cwd)
                if part.get("name") == "Read" and "offset" not in fields and "limit" not in fields:
                    if is_brief(fields.get("file_path"), brief, location):
                        reads.add(call_id)
                if part.get("name") == "Bash" and whole_cat(fields, brief, location):
                    reads.add(call_id)
            elif entry.get("type") == "user" and part.get("type") == "tool_result":
                call_id = part.get("tool_use_id")
                if isinstance(call_id, str) and call_id in reads:
                    if not part.get("is_error"):
                        return True
                    reads.discard(call_id)
    return False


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
