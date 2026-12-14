"""Decide whether a role may call an MCP tool."""
from __future__ import annotations

import re
from fnmatch import fnmatchcase
from typing import Optional

EVENTS = ("PreToolUse",)
ORDER = 15
KIND = "guard"
READ_ACTION = re.compile(r"^(?:get|list|search|read|fetch|query|find|describe|show|view)(?:$|[_.-]|[A-Z])")


def handle(event: dict, ctx) -> Optional[dict]:
    tool = event.get("tool_name") or ""
    if ctx.role is None or not tool.startswith("mcp__"):
        return None
    if any(fnmatchcase(tool, pattern) for pattern in ctx.config["mcp_deny"]):
        return {"decision": "deny", "reason": f"Дію `{tool}` відхилено за параметром `mcp_deny`. Його задає людина."}
    server, _, action = tool[len("mcp__"):].partition("__")
    if any(fnmatchcase(tool, pattern) for pattern in ctx.config["mcp_allow"]):
        return {"decision": "allow"}
    if server and "__" not in action and READ_ACTION.match(action):
        return {"decision": "allow"}
    if ctx.role == "manager":
        return {"decision": "ask", "reason": f"Дія MCP `{tool}` може змінити дані. Погодь цей виклик, якщо дозволяєш дію."}
    return {"decision": "deny", "reason": (
        f"Дію `{tool}` відхилено. Людина може дозволити її в параметрі `mcp_allow` після перевірки дії.")}
