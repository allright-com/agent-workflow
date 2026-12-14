"""Turns one hook event into a registry update: who the session is and which process runs it."""
from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Optional

from agent_workflow import paths
from agent_workflow.registry import process, states, store

STOP_LOOKBACK_SEC = 2.0
TRANSCRIPT_TAIL = 256 << 10


def _text(value: object) -> Optional[str]:
    return value if isinstance(value, str) and value else None


def _attended(environ) -> Optional[bool]:
    value = environ.get("CLAUDE_CODE_SESSION_ATTENDED")
    if value in ("0", "1"):
        return value == "1"
    return None


def identity_facts(event: dict, ctx, environ, pid: int) -> dict:
    """Who the session is, for a record seen for the first time.

    The role variables are inherited by any `claude` started from a role session's shell, so a
    session whose id differs from AW_SESSION_ID is nested unless the same process runs it (after
    /clear Claude Code gives the same process a new session id).
    """
    session_id = ctx.session_id
    launch = ctx.launch_session
    nested = False
    previous = None
    resume_after = None
    if launch and session_id and (launch != session_id or event.get("source") == "resume"):
        token = process.identity(pid)
        predecessor = _previous_in_process(pid, token, session_id, ctx.launch_id)
        previous = predecessor.get("session_id") if predecessor else None
        if launch != session_id:
            launched = store.load(launch)
            same_process = (launched is not None and launched.get("pid") == pid and token is not None
                            and launched.get("pid_token") == token and launched.get("launch_id") == ctx.launch_id)
            nested = not same_process and not (_text(event.get("source")) == "clear" and previous)
        if nested:
            previous = None
        elif predecessor and predecessor.get("state") == states.ENDED and predecessor.get("detail") == "end:resume":
            resume_after = predecessor.get("last_event_at")
    cwd = _text(event.get("cwd"))
    topic = str(ctx.topic_root) if ctx.topic_root else None
    if topic is None and cwd:
        found = paths.find_topic(Path(cwd))
        topic = str(found) if found else None
    return {
        "session_id": session_id,
        "role": ctx.role,
        "task": ctx.task,
        "topic": topic,
        "workdir": str(ctx.workdir) if ctx.workdir else None,
        "cwd": cwd,
        "parent_session": launch if nested else ctx.parent_session,
        "launch_session": launch,
        "launch_id": ctx.launch_id,
        "profile": ctx.profile,
        "nested": nested,
        "attended": _attended(environ),
        "transcript": _text(event.get("transcript_path")),
        "previous_session": previous,
        "resume_after": resume_after,
    }


def _previous_in_process(pid: int, token: Optional[str], session_id: str, launch_id: Optional[str]) -> Optional[dict]:
    latest, latest_at = None, -1.0
    for record in store.load_all():
        if (record.get("pid") == pid and token is not None and record.get("pid_token") == token
                and record.get("launch_id") == launch_id and not record.get("nested")
                and record.get("session_id") != session_id):
            at = record.get("updated_at") or 0.0
            if at > latest_at:
                latest, latest_at = record, at
    return latest


def stop_continued(record: dict) -> Optional[bool]:
    """Did the hooks of the last Stop keep the turn going? From the transcript; None when it does not say."""
    path = record.get("transcript")
    stop_at = record.get("stop_at")
    if not path or not stop_at:
        return None
    from agent_workflow import transcript
    verdict = None
    for entry in transcript.records(path, TRANSCRIPT_TAIL):
        if entry.get("type") != "system" or entry.get("subtype") != "stop_hook_summary":
            continue
        at = transcript.timestamp(entry)
        if at is None or at < stop_at - STOP_LOOKBACK_SEC:
            continue
        verdict = bool(entry.get("hasOutput") or entry.get("hookAdditionalContext"))
    return verdict


def record_event(event: dict, ctx, environ=None, now: Optional[float] = None) -> Optional[dict]:
    """Apply one hook event to the registry; returns the journal note, if any."""
    environ = os.environ if environ is None else environ
    name = ctx.event_name or _text(event.get("hook_event_name"))
    session_id = ctx.session_id
    if (name not in states.EVENTS and name != "SubagentStop") or not session_id:
        return None
    now = time.time() if now is None else now
    pid = os.getppid()

    def change(current: Optional[dict]):
        facts = {"pid": pid, "launch_id": ctx.launch_id}
        if current is None or name in ("SessionStart", "UserPromptSubmit") or current.get("pid") != pid:
            facts["pid_token"] = process.identity(pid)
        if (current is None or name == "SessionStart" or current.get("pid") != pid
                or ("pid_token" in facts and facts["pid_token"] != current.get("pid_token"))):
            facts.update(identity_facts(event, ctx, environ, pid))
        return states.apply(current, name, event, facts, now, stop_continued)

    _, note = store.update(session_id, change)
    if name == "SessionStart":
        store.prune(now)
    return note
