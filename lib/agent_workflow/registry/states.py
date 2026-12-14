"""How hook events move one session between states: pure functions over the stored record.

Each event either changes the state, refreshes the activity time or is ignored: a repeat of an event
already applied, a late event of an older turn, or a late event of a process whose session has ended.
`episode` grows each time the session stops working in a way the manager has to look at; `wait`
wakes once per episode, so a repeated or reordered event can neither close a turn twice nor reopen it.
"""
from __future__ import annotations

import hashlib
from typing import Callable, Dict, List, Optional, Tuple

from agent_workflow import transcript
from agent_workflow.registry import quota, watch

FORMAT = 1

STARTING = "starting"
WORKING = "working"
BACKGROUND = "background"
TURN_ENDED = "turn_ended"
INTERRUPTED = "interrupted"
NEEDS_HUMAN = "needs_human"
ENDED = "ended"
# Computed when reading, never stored: a hook cannot report its own process vanishing.
CRASHED = "crashed"
UNKNOWN = "unknown"
BUSY = (STARTING, WORKING, BACKGROUND)

TOOL_EVENTS = ("PreToolUse", "PostToolUse", "PostToolUseFailure")
EVENTS = ("SessionStart", "UserPromptSubmit", "Notification", "Interrupt", "Stop", "StopFailure",
          "SubagentStop", "SessionEnd") + TOOL_EVENTS
INTERRUPT_REASONS = ("stop", "permission_denied")
DIALOGS = ("permission_prompt", "elicitation_dialog", "elicitation_url_dialog")
IDLE = "idle_prompt"
QUOTA_STALE = "quota_auto_resume_stale"
QUOTA_DISABLED = "quota_auto_resume_disabled"
QUOTA_FIRED = "quota_auto_resume_fired"
# Parallel copies of one hook (the same plugin loaded twice) deliver these within milliseconds;
# a genuine repeat needs several seconds of waiting first.
WINDOWED = ("SessionStart", "SessionEnd", "Notification")
REPEAT_WINDOW_SEC = 5.0
HEARTBEAT_SEC = 60.0
SEEN_KEEP = 48
TOOL_STARTS_KEEP = 256
SUBAGENT_STOPS_KEEP = 256
TURNS_KEEP = 16
TEXT_KEEP = 80
IDENTITY = ("session_id", "role", "task", "topic", "workdir", "cwd", "parent_session", "launch_session",
            "launch_id", "profile", "nested", "attended", "transcript", "previous_session")

Note = Dict[str, object]


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _digest(*parts: object) -> str:
    joined = "\x1f".join("" if part is None else str(part) for part in parts)
    return hashlib.sha1(joined.encode("utf-8", "replace")).hexdigest()[:16]


def fingerprint(name: str, event: dict, facts: dict) -> Optional[str]:
    """What makes this delivery the same event as an earlier one; no prompt or message text is kept."""
    prompt = _text(event.get("prompt_id"))
    if name in TOOL_EVENTS:
        tool = _text(event.get("tool_use_id"))
        return _digest(name, tool) if tool else None
    if name == "UserPromptSubmit":
        return _digest(name, prompt) if prompt else None
    if name == "Stop":
        tasks = event.get("background_tasks")
        return _digest(name, prompt, bool(event.get("stop_hook_active")), _text(event.get("last_assistant_message")),
                       len(tasks) if isinstance(tasks, list) else -1)
    if name == "StopFailure":
        return _digest(name, prompt, event.get("error"), _text(event.get("last_assistant_message")))
    if name == "Notification":
        return _digest(name, prompt, event.get("notification_type"), _text(event.get("message")))
    if name in ("SessionStart", "SessionEnd"):
        return _digest(name, event.get("source") or event.get("reason"), facts.get("pid"))
    return None


def new_record(facts: dict, now: float) -> dict:
    record: dict = {"format": FORMAT}
    for key in IDENTITY:
        record[key] = facts.get(key)
    record.update(
        pid=facts.get("pid"), pid_token=facts.get("pid_token"), lifecycle=1,
        state=STARTING, detail=None, state_since=now, episode=0, wake=None,
        turn=None, turns=0, recent_turns=[], stop_turn=None, stop_at=None, background=[], failure=None, quota_reset_at=None,
        start_identity=None, past_starts=[], retired_processes=[],
        last_event=None, last_event_at=now, activity_at=now, seen=[], seen_prompts={}, seen_tool_starts=[],
        stopped_subagents=[], created_at=now, updated_at=now,
    )
    return record


