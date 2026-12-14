"""Decide whether a role may call an MCP tool."""
from __future__ import annotations

import json
import re
from fnmatch import fnmatchcase
from typing import Optional

EVENTS = ("PreToolUse",)
ORDER = 15
KIND = "guard"
READ_VERBS = {"describe", "fetch", "find", "get", "list", "read", "search", "show", "view"}
CONJUNCTIONS = {"and", "or", "then", "plus"}
REQUEST_QUALIFIERS = {"merge", "pull"}
READ_OBJECT_WORDS = {
    "attachment", "attachments", "board", "boards", "branch", "branches", "by",
    "calendar", "calendars", "channel", "channels", "check", "checks", "code", "comment", "comments",
    "commit", "commits", "contact", "contacts", "content", "contents", "conversation", "conversations", "current",
    "diff", "diffs", "discussion", "discussions", "doc", "docs", "document", "documentation", "documents",
    "draft", "drafts", "email", "emails", "event", "events", "file", "files", "folder", "folders",
    "group", "groups", "history", "issue", "issues", "item", "items", "jira", "label", "labels", "latest",
    "log", "logs", "me", "member", "members", "message", "messages", "metadata", "milestone", "milestones",
    "my", "note", "notes", "page", "pages", "permission", "permissions", "pipeline", "pipelines",
    "presentation", "presentations", "profile", "profiles", "project", "projects", "recent", "release", "releases",
    "repositories", "repository", "request", "requests", "review", "reviews", "run", "runs",
    "sheet", "sheets", "space", "spaces", "sprint", "sprints", "status", "statuses",
    "tag", "tags", "task", "tasks", "team", "teams", "thread", "threads", "tree", "trees",
    "user", "users", "value", "values", "version", "versions", "wiki", "work", "workflow", "workflows",
}
ACTION_NAME = re.compile(r"[A-Za-z0-9]+(?:[_.-][A-Za-z0-9]+)*")
WORD_BOUNDARY = re.compile(r"[_.-]|(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")


def _read_action_problem(action: str) -> Optional[str]:
    if not ACTION_NAME.fullmatch(action):
        return "Не розпізнано формат назви дії."
    labels = WORD_BOUNDARY.split(action)
    words = [label.lower() for label in labels]
    expects_verb = True
    for index, (word, label) in enumerate(zip(words, labels)):
        if expects_verb:
            if word not in READ_VERBS:
                return f"Слово `{label}` не є дієсловом читання."
            expects_verb = False
        elif word in CONJUNCTIONS:
            expects_verb = True
        elif word in REQUEST_QUALIFIERS:
            if index + 1 == len(words) or words[index + 1] not in ("request", "requests"):
                return f"Слово `{label}` розпізнається лише перед `request` або `requests`."
        elif word not in READ_OBJECT_WORDS:
            return f"Слова `{label}` немає в переліку читань."
    if expects_verb:
        return f"Після `{labels[-1]}` потрібне дієслово читання."
    return None


def is_read_action(action: str) -> bool:
    return _read_action_problem(action) is None


def handle(event: dict, ctx) -> Optional[dict]:
    tool = event.get("tool_name") or ""
    if ctx.role is None or not tool.startswith("mcp__"):
        return None
    if any(fnmatchcase(tool, pattern) for pattern in ctx.config["mcp_deny"]):
        return {"decision": "deny", "reason": f"Дію `{tool}` відхилено за параметром `mcp_deny`. Його задає людина."}
    if tool in ctx.config["mcp_allow"]:
        return {"decision": "allow"}
    server, _, action = tool[len("mcp__"):].partition("__")
    problem = _read_action_problem(action) if server else "Не розпізнано формат повної назви MCP."
    if problem is None:
        return {"decision": "allow"}
    if ctx.role == "manager":
        return {"decision": "ask", "reason": f"Дія MCP `{tool}` може змінити дані. Погодь цей виклик, якщо дозволяєш дію."}
    return {"decision": "deny", "reason": (
        f"Дію `{tool}` відхилено. {problem} Людина може дозволити перевірену дію точним значенням у `mcp_allow`.\n"
        f'"mcp_allow": {json.dumps([tool], ensure_ascii=False)}')}
