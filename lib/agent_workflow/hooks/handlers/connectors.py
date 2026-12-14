"""Decide whether a role may call an MCP tool."""
from __future__ import annotations

import re
from fnmatch import fnmatchcase
from typing import Optional

EVENTS = ("PreToolUse",)
ORDER = 15
KIND = "guard"
READ_VERBS = {"get", "list", "search", "read", "fetch", "find", "describe", "show", "view"}
CONJUNCTIONS = {"and", "or", "then", "plus"}
READ_OBJECTS = {
    ("commit",), ("commits",),
    ("run",), ("runs",),
    ("merge", "request"), ("merge", "requests"),
    ("pull", "request"), ("pull", "requests"),
    ("workflow", "run"), ("workflow", "runs"),
}
CHANGE_OR_EXECUTE_VERBS = {
    "ack", "acknowledge", "add", "append", "apply", "approve", "archive", "assign", "attach", "call", "cancel",
    "change", "claim", "clear", "close", "commit", "copy", "create", "decrement", "delete", "deploy", "detach",
    "disable", "drop", "edit", "enable", "execute", "grant", "import", "increment", "insert", "install", "invoke",
    "lock", "mark", "merge", "modify", "move", "mutate", "notify", "patch", "pin", "post", "publish", "pull",
    "purge", "put", "query", "reject", "remove", "rename", "reopen", "replace", "reset", "restore", "revoke", "run",
    "save", "schedule", "send", "set", "share", "star", "start", "stop", "submit", "subscribe", "sync", "trash",
    "trigger", "truncate", "unarchive", "unassign", "unclaim", "unlock", "unpin", "unstar", "unsubscribe", "unvote",
    "update", "upload", "upsert", "vote", "write",
}
ACTION_NAME = re.compile(r"[A-Za-z0-9]+(?:[_.-][A-Za-z0-9]+)*")
WORD_BOUNDARY = re.compile(r"[_.-]|(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")


def is_read_action(action: str) -> bool:
    if not ACTION_NAME.fullmatch(action):
        return False
    verb, *tail = WORD_BOUNDARY.split(action)
    if verb not in READ_VERBS:
        return False
    words = tuple(word.lower() for word in tail)
    if words in READ_OBJECTS:
        return True
    for index, word in enumerate(words):
        stem = word.rstrip("0123456789")
        if stem in CHANGE_OR_EXECUTE_VERBS:
            return False
        if stem in CONJUNCTIONS and (index + 1 == len(words) or words[index + 1] not in READ_VERBS):
            return False
    return True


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