def pending_work(event: dict, stopped_subagents: Optional[List[str]] = None) -> List[dict]:
    """Background tasks and scheduled wakeups that will start another turn of this session."""
    found: List[dict] = []
    for task in transcript.wakeup_tasks(event, stopped_subagents=stopped_subagents):
        entry = {"type": _text(task.get("type")) or "task", "description": _text(task.get("description"))[:TEXT_KEEP]}
        if entry["type"] == "subagent" or task.get("tool") in transcript.SUBAGENT_TOOLS:
            entry["type"] = "subagent"
            identity = transcript.task_id(task)
            if identity:
                entry["task_id"] = identity
        if watch.selection(task.get("command")) is not None:
            entry["waits_for_agents"] = True
        found.append(entry)
    crons = event.get("session_crons")
    for cron in crons if isinstance(crons, list) else []:
        if isinstance(cron, dict):
            found.append({"type": "cron", "description": _text(cron.get("schedule"))[:TEXT_KEEP]})
    return found


def _seen(record: dict, name: str, mark: Optional[str], now: float) -> bool:
    if not mark:
        return False
    for entry in record.get("seen") or []:
        if entry[0] == mark:
            return name not in WINDOWED or now - float(entry[1]) < REPEAT_WINDOW_SEC
    return False


def _remember(record: dict, mark: Optional[str], now: float) -> None:
    if not mark:
        return
    seen = [entry for entry in record.get("seen") or [] if entry[0] != mark]
    seen.append([mark, now])
    record["seen"] = seen[-SEEN_KEEP:]


def _start_turn(record: dict, prompt: str) -> None:
    record["turn"] = prompt or None
    record["turns"] = int(record.get("turns") or 0) + 1
    if prompt:
        record["recent_turns"] = (list(record.get("recent_turns") or []) + [prompt])[-TURNS_KEEP:]
        record["seen_prompts"][_digest("UserPromptSubmit", prompt)] = True
    record["stop_turn"] = None
    record["stop_at"] = None
    record["background"] = []
    record["failure"] = None
    record["quota_reset_at"] = None


def _set_state(record: dict, state: str, detail: Optional[str], now: float) -> None:
    if record.get("state") != state:
        record["state_since"] = now
    record["state"] = state
    record["detail"] = detail


def _older_turn(record: dict, prompt: str) -> bool:
    return bool(prompt) and prompt != record.get("turn") and (
        prompt in record["recent_turns"] or _digest("UserPromptSubmit", prompt) in record["seen_prompts"])


def stopped_subagent_ids(record: dict) -> List[str]:
    stopped = record.get("stopped_subagents")
    return [item for item in stopped if isinstance(item, str)] if isinstance(stopped, list) else []


def _remember_subagent_stop(record: dict, agent_id: str) -> None:
    stopped = record.get("stopped_subagents") or []
    if agent_id not in stopped:
        record["stopped_subagents"] = (stopped + [agent_id])[-SUBAGENT_STOPS_KEEP:]


def _same_process(record: dict, facts: dict) -> bool:
    pid = facts.get("pid")
    if pid and record.get("pid") and pid != record.get("pid"):
        return False
    token = facts.get("pid_token")
    return not token or not record.get("pid_token") or token == record.get("pid_token")


