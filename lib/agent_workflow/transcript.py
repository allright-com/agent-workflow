"""Read a Claude Code session transcript (JSONL) without trusting a partial first line."""
from __future__ import annotations

import json
import os
import re
from collections import defaultdict, deque
from datetime import datetime
from typing import Dict, Iterator, List, Optional, Tuple

TAIL_LIMIT = 64 << 20
NOTIFICATION = re.compile(
    r"""<task-notification(?:\s(?:[^<>"']|"[^"]*"|'[^']*')*)?(?<!/)>(.*?)</task-notification>""",
    re.S,
)
OTHER_SOURCES = ("<task-notification", "<cross-session-message", "<agent-message", "<local-command-")


def records(path: str, limit: int = TAIL_LIMIT) -> List[dict]:
    """Records of the last `limit` bytes in file order; an unreadable file gives an empty list."""
    try:
        with open(path, "rb") as stream:
            size = stream.seek(0, os.SEEK_END)
            begin = max(0, size - limit)
            stream.seek(begin)
            data = stream.read(size - begin)
    except (OSError, TypeError):
        return []
    if begin:
        data = data.partition(b"\n")[2]
    found = []
    for raw in data.splitlines():
        try:
            record = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            continue
        if isinstance(record, dict):
            found.append(record)
    return found


def timestamp(record: dict) -> Optional[float]:
    value = record.get("timestamp")
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _blocks(record: dict) -> list:
    content = (record.get("message") or {}).get("content")
    return [block for block in content if isinstance(block, dict)] if isinstance(content, list) else []


def prompt_text(record: dict) -> Optional[str]:
    """Text that starts or joins a turn: a user prompt or a prompt queued while a turn ran."""
    if record.get("isSidechain") or record.get("isCompactSummary") or record.get("isMeta"):
        return None
    if record.get("type") == "queue-operation" and record.get("operation") == "enqueue":
        text = record.get("content")
        return text if isinstance(text, str) else None
    if record.get("type") == "attachment":
        attachment = record.get("attachment")
        if isinstance(attachment, dict) and attachment.get("type") == "queued_command":
            prompt = attachment.get("prompt")
            return prompt if isinstance(prompt, str) else None
        return None
    if record.get("type") != "user":
        return None
    content = (record.get("message") or {}).get("content")
    if isinstance(content, str):
        return content
    blocks = _blocks(record)
    if any(block.get("type") == "tool_result" for block in blocks):
        return None
    texts = [block.get("text") for block in blocks
             if block.get("type") == "text" and isinstance(block.get("text"), str)]
    return "\n".join(texts) if texts else None


def prompt_entries(entries: List[dict]) -> Iterator[Tuple[int, dict]]:
    """Read delivered prompts and queue-only prompts, pairing each enqueue with at most one delivery."""
    queued = deque()
    dequeued = defaultdict(deque)
    prompts = []
    superseded = set()
    delivered = set()
    for index, record in enumerate(entries):
        text = prompt_text(record)
        kind = record.get("type")
        if kind == "queue-operation":
            if text is not None:
                queued.append((index, text))
                prompts.append((index, record))
            elif record.get("operation") == "dequeue" and queued:
                enqueued, content = queued.popleft()
                dequeued[content].append(enqueued)
            continue
        if text is None:
            continue
        attachment = record.get("attachment") if kind == "attachment" else {}
        keys = {key for key in (record.get("uuid"), attachment.get("delivery_id"), attachment.get("source_uuid"))
                if isinstance(key, str) and key}
        if keys & delivered:
            delivered.update(keys)
            continue
        delivered.update(keys)
        prompts.append((index, record))
        if dequeued.get(text):
            superseded.add(dequeued[text].popleft())
        elif kind == "attachment":
            # In-flight commands can be absorbed as an attachment without a dequeue record.
            match = next((item for item in queued if item[1] == text), None)
            if match is not None:
                queued.remove(match)
                superseded.add(match[0])
    yield from ((index, record) for index, record in prompts if index not in superseded)


def prompt_source(text: Optional[str]) -> Optional[str]:
    """`human`, `notification`, `other` or None for text that is not a prompt."""
    if not isinstance(text, str) or not text.strip():
        return None
    head = text.lstrip()
    if head.startswith("<task-notification"):
        return "notification"
    if head.startswith(("<system-reminder>", "<command-name>", "<command-message>", "[Request interrupted")):
        return "other"
    if head.startswith(OTHER_SOURCES):
        return "other"
    return "human"


