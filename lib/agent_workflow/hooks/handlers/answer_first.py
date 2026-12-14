"""Who started the turn decides how full the answer is.

A turn started by the human gets the answer first. A subagent hand-back or a completion notification
from `agent-workflow wait` or an `aw-followup:result` task can continue the human's request when it
was launched in the human's turn or in a turn that continued it.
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
from agent_workflow.records.documents import RecordError
from agent_workflow.records.operations import STATUS_WORDS
from agent_workflow.records.storage import list_names, read_document, read_json
from agent_workflow.registry import states, store, view, watch

EVENTS = ("UserPromptSubmit", "PreToolUse")
ORDER = 40
KIND = "advisory"

MARKER = "aw-followup:result"
SLEEP_COMMAND = re.compile(r"^\s*sleep\s+\d+(?:\.\d+)?\s*$")
SUMMARY_DESCRIPTION = re.compile(r'Background command "(.*)" (?:completed|failed|was stopped)', re.S)
HANDBACK_MARKER = "[Subagent hand-back]"
CURRENT_PROMPT_WINDOW_SECONDS = 120
KEEP_TURNS = 200
SUMMARY_ITEMS = 3
HISTORY_EVENT = re.compile(r"([0-9]+)-[a-z]+\.json")


def handle(event: dict, ctx) -> Optional[dict]:
    if ctx.role is None or not ctx.session_id:
        return None
    if ctx.event_name == "PreToolUse":
        return time_limit(event, ctx)
    if event.get("agent_id"):
        return None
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
    if not isinstance(text, str) or not (head := transcript.source_head(text)):
        return None
    source = transcript.service_source(head)
    if source is not None:
        return source
    if record is None:
        return "human"
    payload = record.get("attachment") if record.get("type") == "attachment" else record
    if not isinstance(payload, dict) or payload.get("isMeta") or record.get("promptSource") == "system":
        return "other"
    if "origin" not in payload:
        return "human"
    origin = payload.get("origin")
    kind = origin.get("kind") if isinstance(origin, dict) else None
    if kind == "task-notification":
        return "notification"
    return "human" if kind == "human" else "other"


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
    path = event.get("transcript_path") or ""
    origin = event.get("origin")
    context = None
    if transcript.is_handback(origin) or (source == "session" and is_handback_message(prompt)):
        kind, context = classify_handback(event, path, prompt_id, state)
    elif source == "human":
        kind = "human"
    elif source == "notification":
        kind, label = classify_notification(prompt, path, state, event)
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
    key = prompt_id or f"t{now:.3f}"
    state["turns"][key] = {"kind": kind, "at": now}
    state["current"] = key
    save(ctx, state)
    if kind == "human" and ctx.role == "manager":
        context = manager_reply(event, ctx, prompt, prompt_id, now)
    return {"context": context} if context else None


def manager_reply(event: dict, ctx, prompt: str, prompt_id: Optional[str], now: float) -> str:
    try:
        summary = away_summary(event, ctx, prompt, prompt_id, now)
    except Exception:
        summary = "Не вдалося звірити записи для підсумку після перерви."
    parts = [summary] if summary else []
    limit = int(ctx.config.get("turn_time_limit_min") or 0)
    if limit:
        parts.append(f"Ліміт часу на відповідь — {limit} хв від повідомлення людини. Після цього інструменти "
                     "зупиняться, крім фонового очікування. Спершу відповідь, записи для себе після неї.")
    parts.append('Числа в рішенні людині — з проду або підписані "дев" / "локально"; "готово" для людей — '
                 'лише з відповідним файлом звірки з живим, інакше для цього предмета прямо "на живому не звірено".')
    return " ".join(parts)


def away_summary(event: dict, ctx, prompt: str, prompt_id: Optional[str], now: float) -> Optional[str]:
    threshold = int(ctx.config["away_summary_min"])
    path = event.get("transcript_path")
    if not threshold or not isinstance(path, str) or not path:
        return None
    previous = previous_human_time(path, prompt, prompt_id, now)
    if previous is None or now - previous < threshold * 60:
        return None
    hours, minutes = divmod(int((now - previous) // 60), 60)
    duration = f"{hours} год {minutes} хв" if hours else f"{minutes} хв"
    facts = away_facts(ctx, previous, now)
    return (f"Людина мовчала {duration}. {facts} Почни з підсумку до пʼяти рядків. Скажи, що змінилося за перерву "
            "і чи чекає щось від неї. Потім відповідай на її повідомлення.")


def away_facts(ctx, previous: float, now: float) -> str:
    if ctx.topic_root is None:
        return "Не вдалося звірити доручення й реєстр: тему сесії не задано."
    tasks, incomplete = changed_tasks(ctx.topic_root, previous)
    facts = []
    if tasks:
        facts.append(f"Доручення за записами — {summary_items(tasks)}.")
    if incomplete:
        facts.append("Частину записів доручень не вдалося звірити.")

    active_states = (*states.BUSY, states.NEEDS_HUMAN, states.INTERRUPTED)
    agents = []
    unreadable = False

    def mark_unreadable():
        nonlocal unreadable
        unreadable = True

    try:
        sessions = [
            session for session in view.collect(now=now, topic=ctx.topic_root, on_unreadable=mark_unreadable)
            if session.session_id != ctx.session_id
            and (session.state in active_states or session.updated_at > previous)
        ]
        for session in sorted(sessions, key=lambda session: (-session.updated_at, session.session_id)):
            identity = store.file_stem(session.session_id)[:8]
            if paths.valid_task_id(session.task):
                identity = f"{session.task} ({identity})"
            agents.append(f"{identity} — {session.label}")
    except (OSError, ValueError, TypeError, AttributeError, OverflowError):
        facts.append("Не вдалося звірити реєстр сесій.")
    else:
        if unreadable:
            facts.append("У реєстрі є непрочитані записи сесій. Підсумок може бути неповним.")
    if agents:
        facts.append(f"Сесії в реєстрі — {summary_items(agents)}.")
    return " ".join(facts) or 'У записах і реєстрі змін не видно. Якщо дій не потрібно, досить слова "нічого".'


def summary_items(items: list) -> str:
    shown = ", ".join(items[:SUMMARY_ITEMS])
    remaining = len(items) - SUMMARY_ITEMS
    return f"{shown}, ще {remaining}" if remaining > 0 else shown


def changed_tasks(topic: Path, previous: float) -> tuple[list[str], bool]:
    records = topic / "records"
    try:
        task_ids = list_names(records)
    except FileNotFoundError:
        return [], False
    except (OSError, RecordError):
        return [], True

    changes = []
    incomplete = False
    for task_id in task_ids:
        if not paths.valid_task_id(task_id):
            continue
        brief = records / task_id / "brief.md"
        try:
            modified = brief.lstat().st_mtime
            header = read_document(brief, "brief", task_id + "-brief")["header"]
            status = header["status"]
            label = f"{task_id} — {STATUS_WORDS[status]}"
            changed_at = (store.epoch(header.get("created-at")) if status == "ready" else
                          last_transition(brief.parent / "history", task_id, status))
            if changed_at is None and "created-at" not in header:
                # A legacy brief without a transition timestamp only proves the record was updated.
                if modified > previous:
                    changes.append((modified, label + " (оновлений запис)"))
            elif changed_at is None:
                incomplete = True
            else:
                # Editing an unissued brief does not create a new task.
                observed = changed_at if status == "ready" else max(modified, changed_at)
                if observed > previous:
                    if changed_at <= previous:
                        label += " (оновлений запис)"
                    changes.append((observed, label))
        except FileNotFoundError:
            continue
        except (OSError, UnicodeError, RecordError):
            incomplete = True
    changes.sort(key=lambda item: (-item[0], item[1]))
    return [label for _, label in changes], incomplete


def last_transition(history: Path, task_id: str, status: str) -> Optional[float]:
    try:
        names = list_names(history)
    except FileNotFoundError:
        return None
    events = [(int(match[1]), name) for name in names if (match := HISTORY_EVENT.fullmatch(name))]
    if not events:
        return None
    _, latest = max(events)
    change, _ = read_json(history / latest)
    if change.get("task_id") == task_id and change.get("to") == status and change.get("from") != status:
        return store.epoch(change.get("at"))
    return None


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


def is_handback_message(prompt: str) -> bool:
    head = transcript.source_head(prompt)
    opening = transcript.XML_OPENING.match(head)
    return bool(opening and opening[1] == "agent-message"
                and head[opening.end():].lstrip().startswith(HANDBACK_MARKER))


def classify_handback(event: dict, path: str, prompt_id: Optional[str], state: dict) -> tuple[str, str]:
    entries = transcript.records(path)
    origin = event.get("origin")
    if "origin" not in event and prompt_id:
        # The hook input can omit origin; the transcript has the client's metadata under the same prompt id.
        for record in reversed(entries):
            if record.get("promptId") == prompt_id and (origin := transcript.handback_origin(record)) is not None:
                break
    launch = None
    if transcript.is_handback(origin):
        launch = transcript.handback_launch(origin, transcript.background_launches(entries))
    if launch is not None:
        source = launch_turn(launch, entries, state)
        label = label_of(launch["description"], launch["task_id"])
        if source in ("human", "result"):
            return "result", continuation_text(label)
        if source is not None:
            return "service", service_text(label)
    return "service", ("Не вдалося звірити запуск підагента для цього результату. "
                       "Знайди виклик у журналі поточної сесії або уточни в людини, яке прохання він продовжує.")


def classify_notification(prompt: str, transcript_path: str, state: dict, payload: Optional[dict] = None):
    """("result" or "service", label of the task) for a completion notification."""
    blocks = transcript.completion_notifications(prompt, payload or {})
    if not blocks:
        return "service", ""
    entries = transcript.records(transcript_path)
    classified = [_classify_fields(fields, entries, state) for fields in blocks]
    return next((item for item in classified if item[0] == "result"), classified[0])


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
    return ("result" if launch_turn(launch, entries, state) in ("human", "result") else "service"), label


def launch_turn(launch: dict, entries: list, state: dict) -> Optional[str]:
    prompt_id = launch.get("prompt_id") or ""
    launched_in = state["turns"].get(prompt_id, {}).get("kind")
    if launched_in is None:
        start = transcript.prompt_records(entries).get(prompt_id)
        if start is not None:
            record = entries[start["record_index"]]
            launched_in = prompt_source(transcript.prompt_text(record), record)
    return launched_in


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
