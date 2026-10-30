"""A role session launches a limited number of subagents, and not on the most expensive models by default.

Counts distinct tool_use_id values per session under a file lock: Claude Code may run one PreToolUse
hook twice for the same call. A model above the default (opus, fable or a fork, which copies the
parent's model) needs a line «Причина моделі: …» in the subagent's prompt. Subagents without a model
run on the role settings default (CLAUDE_CODE_SUBAGENT_MODEL). Model fields in subagent definition
files are not inspected.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
from typing import Optional

from agent_workflow.words import plural

EVENTS = ("PreToolUse",)
ORDER = 15
KIND = "guard"

TOOLS = ("Agent", "Task")
EXPENSIVE = re.compile(r"opus|fable", re.I)
REASON = re.compile(r"(?im)^\s*причина моделі:\s*\S.{9,}$")


def handle(event: dict, ctx) -> Optional[dict]:
    if ctx.role is None or event.get("tool_name") not in TOOLS or not ctx.session_id:
        return None
    tool_input = event.get("tool_input") or {}
    model = tool_input.get("model") if isinstance(tool_input.get("model"), str) else ""
    kind = tool_input.get("subagent_type") if isinstance(tool_input.get("subagent_type"), str) else ""
    prompt = tool_input.get("prompt") if isinstance(tool_input.get("prompt"), str) else ""
    expensive = "fork, тобто модель батьківської сесії" if kind == "fork" else model if EXPENSIVE.search(model) else ""
    if expensive and not REASON.search(prompt):
        return {"decision": "deny", "reason": (
            f"Підагента на дорожчій моделі ({expensive}) запускай лише з окремим рядком у промпті підагента: «Причина "
            "моделі: <чому саме ця модель>» — щонайменше 10 знаків після двокрапки. Без причини прибери `model`: типову "
            "модель підагентів задають налаштування ролі; для fork обери інший тип підагента.")}
    ctx.subagent_admission = lambda: admit(event, ctx)
    return None


def admit(event: dict, ctx) -> Optional[dict]:
    """Commit quota only after the coordinator has accepted every other guard's decision."""
    limit = int(ctx.config.get("subagent_limit") or 0)
    call = str(event.get("tool_use_id") or "")
    used, already = count(ctx, call, limit)
    if already:
        return None
    if used >= limit:
        return {"decision": "deny", "reason": (
            f"У цій сесії вже {plural(used, 'підагент', 'підагенти', 'підагентів')}, ліміт — {limit} "
            "(параметр subagent_limit). Зроби решту сам або попроси людину підняти ліміт.")}
    return None


def count(ctx, call: str, limit: int):
    """(calls allowed before this one, whether this call was already allowed) and record it if it fits."""
    digest = hashlib.sha256(ctx.session_id.encode("utf-8")).hexdigest()[:32]
    path = ctx.state_dir / "subagents" / f"{digest}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_suffix(".lock"), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            calls = json.loads(path.read_text(encoding="utf-8")).get("calls", [])
        except (OSError, ValueError, AttributeError):
            calls = []
        if call and call in calls:
            return len(calls), True
        if len(calls) < limit:
            calls.append(call or f"unnamed-{len(calls)}")
            temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
            temporary.write_text(json.dumps({"calls": calls}) + "\n", encoding="utf-8")
            os.replace(temporary, path)
            return len(calls) - 1, False
        return len(calls), False
