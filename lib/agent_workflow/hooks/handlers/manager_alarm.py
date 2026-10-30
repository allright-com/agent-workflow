"""Stop reminder for a manager: agents it started still work, and nothing will wake it when they finish.

Between turns no one runs; a background `agent-workflow wait` is what gives the manager its next turn.
One block per stop; the coordinator drops it while `stop_hook_active` is true.
"""
from __future__ import annotations

import os
from typing import List, Optional

from agent_workflow import transcript
from agent_workflow.registry import store, watch

EVENTS = ("Stop",)
ORDER = 60
KIND = "advisory"


def waits_in_background(event: dict, sessions=None, watched=None, topic=None, environ=None) -> bool:
    tasks = transcript.wakeup_tasks(event)
    if watched is None:
        return any(watch.selection(task.get("command")) is not None for task in tasks)
    return all(any(watch.covers(task.get("command"), child, sessions, topic, environ) for task in tasks)
               for child in watched)


def handle(event: dict, ctx) -> Optional[dict]:
    if ctx.role != "manager" or event.get("stop_hook_active") or not ctx.session_id:
        return None
    own = store.load(ctx.session_id)
    if own is not None and own.get("nested"):
        return None
    # Imported here: the coordinator loads every handler on every event, and only a manager's stop needs the view.
    from agent_workflow.registry import view
    sessions = view.collect()
    callers = view.caller_sessions(sessions, {"CLAUDE_CODE_SESSION_ID": ctx.session_id, "AW_SESSION_ID": ctx.launch_session})
    working = [session for session in view.children(sessions, callers) if session.pending]
    if not working:
        return None
    environ = dict(os.environ, AW_SESSION_ID=ctx.launch_session or "")
    if "CLAUDE_CODE_SESSION_ID" in environ or ctx.session_id != ctx.launch_session:
        environ["CLAUDE_CODE_SESSION_ID"] = ctx.session_id
    if ctx.topic_root is not None:
        environ["AW_TOPIC"] = str(ctx.topic_root)
    if waits_in_background(event, sessions, working, ctx.topic_root, environ):
        return None
    return {"decision": "block", "reason": reminder(working)}


def reminder(working: List["view.Session"]) -> str:
    names = ", ".join((f"{session.role_word} {session.task}" if session.task else f"{session.role_word} {session.short_id}")
                      for session in working[:5])
    more = f" і ще {len(working) - 5}" if len(working) > 5 else ""
    return (f"Запущені тобою агенти ще працюють ({len(working)}: {names}{more}), а фонового очікування немає: "
            "між ходами тебе ніхто не поверне до роботи, коли вони закінчать. Запусти зараз фоном (Bash із run_in_background): "
            "`agent-workflow wait --children`. Якщо свідомо не чекаєш — скажи людині, хто працює й як "
            "дізнатися, що він закінчив.")
