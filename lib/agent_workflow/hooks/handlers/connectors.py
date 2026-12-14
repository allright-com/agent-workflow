"""Decide whether a role may call an MCP tool."""
from __future__ import annotations

import re
from fnmatch import fnmatchcase
from typing import Optional

EVENTS = ("PreToolUse",)
ORDER = 15
KIND = "guard"
READ_VERBS = {"get", "list", "search", "read", "fetch", "find", "describe", "show", "view"}
CHANGE_OR_EXECUTE_VERBS = {
    "add", "append", "apply", "approve", "archive", "assign", "attach", "call", "cancel", "change", "clear", "close",
    "commit", "copy", "create", "delete", "deploy", "detach", "disable", "drop", "edit", "enable", "execute", "grant",
    "import", "insert", "install", "invoke", "merge", "modify", "move", "mutate", "notify", "patch", "post", "publish",
    "purge", "put", "query", "reject", "remove", "rename", "replace", "reset", "restore", "revoke", "run", "save",
    "schedule", "send", "set", "share", "start", "stop", "submit", "sync", "trash", "trigger", "truncate", "update",
    "upload", "upsert", "write",
}
ACTION_NAME = re.compile(r"[A-Za-z0-9]+(?:[_.-][A-Za-z0-9]+)*")
WORD_BOUNDARY = re.compile(r"[_.-]|(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")


def is_read_action(action: str) -> bool:
    if not ACTION_NAME.fullmatch(action):
        return False
    verb, *words = WORD_BOUNDARY.split(action)
    return verb in READ_VERBS and CHANGE_OR_EXECUTE_VERBS.isdisjoint(word.lower() for word in words)


def handle(event: dict, ctx) -> Optional[dict]:
    tool = event.get("tool_name") or ""
    if ctx.role is None or not tool.startswith("mcp__"):
        return None
    if any(fnmatchcase(tool, pattern) for pattern in ctx.config["mcp_deny"]):
        return {"decision": "deny", "reason": f"Дію `{tool}` відхилено за параметром `mcp_deny`. Його задає людина."}
    server, _, action = tool[len("mcp__"):].partition("__")
    if any(fnmatchcase(tool, pattern) for pattern in ctx.config["mcp_allow"]):
        return {"decision": "allow"}
    if server and is_read_action(action):
        return {"decision": "allow"}
    if ctx.role == "manager":
        return {"decision": "ask", "reason": f"Дія MCP `{tool}` може змінити дані. Погодь цей виклик, якщо дозволяєш дію."}
    return {"decision": "deny", "reason": (
        f"Дію `{tool}` відхилено. Людина може дозволити її в параметрі `mcp_allow` після перевірки дії.")}
