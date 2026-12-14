"""One entry point for every Claude Code hook event the plugin listens to.

Each module in `agent_workflow/hooks/handlers/` declares EVENTS, ORDER, KIND and handle(event, ctx).
The coordinator calls the modules registered for the event, merges their answers and prints the
only stdout Claude Code receives. Merge rules: on PreToolUse `deny` beats `ask`, which beats `allow`; on Stop only the
first `block` by ORDER counts and only while `stop_hook_active` is false; contexts are joined by
ORDER under one shared cap.
"""
from __future__ import annotations

import importlib
import json
import os
import re
import sys
import time
import traceback
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

LIB = Path(__file__).resolve().parents[2]
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))

from agent_workflow import config as plugin_config  # noqa: E402
from agent_workflow import paths  # noqa: E402

HANDLERS_DIR = LIB / "agent_workflow" / "hooks" / "handlers"
REQUIRED_PRETOOL_GUARDS = {"connectors", "outbound", "subagents", "write_scope"}
DECLARED_KIND = re.compile(r"""^KIND\s*(?::[^=]*)?=\s*["'](guard|advisory)["']""", re.M)
CONTEXT_EVENTS = {"SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse", "PostToolUseFailure"}
LOG_KEEP_DAYS = 14


class Context:
    """What a handler knows about the session besides the raw event."""

    def __init__(self, event: dict, environ: Optional[Dict[str, str]] = None, event_name: Optional[str] = None) -> None:
        env = os.environ if environ is None else environ
        role = env.get("AW_ROLE") or None
        self.role = role if role in paths.ROLES else None
        self.unknown_role = role if role and role not in paths.ROLES else None
        self.task = env.get("AW_TASK") or None
        self.topic_root = Path(env["AW_TOPIC"]) if env.get("AW_TOPIC") else None
        self.workdir = Path(env["AW_WORKDIR"]) if env.get("AW_WORKDIR") else None
        # The event names the live session; AW_SESSION_ID names the launch and differs in a nested
        # `claude -p` started from a role session or after /clear.
        self.launch_session = env.get("AW_SESSION_ID") or None
        event_session = event.get("session_id") if isinstance(event.get("session_id"), str) else None
        self.session_id = event_session or self.launch_session
        self.nested = bool(self.launch_session and event_session and event_session != self.launch_session)
        self.parent_session = env.get("AW_PARENT_SESSION") or None
        self.launch_id = env.get("AW_LAUNCH_ID") or None
        self.profile = env.get("AW_PROFILE") or None
        self.plugin_root = Path(env["CLAUDE_PLUGIN_ROOT"]) if env.get("CLAUDE_PLUGIN_ROOT") else paths.plugin_root()
        self.state_dir = paths.state_dir()
        self.config_problems: List[str] = []
        self.config = plugin_config.load(env, self.config_problems)
        self.context_remaining_chars = int(self.config["context_cap_chars"])
        self.event_name = event_name or (event.get("hook_event_name") if isinstance(event.get("hook_event_name"), str)
                                         else None)
        self.subagent_admission: Optional[Callable[[], Optional[dict]]] = None


def discover(directory: Path = HANDLERS_DIR) -> Tuple[List[object], List[Tuple[str, str, str]]]:
    """Return handlers in ORDER and (name, kind, error) for discovery failures."""
    modules, failures = [], []
    missing = REQUIRED_PRETOOL_GUARDS.copy()
    for path in sorted(directory.glob("*.py")):
        name = path.stem
        if name.startswith("_") or not path.is_file():
            continue
        required = name in REQUIRED_PRETOOL_GUARDS
        missing.discard(name)
        try:
            module = importlib.import_module(f"agent_workflow.hooks.handlers.{name}")
        except Exception as error:  # a broken module must not silence the others
            kind = "guard" if required else declared_kind(path)
            failures.append((name, kind, f"{type(error).__name__}: {error}"))
            continue
        events = getattr(module, "EVENTS", None)
        has_handle = callable(getattr(module, "handle", None))
        has_events = isinstance(events, (tuple, list))
        if required:
            problem = None
            if not has_handle:
                problem = "бракує функції `handle`"
            elif not has_events or "PreToolUse" not in events:
                problem = "бракує події `PreToolUse` в `EVENTS`"
            elif getattr(module, "KIND", None) != "guard":
                problem = "потрібен `KIND = 'guard'`"
            if problem:
                failures.append((name, "guard", problem))
                continue
        if has_handle and has_events:
            modules.append(module)
    failures.extend((name, "guard", "бракує файла модуля") for name in sorted(missing))
    modules.sort(key=lambda module: (int(getattr(module, "ORDER", 50)), module.__name__))
    return modules, failures