def notification_fields(text: str) -> Dict[str, str]:
    """Fields of the first `<task-notification>` block: task-id, tool-use-id, status, summary."""
    blocks = notification_blocks(text)
    return blocks[0] if blocks else {}


def notification_blocks(text: str) -> List[Dict[str, str]]:
    blocks = []
    for match in NOTIFICATION.finditer(text or ""):
        fields = {}
        for key in ("task-id", "tool-use-id", "status", "summary", "output-file"):
            found = re.search(rf"<{key}>(.*?)</{key}>", match.group(1), re.S)
            if found:
                fields[key] = found.group(1).strip()
        blocks.append(fields)
    return blocks


def background_launches(entries: List[dict]) -> List[dict]:
    """Tool calls that went to the background, in order, with the task id Claude Code returned.

    A Bash call says so in its input (run_in_background); a subagent may go to the background on its
    own, and then only its result says so (isAsync, status async_launched, agentId as the task id).
    """
    calls: Dict[str, dict] = {}
    answered = set()
    for index, record in enumerate(entries):
        if record.get("isSidechain"):
            continue
        for block in _blocks(record):
            kind = block.get("type")
            if record.get("type") == "assistant" and kind == "tool_use" and isinstance(block.get("id"), str):
                tool_id = block["id"]
                if tool_id in calls:
                    continue
                tool_input = block.get("input") if isinstance(block.get("input"), dict) else {}
                command, description = tool_input.get("command"), tool_input.get("description")
                calls[tool_id] = {
                    "tool_use_id": tool_id, "tool": block.get("name"), "task_id": None,
                    "command": command if isinstance(command, str) else "",
                    "description": description if isinstance(description, str) else "",
                    "record_index": index, "at": timestamp(record), "failed": False, "prompt_id": None,
                    "background": tool_input.get("run_in_background") is True,
                }
            elif record.get("type") == "user" and kind == "tool_result" and block.get("tool_use_id") in calls:
                tool_id = block["tool_use_id"]
                if tool_id in answered:
                    continue
                answered.add(tool_id)
                call = calls[tool_id]
                result = record.get("toolUseResult") if isinstance(record.get("toolUseResult"), dict) else {}
                if result.get("isAsync") is True or result.get("status") == "async_launched":
                    call["background"] = True
                task_id = result.get("backgroundTaskId") or result.get("taskId") or result.get("agentId")
                call["task_id"] = task_id if isinstance(task_id, str) and task_id else None
                call["failed"] = bool(block.get("is_error"))
                # The tool result carries the id of the prompt whose turn launched the task.
                call["prompt_id"] = record.get("promptId") if isinstance(record.get("promptId"), str) else None
    return [call for call in calls.values() if call["background"]]


def prompt_records(entries: List[dict]) -> Dict[str, dict]:
    """Prompt id -> the record that started that turn: source, origin and time."""
    found: Dict[str, dict] = {}
    for index, record in enumerate(entries):
        if record.get("type") == "queue-operation":
            continue
        prompt_id = record.get("promptId")
        text = prompt_text(record)
        if not isinstance(prompt_id, str) or text is None or prompt_id in found:
            continue
        origin = record.get("origin") if isinstance(record.get("origin"), dict) else {}
        source = "notification" if origin.get("kind") == "task-notification" else prompt_source(text)
        found[prompt_id] = {"source": source, "origin": origin.get("kind"), "turn_origin": record.get("turnOrigin"),
                            "at": timestamp(record), "record_index": index,
                            "task_id": notification_fields(text).get("task-id") if source == "notification" else None}
    return found


def launch_of(entries: List[dict], task_id: Optional[str] = None,
              tool_use_id: Optional[str] = None) -> Optional[dict]:
    """The background launch of a task, found by task id or by the tool use id from its notification."""
    for call in reversed(background_launches(entries)):
        if (task_id and call["task_id"] == task_id) or (tool_use_id and call["tool_use_id"] == tool_use_id):
            return call
    return None


def notified_tasks(entries: List[dict]) -> Dict[str, dict]:
    """Task id -> fields of its completion notification, from prompts and queued prompts."""
    found: Dict[str, dict] = {}
    for index, record in enumerate(entries):
        if record.get("type") == "queue-operation":
            continue
        text = prompt_text(record)
        if text and "<task-notification" in text:
            for fields in notification_blocks(text):
                if fields.get("task-id"):
                    found[fields["task-id"]] = dict(fields, record_index=index)
    return found