def apply(record: Optional[dict], name: str, event: dict, facts: dict, now: float,
          stop_continued: Optional[Callable[[dict], Optional[bool]]] = None) -> Tuple[Optional[dict], Optional[Note]]:
    """(record to write or None, journal note or None) for one hook event.

    `stop_continued(record)` answers whether the hooks of the last Stop continued the turn (from the
    transcript); it is asked only when a tool event arrives after a Stop of the same turn.
    """
    if event.get("agent_id") and name != "SubagentStop":
        return None, None
    if name == "SubagentStop" and record is None:
        return None, None
    created = record is None
    record = new_record(facts, now) if created else _copy(record)
    for key in IDENTITY:
        if record.get(key) is None and facts.get(key) is not None:
            record[key] = facts[key]
    prompt = _text(event.get("prompt_id"))
    mark = fingerprint(name, event, facts)
    note: Note = {"at": now, "event": name}
    if prompt:
        note["turn"] = prompt[:8]
    state = record.get("state")
    detail = _text(record.get("detail"))

    def ignore(why: str) -> Tuple[Optional[dict], Optional[Note]]:
        note.update(effect="ignored", why=why)
        return (record if created else None), note

    def changed(new_state: str, new_detail: Optional[str], *, episode: bool = False) -> Tuple[dict, Note]:
        if episode:
            record["episode"] = int(record.get("episode") or 0) + 1
            record["wake"] = record["episode"]
        _set_state(record, new_state, new_detail, now)
        if name != "PreToolUse":
            _remember(record, mark, now)
        record.update(last_event=name, last_event_at=now, activity_at=now, updated_at=now)
        note.update(effect=new_state, episode=record["episode"])
        if new_detail:
            note["detail"] = new_detail
        return record, note

    incoming = [facts.get("pid"), facts.get("pid_token") or (
        record.get("pid_token") if facts.get("pid") == record.get("pid") else None), facts.get("launch_id")]
    current_identity = [record.get("pid"), record.get("pid_token"), record.get("launch_id")]
    if incoming != current_identity and incoming in (record.get("retired_processes") or []):
        return ignore("event of a retired lifecycle")

    if name == "SessionStart":
        source = _text(event.get("source"))
        if source == "compact":
            if not _same_process(record, facts) or state == ENDED:
                return ignore("compact of an earlier lifecycle")
            _remember(record, mark, now)
            record.update(last_event=name, last_event_at=now, activity_at=now, updated_at=now)
            note.update(effect="compact")
            return record, note
        start_identity = _digest(source, facts.get("pid"), facts.get("pid_token"), facts.get("launch_id"))
        past_starts = record.get("past_starts") or []
        if (not created and source != "resume" and _same_process(record, facts)
                and facts.get("launch_id") == record.get("launch_id")):
            return ignore("start of the current lifecycle")
        if not created and (start_identity == record.get("start_identity") or start_identity in past_starts):
            resume_after = facts.get("resume_after")
            if not (source == "resume" and state == ENDED and _same_process(record, facts)
                    and isinstance(resume_after, (int, float))
                    and resume_after > (record.get("last_event_at") or 0)):
                return ignore("start already applied")
        if not created:
            _new_lifecycle(record, facts)
        record["past_starts"] = (past_starts + [start_identity])[-SEEN_KEEP:]
        record["start_identity"] = start_identity
        note["source"] = source or None
        return changed(STARTING, source or None)

    if name == "SessionEnd":
        if state == ENDED:
            return ignore("session already ended")
        if not _same_process(record, facts):
            return ignore("end of an earlier process")
        busy = state in BUSY or (state == NEEDS_HUMAN and detail.startswith("dialog"))
        record["quota_reset_at"] = None
        return changed(ENDED, "end:" + (_text(event.get("reason")) or "other"), episode=busy)

    other_process = not _same_process(record, facts)
    seen_prompt = name == "UserPromptSubmit" and mark in record["seen_prompts"]
    new_prompt = (name == "UserPromptSubmit" and bool(prompt)
                  and prompt not in (record.get("recent_turns") or []) and not seen_prompt)
    same_owner = incoming == current_identity and bool(facts.get("pid")) and bool(facts.get("pid_token"))
    reopen = new_prompt and (other_process or (state == ENDED and same_owner))
    if state == ENDED and not reopen:
        return ignore("after session end")
    if reopen:
        # A new prompt proves a return even when the preceding conversation's end or this start
        # was missed. Nothing weaker can reopen the lifecycle or move it to another process.
        _new_lifecycle(record, facts)
        note["lifecycle"] = record["lifecycle"]
    elif other_process:
        return ignore("event of an earlier process")

    if name == "SubagentStop":
        agent_id = _text(event.get("agent_id")).strip()
        if not agent_id or not _text(event.get("agent_type")).strip() or agent_id in record["stopped_subagents"]:
            return None, None
        tasks = record["background"]
        remaining = [task for task in tasks if not (task.get("type") == "subagent" and task.get("task_id") == agent_id)]
        if len(remaining) == len(tasks):
            path = event.get("transcript_path") or record.get("transcript")
            launches = transcript.background_launches(transcript.records(path))
            if not any(call["task_id"] == agent_id and call["tool"] in transcript.SUBAGENT_TOOLS
                       and not call["failed"] for call in launches):
                return None, None
        _remember_subagent_stop(record, agent_id)
        if state == BACKGROUND and len(remaining) < len(tasks):
            record["background"] = remaining
            if remaining:
                return changed(BACKGROUND, f"bg:{len(remaining)}")
            return changed(TURN_ENDED, None, episode=True)
        note.update(effect="noted")
        return record, note

    if _older_turn(record, prompt):
        return ignore("older turn")
    if name == "UserPromptSubmit":
        if seen_prompt or (prompt and prompt in (record.get("recent_turns") or [])):
            return ignore("turn already started")
        origin = event.get("origin")
        if transcript.is_handback(origin):
            path = event.get("transcript_path") or record.get("transcript")
            launch = transcript.handback_launch(origin, transcript.background_launches(transcript.records(path)))
            if launch is not None:
                _remember_subagent_stop(record, launch["task_id"])
        _start_turn(record, prompt)
        return changed(WORKING, None)

    if name == "Interrupt" and event.get("reason") not in INTERRUPT_REASONS:
        return ignore("unknown interrupt reason")
    tool_start = name == "PreToolUse" and mark is not None
    if tool_start and mark in record["seen_tool_starts"]:
        return ignore("repeat tool start")
    new_turn = bool(prompt) and prompt not in (record.get("recent_turns") or [])
    # Only a new turn or an identifiable new tool start shows that the parent resumed work.
    if state == INTERRUPTED and not new_turn and not tool_start:
        return ignore("turn interrupted")
    if new_turn:
        # The prompt event of this turn was missed; the turn is running all the same.
        _start_turn(record, prompt)
        state, detail = WORKING, ""
        _set_state(record, WORKING, None, now)

    if name == "Interrupt":
        record.update(background=[], failure=None, quota_reset_at=None)
        return changed(INTERRUPTED, event["reason"], episode=True)

    if name in TOOL_EVENTS:
        if record.get("failure") or detail == "quota_disabled":
            return ignore("tool event after a failed turn")
        if tool_start:
            # The short event window can evict starts before the turn is interrupted.
            record["seen_tool_starts"] = (record["seen_tool_starts"] + [mark])[-TOOL_STARTS_KEEP:]
        if state == WORKING:
            if detail == "quota_resume":
                return changed(WORKING, None)
            if new_turn:
                return changed(WORKING, None)
            if now - float(record.get("activity_at") or 0) >= HEARTBEAT_SEC:
                record.update(last_event=name, last_event_at=now, activity_at=now, updated_at=now)
                return record, None
            return (record if tool_start else None), None
        if state in (TURN_ENDED, BACKGROUND) and record.get("stop_turn") == record.get("turn"):
            if stop_continued is not None and stop_continued(record) is False:
                return ignore("tool event after a stop that ended the turn")
            return changed(WORKING, "continued")
        if state == NEEDS_HUMAN and detail == "idle":
            return ignore("tool event after the turn went idle")
        return changed(WORKING, None)

    if name in ("Stop", "StopFailure"):
        active = bool(event.get("stop_hook_active"))
        repeat = _seen(record, name, mark, now)
        if repeat and (not active or state != WORKING):
            return ignore("repeat")
        if name == "Stop" and (record.get("failure") or detail == "quota_disabled"):
            return ignore("stop after a failed turn")
        if (name == "Stop" and not active and record.get("stop_turn") == record.get("turn")
                and record.get("turn") and state != WORKING):
            return ignore("first stop of a turn that has already stopped")
        record["stop_turn"] = record.get("turn")
        record["stop_at"] = now
        background = pending_work(event, record["stopped_subagents"]) if name == "Stop" else []
        record["background"] = background
        if background:
            return changed(BACKGROUND, f"bg:{len(background)}")
        failure = "api_error:" + (_text(event.get("error")) or "unknown") if name == "StopFailure" else None
        record["failure"] = failure
        record["quota_reset_at"] = None
        if failure == "api_error:rate_limit":
            if detail == "quota_disabled":
                return changed(NEEDS_HUMAN, detail)
            record["quota_reset_at"] = quota.reset_at(_text(event.get("error_details")), now)
        return changed(TURN_ENDED, failure, episode=True)

    if name == "Notification":
        kind = _text(event.get("notification_type"))
        if _seen(record, name, mark, now):
            return ignore("repeat")
        if kind in DIALOGS:
            if state != WORKING:
                return ignore("dialog outside a running turn")
            return changed(NEEDS_HUMAN, "dialog:" + kind, episode=True)
        if kind == IDLE:
            if record.get("failure") or detail == "quota_resume":
                return ignore("idle preserves failure or automatic continuation")
            if state == TURN_ENDED:
                return changed(NEEDS_HUMAN, "idle")
            if state == WORKING:
                # An idle notice can settle a turn whose final event was missed.
                return changed(NEEDS_HUMAN, "idle", episode=True)
            if state == STARTING:
                return changed(NEEDS_HUMAN, "idle")
            return ignore("idle notice while " + str(state))
        # Older releases emit fired and stale; newer ones can resume with a new prompt alone.
        if kind == QUOTA_FIRED and detail != "quota_disabled" and (
                record.get("failure") == "api_error:rate_limit" or detail == "quota"):
            record.update(failure=None, quota_reset_at=None, wake=None, stop_turn=None, stop_at=None, background=[])
            return changed(WORKING, "quota_resume")
        if kind == QUOTA_STALE and detail != "quota_disabled" and state in BUSY + (TURN_ENDED, NEEDS_HUMAN):
            record["quota_reset_at"] = None
            return changed(NEEDS_HUMAN, "quota", episode=state in BUSY)
        if kind == QUOTA_DISABLED and state in BUSY + (TURN_ENDED, NEEDS_HUMAN):
            record["quota_reset_at"] = None
            return changed(NEEDS_HUMAN, "quota_disabled", episode=state in BUSY)
        note.update(effect="noted", kind=kind or None)
        return None, note

    return None, None