def declared_kind(path: Path) -> str:
    """KIND read from the source of a module that does not import; unknown counts as a guard."""
    try:
        match = DECLARED_KIND.search(path.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        match = None
    return match.group(1) if match else "guard"


def module_name(module: object) -> str:
    return getattr(module, "__name__", "?").rsplit(".", 1)[-1]


def run_handlers(event_name: str, event: dict, ctx: Context, modules: Sequence[object],
                 failures: Sequence[Tuple[str, str, str]] = ()) -> Tuple[List[Tuple[object, dict]], List[dict]]:
    """Results as (module, answer) pairs in ORDER, plus a trace for the journal."""
    if event_name == "SessionStart" and event.get("source") == "compact" and ctx.role == "manager":
        # Leave room for review findings and source pointers before repeating the role hint.
        modules = sorted(modules, key=lambda module: module_name(module) == "role_context")
    results: List[Tuple[object, dict]] = []
    trace: List[dict] = []
    for name, kind, error in failures:
        trace.append({"handler": name, "kind": kind, "error": error, "phase": "import"})
        # Discovery failures close the tool gate without blocking Stop.
        if kind == "guard" and ctx.role and event_name == "PreToolUse":
            results.append((None, {"decision": "deny", "reason": broken_text(name, f"`{name}`: {error}")}))
    for module in modules:
        if event_name not in getattr(module, "EVENTS", ()):
            continue
        name = module_name(module)
        started = time.perf_counter()
        try:
            previous, _ = join_contexts(results, int(ctx.config["context_cap_chars"]))
            ctx.context_remaining_chars = max(
                0, int(ctx.config["context_cap_chars"]) - len(previous) - (2 if previous else 0))
            answer = module.handle(event, ctx)
        except Exception as error:  # a handler bug must not take the session down
            answer = None
            entry = {"handler": name, "kind": getattr(module, "KIND", "advisory"),
                     "error": f"{type(error).__name__}: {error}",
                     "where": traceback.format_exc(limit=3)[-600:]}
            if getattr(module, "KIND", "advisory") == "guard" and event_name in ("PreToolUse", "Stop"):
                answer = {"decision": _closed_decision(event_name), "reason": broken_text(name, entry["error"])}
            trace.append(entry)
        elapsed = round((time.perf_counter() - started) * 1000, 1)
        if isinstance(answer, dict) and answer:
            results.append((module, answer))
            trace.append({"handler": name, "decision": answer.get("decision"), "ms": elapsed,
                          "context_chars": len(answer.get("context") or "")})
        elif ctx.role and event_name == "PreToolUse" and getattr(module, "KIND", "advisory") == "guard":
            trace.append({"handler": name, "decision": None, "ms": elapsed})
    return results, trace


def _closed_decision(event_name: str) -> str:
    return "deny" if event_name == "PreToolUse" else "block"


GUARD_NAMES = {"write_scope": "межа запису", "outbound": "текст на GitHub і атрибуція", "subagents": "ліміт підагентів",
               "coordinator": "обробник подій", "connectors": "межа дій MCP"}


def broken_text(name: str, error: str) -> str:
    return (f"Дію відхилено: хук agent-workflow «{GUARD_NAMES.get(name, name)}» дав збій ({error[:200]}). "
            "Перевір встановлення: `agent-workflow doctor`.")


def join_contexts(results: Sequence[Tuple[object, dict]], cap: int) -> Tuple[str, int]:
    """Contexts in ORDER under one cap; returns the text and how many characters were cut."""
    parts, used, cut = [], 0, 0
    for _, answer in results:
        text = (answer.get("context") or "").strip()
        if not text:
            continue
        separator = 2 if parts else 0
        room = cap - used - separator
        if room <= 0:
            cut += len(text)
            continue
        if len(text) > room:
            marker = " … [обрізано: перевищено ліміт довжини підказки]"
            keep = max(0, room - len(marker))
            cut += len(text) - keep
            text = text[:keep].rstrip() + marker if keep else ""
            if not text:
                continue
        parts.append(text)
        used += len(text) + separator
    return "\n\n".join(parts), cut


def merge(event_name: str, event: dict, results: Sequence[Tuple[object, dict]], context: str) -> Optional[object]:
    """The single answer for Claude Code: a JSON object, plain text (PreCompact) or None."""
    if event_name == "PreToolUse":
        denies = [answer.get("reason") or "" for _, answer in results if answer.get("decision") == "deny"]
        asks = [answer.get("reason") or "" for _, answer in results if answer.get("decision") == "ask"]
        output: Dict[str, object] = {"hookEventName": "PreToolUse"}
        if denies:
            output.update(permissionDecision="deny", permissionDecisionReason="\n\n".join(r for r in denies if r))
        elif asks:
            output.update(permissionDecision="ask", permissionDecisionReason="\n\n".join(r for r in asks if r))
        elif any(answer.get("decision") == "allow" for _, answer in results):
            output["permissionDecision"] = "allow"
        if context:
            output["additionalContext"] = context
        return {"hookSpecificOutput": output} if len(output) > 1 else None
    if event_name == "Stop":
        if event.get("stop_hook_active"):
            return None
        for _, answer in results:
            if answer.get("decision") == "block" and answer.get("reason"):
                # Rendered as hook feedback, not an error: same loop guards as decision=block.
                return {"hookSpecificOutput": {"hookEventName": "Stop", "additionalContext": answer["reason"]}}
        return None
    if event_name == "UserPromptSubmit":
        blocks = [answer.get("reason") or "" for _, answer in results if answer.get("decision") == "block"]
        if blocks:
            return {"decision": "block", "reason": "\n\n".join(r for r in blocks if r)}
    if event_name == "PreCompact":
        return context or None
    if event_name in CONTEXT_EVENTS and context:
        return {"hookSpecificOutput": {"hookEventName": event_name, "additionalContext": context}}
    return None


def admit_subagent(ctx: Context, decision: Optional[str], trace: List[dict]) -> Optional[dict]:
    """Commit the quota after forming the final answer, while the call can still be denied atomically."""
    admission, ctx.subagent_admission = ctx.subagent_admission, None
    if admission is None or decision in ("deny", "ask"):
        return None
    try:
        answer = admission()
    except Exception as error:
        detail = f"{type(error).__name__}: {error}"
        answer = {"decision": "deny", "reason": broken_text("subagents", detail)}
        trace.append({"handler": "subagents", "phase": "admission", "error": detail})
    trace.append({"handler": "subagents", "phase": "admission",
                  "decision": answer.get("decision") if answer else "allow"})
    return answer


def journal(entry: dict) -> None:
    """One JSON line per event of a role session, or where the plugin acted; no prompts, no commands."""
    try:
        directory = paths.logs_dir()
        directory.mkdir(parents=True, exist_ok=True)
        day = time.strftime("%Y-%m-%d", time.gmtime())
        with open(directory / f"hooks-{day}.jsonl", "a", encoding="utf-8") as stream:
            stream.write(json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n")
        if entry.get("event") == "SessionStart":
            prune_journals(directory)
    except OSError:
        pass


def prune_journals(directory: Path) -> None:
    horizon = time.time() - LOG_KEEP_DAYS * 86400
    for path in directory.glob("hooks-*.jsonl"):
        try:
            if path.stat().st_mtime < horizon:
                path.unlink()
        except OSError:
            continue


def read_event(stream) -> dict:
    try:
        event = json.load(stream)
    except (ValueError, OSError) as error:
        raise ValueError("вхід події не читається як JSON") from error
    if not isinstance(event, dict):
        raise ValueError("вхід події має бути об'єктом JSON")
    return event


def validate_pretool(event: dict) -> None:
    tool, fields = event.get("tool_name"), event.get("tool_input")
    if not isinstance(tool, str) or not tool.strip() or not isinstance(fields, dict):
        raise ValueError("подія PreToolUse потребує tool_name і об'єкта tool_input")
    required = {"Bash": "command", "Write": "file_path", "Edit": "file_path", "NotebookEdit": "notebook_path"}
    if tool in required:
        value = fields.get(required[tool])
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"подія {tool} потребує непорожнього рядка {required[tool]}")


def doctor_probe(event: dict) -> Optional[str]:
    """Only doctor opts into recording labels for its two exact Write requests; no file text is logged."""
    if event.get("tool_name") != "Write":
        return None
    try:
        probes = json.loads(os.environ.get("AW_DOCTOR_PROBES") or "{}")
        fields = event["tool_input"]
        target = Path(fields["file_path"])
        target = (Path(event.get("cwd") or os.getcwd()) / target).resolve()
        for label in ("allowed", "forbidden"):
            probe = probes.get(label) or {}
            if str(target) == probe.get("file_path") and fields.get("content") == probe.get("content"):
                return label
    except (ValueError, TypeError, KeyError, AttributeError, OSError):
        pass
    return None


def main(argv: Sequence[str], stdin=None, stdout=None,
         discover_handlers: Callable[[], Tuple[List[object], list]] = discover) -> int:
    started = time.perf_counter()
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    event_name = argv[1] if len(argv) > 1 else ""
    try:
        event = read_event(stdin)
    except ValueError as error:
        return fail_closed(argv, error, stdout)
    ctx = Context(event, event_name=event_name)
    if ctx.role and event_name == "PreToolUse":
        try:
            validate_pretool(event)
        except ValueError as error:
            return fail_closed(argv, error, stdout)
    modules, failures = discover_handlers()
    results, trace = run_handlers(event_name, event, ctx, modules, failures)
    context, cut = join_contexts(results, int(ctx.config["context_cap_chars"]))
    answer = merge(event_name, event, results, context)
    if event_name == "PreToolUse":
        quota = admit_subagent(ctx, outcome(event_name, answer), trace)
        if quota:
            results.append((None, quota))
            answer = merge(event_name, event, results, context)
    if isinstance(answer, dict):
        stdout.write(json.dumps(answer, ensure_ascii=False) + "\n")
    elif isinstance(answer, str):
        stdout.write(answer + "\n")
    if ctx.role is None and not trace and answer is None:
        return 0  # a session without a role where the plugin did nothing leaves no trace
    journal({key: value for key, value in {
        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "event": event_name,
        "session_id": ctx.session_id, "role": ctx.role, "task": ctx.task, "launch_id": ctx.launch_id,
        "nested": ctx.nested or None, "tool": event.get("tool_name"), "source": event.get("source"),
        "tool_use_id": event.get("tool_use_id") if isinstance(event.get("tool_use_id"), str) else None,
        "probe": doctor_probe(event) if ctx.role == "executor" and event_name == "PreToolUse" else None,
        "trace": trace or None, "output": outcome(event_name, answer), "unknown_role": ctx.unknown_role,
        "config_problems": ctx.config_problems or None, "context_cut": cut or None,
        "ms": round((time.perf_counter() - started) * 1000, 1),
    }.items() if value is not None})
    return 0


def outcome(event_name: str, answer: Optional[object]) -> Optional[str]:
    if isinstance(answer, str):
        return "text"
    if not isinstance(answer, dict):
        return None
    if event_name == "Stop":
        return "block"
    specific = answer.get("hookSpecificOutput") or {}
    return specific.get("permissionDecision") or answer.get("decision") or "context"


def fail_closed(argv: Sequence[str], error: Exception, stdout=None) -> int:
    """The coordinator itself broke: a role session's tool call is refused, everything else proceeds."""
    stdout = sys.stdout if stdout is None else stdout
    if len(argv) > 1 and argv[1] == "PreToolUse" and os.environ.get("AW_ROLE") in paths.ROLES:
        stdout.write(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": "deny",
            "permissionDecisionReason": broken_text("coordinator", f"{type(error).__name__}: {error}")}},
            ensure_ascii=False) + "\n")
    journal({"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "event": argv[1] if len(argv) > 1 else "",
             "trace": [{"handler": "coordinator", "error": f"{type(error).__name__}: {error}"}]})
    return 0


if __name__ == "__main__":
    if sys.argv[1:] == ["--check-handlers"]:
        _, failures = discover()
        print(json.dumps([f"`{name}`: {error}" for name, kind, error in failures if kind == "guard"]))
        sys.exit(0)
    try:
        exit_code = main(sys.argv)
    except Exception as failure:
        exit_code = fail_closed(sys.argv, failure)
    sys.exit(exit_code)
