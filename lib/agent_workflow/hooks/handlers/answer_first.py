"""Who started the turn decides how full the answer is.

A turn started by the human gets the answer first. A completion notification of a background task that
was launched in the human's turn, or in a turn that continued it, and that is `agent-workflow wait` or
has `aw-followup:result` in its description, continues the human's request: the full result goes there.
The manager summarizes changes after a long human pause and gives a short reply to service turns.
The time limit stops the manager's own tools in human turns.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path
from typing import Optional

from agent_workflow import paths, transcript
from agent_workflow.registry import store, watch

EVENTS = ("UserPromptSubmit", "PreToolUse")
ORDER = 40
KIND = "advisory"

MARKER = "aw-followup:result"
SLEEP_COMMAND = re.compile(r"^\s*sleep\s+\d+(?:\.\d+)?\s*$")
SUMMARY_DESCRIPTION = re.compile(r'Background command "(.*)" (?:completed|failed|was stopped)', re.S)
SESSION_MESSAGE_PREFIXES = ("<cross-session-message", "<agent-message",
                            "Another Claude session sent a message", "[Cross-session idle notice]")
CURRENT_PROMPT_WINDOW_SECONDS = 120
KEEP_TURNS = 200


def handle(event: dict, ctx) -> Optional[dict]:
    if ctx.role is None or not ctx.session_id:
        return None
    if ctx.event_name == "PreToolUse":
        return time_limit(event, ctx)
    with store.Locked(ctx.session_id):
        return on_prompt(event, ctx)


def state_file(ctx) -> Path:
    digest = hashlib.sha256(ctx.session_id.encode("utf-8")).hexdigest()[:32]
    return ctx.state_dir / "turns" / f"{digest}.json"


def load(ctx) -> dict:
    try:
        data = json.loads(state_file(ctx).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    return data if isinstance(data, dict) and isinstance(data.get("turns"), dict) else {"format": 1, "turns": {}}


def save(ctx, state: dict) -> None:
    turns = state["turns"]
    if len(turns) > KEEP_TURNS:
        for key in sorted(turns, key=lambda k: turns[k].get("at") or 0)[:len(turns) - KEEP_TURNS]:
            del turns[key]
    paths.atomic_write_json(state_file(ctx), state)


def prompt_source(text: Optional[str], record: Optional[dict] = None) -> Optional[str]:
    """Classify prompt text and any available provenance metadata."""
    source = transcript.prompt_source(text)
    if isinstance(text, str) and text.lstrip().startswith(SESSION_MESSAGE_PREFIXES):
        return "session"
    if source != "human" or record is None:
        return source
    payload = record.get("attachment") if record.get("type") == "attachment" else record
    if not isinstance(payload, dict) or payload.get("isMeta") or record.get("promptSource") == "system":
        return "other"
    origin = payload.get("origin")
    kind = origin.get("kind") if isinstance(origin, dict) else None
    if kind == "task-notification":
        return "notification"
    return "human" if kind in (None, "human") else "other"


def on_prompt(event: dict, ctx) -> Optional[dict]:
    prompt = event.get("prompt") if isinstance(event.get("prompt"), str) else ""
    prompt_id = event.get("prompt_id") if isinstance(event.get("prompt_id"), str) else None
    now = time.time()
    source = prompt_source(prompt, event)
    if source is None:
        return None
    state = load(ctx)
    if prompt_id and prompt_id in state["turns"]:
        return None
    context = None
    if source == "human":
        kind = "human"
        parts = []
        if ctx.role == "manager":
            summary = away_summary(event, prompt, prompt_id, now, int(ctx.config["away_summary_min"]))
            if summary:
                parts.append(summary)
            limit = int(ctx.config.get("turn_time_limit_min") or 0)
            if limit:
                parts.append(f"Ліміт часу на відповідь — {limit} хв від повідомлення людини. Після цього інструменти "
                             "зупиняться, крім фонового очікування. Спершу відповідь, записи для себе після неї.")
            parts.append('Числа в рішенні людині — з проду або підписані "дев" / "локально"; "готово" для людей — '
                         'лише з відповідним файлом звірки з живим, інакше для цього предмета прямо "на живому не звірено".')
        context = " ".join(parts)
    elif source == "notification":
        kind, label = classify_notification(prompt, event.get("transcript_path") or "", state)
        if kind == "result":
            context = continuation_text(label)
        elif ctx.role == "manager":
            task_name = f" «{label}»" if label else ""
            context = manager_service_text("сповіщення фонової задачі" + task_name)
        else:
            context = service_text(label)
    else:
        kind = "service"
        if source == "session" and ctx.role == "manager":
            context = manager_service_text("повідомлення з іншої сесії")
    prompt_id = prompt_id or f"t{now:.3f}"
    state["turns"][prompt_id] = {"kind": kind, "at": now}
    state["current"] = prompt_id
    save(ctx, state)
    return {"context": context} if context else None


def away_summary(event: dict, prompt: str, prompt_id: Optional[str], now: float, threshold: int) -> Optional[str]:
    path = event.get("transcript_path")
    if not threshold or not isinstance(path, str) or not path:
        return None
    previous = previous_human_time(path, prompt, prompt_id, now)
    if previous is None or now - previous < threshold * 60:
        return None
    hours, minutes = divmod(int((now - previous) // 60), 60)
    duration = f"{hours} год {minutes} хв" if hours else f"{minutes} хв"
    return (f"Людина мовчала {duration}. Почни з короткого підсумку до пʼяти рядків. Скажи, що змінилося за перерву "
            'і чи чекає щось від неї. Якщо дій не потрібно, досить слова "нічого". Потім відповідай на її повідомлення.')


def previous_human_time(path: str, prompt: str, prompt_id: Optional[str], now: float) -> Optional[float]:
    newest = True
    entries = list(transcript.prompt_entries(transcript.records(path)))
    for _, record in reversed(entries):
        payload = record
        if record.get("type") == "attachment":
            payload = record.get("attachment")
            if not isinstance(payload, dict) or payload.get("commandMode") != "prompt":
                continue
        text = transcript.prompt_text(record)
        if prompt_source(text, record) != "human":
            continue
        logged_id = record.get("promptId") or payload.get("promptId")
        if prompt_id and logged_id == prompt_id:
            newest = False
            continue
        at = transcript.timestamp(payload)
        if at is None and payload is not record:
            at = transcript.timestamp(record)
        if at is None or at > now:
            continue
        # When IDs are unavailable, only skip the newest recent match.
        if newest and not (prompt_id and logged_id) and text.strip() == prompt.strip() \
                and now - at < CURRENT_PROMPT_WINDOW_SECONDS:
            newest = False
            continue
        return at
    return None


def classify_notification(prompt: str, transcript_path: str, state: dict):
    """("result" or "service", label of the task) for a completion notification."""
    entries = transcript.records(transcript_path)
    classified = [_classify_fields(fields, entries, state) for fields in transcript.notification_blocks(prompt)]
    return next((item for item in classified if item[0] == "result"), classified[0] if classified else ("service", ""))


def _classify_fields(fields: dict, entries: list, state: dict):
    launch = transcript.launch_of(entries, fields.get("task-id"), fields.get("tool-use-id"))
    if launch is None:
        found = SUMMARY_DESCRIPTION.search(fields.get("summary") or "")
        description = found.group(1) if found else ""
        # The launch is outside the readable transcript: trust only the explicit marker.
        return ("result" if MARKER in description else "service"), label_of(description, fields.get("task-id", ""))
    marked = MARKER in (launch.get("description") or "") or watch.selection(launch.get("command")) is not None
    label = label_of(launch.get("description") or "", launch.get("command") or "")
    if not marked:
        return "service", label
    prompt_id = launch.get("prompt_id") or ""
    launched_in = state["turns"].get(prompt_id, {}).get("kind")
    if launched_in is None:
        start = transcript.prompt_records(entries).get(prompt_id)
        if start is not None:
            record = entries[start["record_index"]]
            launched_in = prompt_source(transcript.prompt_text(record), record)
    return ("result" if launched_in in ("human", "result") else "service"), label


def label_of(description: str, fallback: str) -> str:
    """How the task is named to the model: its description without the marker, else the command or id."""
    return description.replace(MARKER, "").strip(" :;,-—") or fallback[:80]


def continuation_text(label: str) -> str:
    return (f"Це сповіщення продовжує прохання людини: фонову задачу «{label}» запущено в її ході. "
            "Віддай людині повний результат прохання так, ніби відповідаєш на її повідомлення, а не одним рядком.")


def service_text(label: str) -> str:
    return (f"Службове сповіщення: фонова задача «{label}» завершилась, а людина цього ходу не починала. "
            "Відповідай коротко — що сталося, одним-двома реченнями; повний звіт — лише якщо людині треба щось вирішити.")


def manager_service_text(source: str) -> str:
    return (f"Службове повідомлення. Цей хід почало {source}. Якщо від людини нічого не треба, закінчи хід одним рядком "
            "про те, що сталося, а подробиці запиши у файл стану. Якщо потрібна дія людини, почни з «Чекає від тебе:» "
            "і коротко скажи, що саме.")


def time_limit(event: dict, ctx) -> Optional[dict]:
    if ctx.role != "manager" or event.get("agent_id"):
        return None
    limit = int(ctx.config.get("turn_time_limit_min") or 0)
    if not limit:
        return None
    state = load(ctx)
    current = state["turns"].get(state.get("current") or "", {})
    if current.get("kind") != "human" or not current.get("at"):
        return None
    elapsed = time.time() - float(current["at"])
    if elapsed < limit * 60:
        return None
    tool_input = event.get("tool_input") or {}
    command = tool_input.get("command") or ""
    if event.get("tool_name") == "Bash" and tool_input.get("run_in_background") is True \
            and (watch.selection(command) is not None or SLEEP_COMMAND.fullmatch(command)):
        return None
    minutes = int(elapsed // 60)
    return {"decision": "deny", "reason": (
        f"Від повідомлення людини минуло {minutes} хв, ліміт часу на відповідь — {limit} хв (параметр turn_time_limit_min). "
        "Відповідай людині тим, що вже знаєш: що знайшов і що лишилось. Щоб доробити, перед фінальною відповіддю "
        f"запусти фоном `sleep 1` з описом `{MARKER}`: сповіщення відкриє хід, у якому ти віддаси повний результат.")}