def _new_lifecycle(record: dict, facts: dict) -> None:
    """A new process, or a switch back to this conversation; the extra episode keeps a crash of
    the old process distinct from the next stop of the new one."""
    first_predecessor = (record.get("previous_session") if _same_process(record, facts)
                         and record.get("launch_id") == facts.get("launch_id") else None)
    previous = [record.get("pid"), record.get("pid_token"), record.get("launch_id")]
    record["retired_processes"] = (list(record.get("retired_processes") or []) + [previous])[-SEEN_KEEP:]
    record["lifecycle"] = int(record.get("lifecycle") or 0) + 1
    record["episode"] = int(record.get("episode") or 0) + 1
    record["wake"] = None
    for key in IDENTITY:
        if key in facts:
            record[key] = facts[key]
    # Repointing the first edge on each return can detach conversations in an older branch.
    if first_predecessor:
        record["previous_session"] = first_predecessor
    record.update(pid=facts.get("pid") or record.get("pid"), pid_token=facts.get("pid_token"),
                  stop_turn=None, stop_at=None, background=[], failure=None, quota_reset_at=None)


def _copy(record: dict) -> dict:
    copied = dict(record)
    for key in ("recent_turns", "seen", "background"):
        copied[key] = list(record.get(key) or [])
    starts = record.get("seen_tool_starts")
    # Older records stored the same marks as object keys, without their order of arrival.
    if isinstance(starts, (dict, list)):
        copied["seen_tool_starts"] = list(starts)[-TOOL_STARTS_KEEP:]
    else:
        copied["seen_tool_starts"] = [entry[0] for entry in copied["seen"]][-TOOL_STARTS_KEEP:]
    copied["stopped_subagents"] = stopped_subagent_ids(record)
    if "seen_prompts" in record:
        copied["seen_prompts"] = dict(record.get("seen_prompts") or {})
    else:
        # Legacy fingerprints have no event tags, so preserve every available mark on migration.
        copied["seen_prompts"] = {entry[0]: True for entry in copied["seen"]}
        copied["seen_prompts"].update({_digest("UserPromptSubmit", prompt): True
                                       for prompt in copied["recent_turns"] if prompt})
    return copied