def stopped_tasks(entries: List[dict]) -> set:
    stops = {}
    stopped = set()
    for record in entries:
        if record.get("isSidechain"):
            continue
        for block in _blocks(record):
            if record.get("type") == "assistant" and block.get("type") == "tool_use" and block.get("name") == "TaskStop":
                tool_input = block.get("input") or {}
                if isinstance(tool_input, dict) and isinstance(tool_input.get("task_id"), str):
                    stops[block.get("id")] = tool_input["task_id"]
            elif (record.get("type") == "user" and block.get("type") == "tool_result"
                  and block.get("tool_use_id") in stops and not block.get("is_error")):
                result = record.get("toolUseResult") or {}
                message = result.get("message") if isinstance(result, dict) else None
                if isinstance(message, str) and "Successfully stopped" in message:
                    stopped.add(stops[block["tool_use_id"]])
    return stopped


def _pending(entries: List[dict]) -> List[dict]:
    closed = set(notified_tasks(entries)) | stopped_tasks(entries)
    return [call for call in background_launches(entries)
            if call["task_id"] and not call["failed"] and call["task_id"] not in closed]


def pending_background_tasks(path: str, limit: int = TAIL_LIMIT) -> List[dict]:
    """Background tasks launched in the readable tail that have no completion notification yet.

    A successful TaskStop closes its matching task too; a failed attempt does not.
    Tasks launched before the tail remain outside this answer.
    """
    entries = records(path, limit)
    return _pending(entries)


def _task_id(task: dict) -> Optional[str]:
    for key in ("id", "task_id", "taskId"):
        value = task.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def wakeup_tasks(event: dict) -> List[dict]:
    """Live and queued tasks, once per ID, minus confirmed cancellations and services."""
    from agent_workflow.registry import background
    entries = records(event.get("transcript_path") or "")
    stopped = stopped_tasks(entries)
    tasks = event.get("background_tasks")
    live = [task for task in tasks if isinstance(task, dict)
            and _task_id(task) not in stopped] if isinstance(tasks, list) else []
    found: List[dict] = []
    positions: Dict[str, int] = {}
    for task in live + _pending(entries):
        if not background.will_wake(task):
            continue
        task_id = _task_id(task)
        if task_id and task_id in positions:
            index = positions[task_id]
            # Sparse hook entries still need the launch command for wait coverage.
            found[index] = {**task, **found[index]}
        else:
            if task_id:
                positions[task_id] = len(found)
            found.append(task)
    return found


def turns(entries: List[dict]) -> List[dict]:
    """Turn starts in order: who started each turn and when; notifications carry their task id."""
    found: List[dict] = []
    active = False
    prompts = {index for index, _ in prompt_entries(entries)}
    for index, record in enumerate(entries):
        text = prompt_text(record) if index in prompts else None
        source = prompt_source(text)
        queued = record.get("type") in ("attachment", "queue-operation")
        if source and (not active or not found) and not queued:
            entry = {"source": source, "record_index": index, "at": timestamp(record)}
            if source == "notification":
                entry["task_id"] = notification_fields(text or "").get("task-id")
            found.append(entry)
            active = True
        elif source == "human" and found:
            found[-1].setdefault("joined_by_human_at", timestamp(record))
        if _turn_ended(record):
            active = False
    return found


def _turn_ended(record: dict) -> bool:
    if record.get("isSidechain"):
        return False
    if record.get("type") == "system":
        if record.get("subtype") == "turn_duration":
            return True
        if record.get("subtype") == "stop_hook_summary":
            return not (record.get("preventedContinuation") or record.get("hasOutput")
                        or record.get("hookAdditionalContext"))
        return False
    if record.get("type") == "assistant":
        return (record.get("message") or {}).get("stop_reason") == "end_turn"
    return False


def last_assistant_text(entries: List[dict]) -> str:
    for record in reversed(entries):
        if record.get("type") == "assistant" and not record.get("isSidechain"):
            texts = [block.get("text") for block in _blocks(record)
                     if block.get("type") == "text" and isinstance(block.get("text"), str)]
            if texts:
                return "\n\n".join(texts)
    return ""


def iter_tool_uses(entries: List[dict], name: Optional[str] = None) -> Iterator[dict]:
    for record in entries:
        if record.get("type") != "assistant" or record.get("isSidechain"):
            continue
        for block in _blocks(record):
            if block.get("type") == "tool_use" and (name is None or block.get("name") == name):
                yield block
