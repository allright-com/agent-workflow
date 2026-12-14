"""What the registry says about sessions right now: the effective state, its words and the filters.

The stored state comes from hook events; the process check adds what hooks cannot report:
a process that vanished without SessionEnd is a crash, and a long silence with no live process
to vouch for the session is "unknown", never "finished".
"""
from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from agent_workflow import paths
from agent_workflow.registry import process, recorder, states, store

STALE_MIN = 30
LAUNCH_GRACE_SEC = 120.0
RECENT_SEC = 24 * 3600

ROLE_WORDS = {"manager": "менеджер", "executor": "виконавець", "researcher": "дослідник"}
NESTED_WORDS = {"manager": "вкладений менеджер", "executor": "вкладений виконавець", "researcher": "вкладений дослідник"}
STATE_WORDS = {
    states.STARTING: "працює",
    states.WORKING: "працює",
    states.BACKGROUND: "працює",
    states.TURN_ENDED: "хід завершено",
    states.INTERRUPTED: "хід перервано людиною",
    states.NEEDS_HUMAN: "чекає людину",
    states.ENDED: "сесію закрито",
    states.CRASHED: "аварія",
    states.UNKNOWN: "невідомо",
}
# The state itself says «сесію закрито»; a note is added only when the reason tells more.
END_WORDS = {
    "prompt_input_exit": "людина вийшла з сесії",
    "clear": "розмову очищено (/clear)",
    "resume": "людина перейшла до іншої розмови",
    "logout": "людина вийшла з облікового запису",
}
API_ERROR_WORDS = {
    "rate_limit": "ліміт запитів",
    "overloaded": "сервіс перевантажено",
    "server_error": "збій на сервері",
    "authentication_failed": "не вдалося увійти",
    "billing_error": "проблема з оплатою",
    "max_output_tokens": "відповідь задовга",
}
DIALOG_WORDS = {
    "permission_prompt": "запит дозволу",
    "elicitation_dialog": "запит MCP-сервера",
    "elicitation_url_dialog": "запит MCP-сервера відкрити адресу",
}
# Kept for the people reading the state; `wait` wakes on these.
WAKE_STATES = (states.TURN_ENDED, states.INTERRUPTED, states.NEEDS_HUMAN, states.ENDED, states.CRASHED)


class Session:
    """One row of the overview, built from a registry record and/or a launch record."""

    def __init__(self, record: Optional[dict], launch: Optional[dict]) -> None:
        self.record = record
        self.launch = launch
        source = record or {}
        launch = launch or {}
        self.session_id: str = source.get("session_id") or launch.get("session_id")
        self.role: Optional[str] = source.get("role") or launch.get("role")
        self.task: Optional[str] = source.get("task") or launch.get("task")
        self.topic: Optional[str] = source.get("topic") or launch.get("topic")
        self.workdir: Optional[str] = source.get("workdir") or launch.get("workdir")
        self.cwd: Optional[str] = source.get("cwd")
        self.parent_session: Optional[str] = source.get("parent_session") or launch.get("parent_session")
        self.launch_session: Optional[str] = source.get("launch_session")
        self.nested: bool = bool(source.get("nested"))
        self.mode: Optional[str] = ({True: "interactive", False: "headless"}.get(source.get("attended"))
                                    or launch.get("mode"))
        self.log: Optional[str] = launch.get("log")
        self.pid: Optional[int] = source.get("pid") or launch.get("pid")
        self.stored: Optional[str] = source.get("state")
        self.state: str = states.UNKNOWN
        self.detail: Optional[str] = source.get("detail")
        self.since: Optional[float] = source.get("state_since") or store.epoch(launch.get("started_at"))
        self.last_event_at: Optional[float] = source.get("last_event_at")
        self.created_at: float = source.get("created_at") or store.epoch(launch.get("started_at")) or 0.0
        self.updated_at: float = source.get("updated_at") or self.created_at
        self.episode: int = int(source.get("episode") or 0)
        self.wake: Optional[int] = None
        self.confirmed: bool = True
        self.note: str = ""
        self.quota_reset_at: Optional[float] = None
        self.background: List[dict] = list(source.get("background") or [])
        self.delivery: Optional[Path] = None
        self.delivery_mtime: Optional[float] = None

    @property
    def label(self) -> str:
        return STATE_WORDS.get(self.state, self.state)

    @property
    def role_word(self) -> str:
        if self.nested:
            return NESTED_WORDS.get(self.role or "", "вкладена, без ролі")
        return ROLE_WORDS.get(self.role or "", "без ролі")

    @property
    def short_id(self) -> str:
        return (self.session_id or "")[:8]

    @property
    def pending(self) -> bool:
        """May still produce an event the manager waits for."""
        if self.state in (states.STARTING, states.WORKING, states.BACKGROUND, states.UNKNOWN):
            return True
        if self.state == states.NEEDS_HUMAN and ((self.detail or "").startswith("dialog:") or self.detail == "quota"):
            return True
        return self.state == states.TURN_ENDED and not self.confirmed

    @property
    def working(self) -> bool:
        return self.state in (states.STARTING, states.WORKING, states.BACKGROUND, states.UNKNOWN)

    def to_json(self) -> dict:
        return {
            "session_id": self.session_id, "role": self.role, "task": self.task, "topic": self.topic,
            "workdir": self.workdir, "cwd": self.cwd, "parent_session": self.parent_session, "nested": self.nested,
            "mode": self.mode, "pid": self.pid, "state": self.state, "stored_state": self.stored,
            "detail": self.detail, "label": self.label, "note": self.note or None,
            "since": store.iso(self.since) if self.since else None,
            "last_event_at": store.iso(self.last_event_at) if self.last_event_at else None,
            "episode": self.episode, "wake": self.wake, "confirmed": self.confirmed,
            "quota_reset_at": store.iso(self.quota_reset_at) if self.quota_reset_at is not None else None,
            "background": self.background,
            "delivery": str(self.delivery) if self.delivery else None,
            "delivery_modified_at": store.iso(self.delivery_mtime) if self.delivery_mtime else None,
        }


def minutes(seconds: float) -> str:
    value = max(0, int(seconds // 60))
    if value < 60:
        return f"{value} хв"
    hours, rest = divmod(value, 60)
    return f"{hours} год {rest} хв" if rest else f"{hours} год"


def _evaluate(session: Session, status: str, now: float, stale_sec: float,
              continued: Callable[[dict], Optional[bool]]) -> None:
    record = session.record
    if record is None:
        _evaluate_launch(session, status, now)
        return
    stored = record.get("state")
    detail = record.get("detail") or ""
    silence = now - (record.get("last_event_at") or now)
    state = stored
    if stored != states.ENDED:
        if status == process.GONE:
            state = states.CRASHED
        elif status in (process.STOPPED, process.UNKNOWN) and silence > stale_sec:
            state = states.UNKNOWN
    if state == states.TURN_ENDED and not record.get("failure"):
        verdict = continued(record)
        if verdict is True:
            state = states.WORKING
            detail = "continued"
        session.confirmed = verdict is False
    if state == states.STARTING and record.get("attended"):
        # An interactive session that has not received its first prompt waits for a person.
        state, detail = states.NEEDS_HUMAN, "first_prompt"
    session.state = state
    session.detail = detail or None
    wake = record.get("wake")
    if state == stored and state in WAKE_STATES and wake is not None:
        session.wake = int(wake)
    elif state == states.CRASHED:
        settled = stored in (states.TURN_ENDED, states.INTERRUPTED, states.ENDED) or (
            stored == states.NEEDS_HUMAN and detail == "idle")
        session.wake = int(wake) if settled and wake is not None else session.episode + 1
    reset_at = record.get("quota_reset_at")
    if state == states.TURN_ENDED and reset_at is not None and reset_at > now:
        session.quota_reset_at = reset_at
    session.note = _note(session, record, status, silence, stale_sec, now)


def _evaluate_launch(session: Session, status: str, now: float) -> None:
    """A launch with no registry record yet: still starting, never started, or the plugin is off."""
    started = session.since or now
    if session.mode == "headless" and status == process.GONE:
        session.state = states.CRASHED
        session.wake = 1
        session.note = "процес завершився до першої події сесії"
    elif now - started < LAUNCH_GRACE_SEC:
        session.state = states.STARTING
        session.note = "запуск"
    else:
        session.state = states.UNKNOWN
        session.note = f"{minutes(now - started)} від запуску без жодної події: перевір, чи ввімкнено плагін у цій сесії"


def _note(session: Session, record: dict, status: str, silence: float, stale_sec: float, now: float) -> str:
    state = session.state
    detail = session.detail or ""
    parts: List[str] = []
    if state == states.STARTING:
        parts.append("запуск")
    elif state == states.WORKING and detail == "continued":
        parts.append("продовжує хід після хука Stop")
    elif state == states.BACKGROUND:
        tasks = session.background
        if any(task.get("waits_for_agents") for task in tasks):
            parts.append("фоном чекає агентів (agent-workflow wait)")
        described = [task.get("description") or task.get("type") or "задача" for task in tasks]
        parts.append(f"фонові задачі: {len(tasks)}" + (f" — {'; '.join(described[:3])}" if described else ""))
    elif state == states.INTERRUPTED and detail == "permission_denied":
        parts.append("запит дозволу перервано")
    elif state == states.NEEDS_HUMAN:
        if detail.startswith("dialog:"):
            parts.append(DIALOG_WORDS.get(detail.split(":", 1)[1], "діалог"))
        elif detail == "quota":
            parts.append("ліміт скинувся; сесія чекає, доки людина натисне Enter")
        elif detail == "quota_disabled":
            parts.append("автопродовження вимкнено; сесія чекає нового запиту")
        elif detail == "first_prompt":
            parts.append("ще без першого повідомлення")
        else:
            parts.append("простій після ходу")
    elif state == states.ENDED and detail.startswith("end:") and detail.split(":", 1)[1] in END_WORDS:
        parts.append(END_WORDS[detail.split(":", 1)[1]])
    elif state == states.CRASHED:
        busy = record.get("state") in states.BUSY or record.get("state") == states.NEEDS_HUMAN and detail.startswith("dialog")
        parts.append("процес зник посеред ходу" if busy else "процес зник без завершення сесії")
    elif state == states.UNKNOWN:
        why = "процес призупинено" if status == process.STOPPED else "процес не вдалося перевірити"
        parts.append(f"{minutes(silence)} без подій; {why}")
    failure = record.get("failure") or (detail if detail.startswith("api_error:") else "")
    if failure:
        code = failure.split(":", 1)[-1]
        parts.append("помилка API: " + API_ERROR_WORDS.get(code, code))
    if session.quota_reset_at is not None:
        parts.append(f"очікуваний час скидання ліміту {local_time(session.quota_reset_at, now)}")
    if state not in (states.UNKNOWN, states.CRASHED, states.ENDED):
        if status == process.STOPPED:
            parts.append("процес призупинено")
        elif silence > stale_sec and state == states.WORKING:
            parts.append(f"{minutes(silence)} без подій")
    return "; ".join(parts)


_VERDICTS: Dict[Tuple[str, float], Tuple[int, Optional[bool]]] = {}


def cached_continued(record: dict) -> Optional[bool]:
    """recorder.stop_continued, read again only when the transcript has grown."""
    path = record.get("transcript")
    if not path:
        return None
    try:
        size = os.stat(path).st_size
    except OSError:
        return None
    key = (path, float(record.get("stop_at") or 0.0))
    cached = _VERDICTS.get(key)
    if cached and cached[0] == size:
        return cached[1]
    verdict = recorder.stop_continued(record)
    _VERDICTS[key] = (size, verdict)
    return verdict


def _attach_delivery(session: Session) -> None:
    if not session.topic or not session.task or not paths.valid_task_id(session.task):
        return
    delivery = paths.TaskPaths(Path(session.topic), session.task).delivery
    try:
        session.delivery_mtime = delivery.stat().st_mtime
        session.delivery = delivery
    except OSError:
        pass


def collect(now: Optional[float] = None, stale_min: float = STALE_MIN,
            statuses: Optional[Callable[[Iterable], Dict]] = None,
            continued: Optional[Callable[[dict], Optional[bool]]] = None,
            topic: Optional[Path] = None, *, on_unreadable: Optional[Callable[[], None]] = None) -> List[Session]:
    """Registry records plus unreported launches, optionally for one topic."""
    now = time.time() if now is None else now
    statuses = statuses or process.statuses
    continued = continued or cached_continued
    launches = store.launches_by_session()
    known = set()

    def include(record: dict) -> bool:
        sid = record["session_id"]
        known.add(sid)
        recorded_topic = record.get("topic")
        if recorded_topic in (None, ""):
            recorded_topic = launches.get(sid, {}).get("topic")
        return topic is None or same_path(recorded_topic, topic)

    records = store.load_all(include=include, on_unreadable=on_unreadable)
    sessions = [Session(record, launches.get(record["session_id"])) for record in records]
    sessions += [Session(None, launch) for sid, launch in launches.items()
                 if sid not in known and (topic is None or same_path(launch.get("topic"), topic))]
    checks = []
    for session in sessions:
        record = session.record
        if record is not None and record.get("state") != states.ENDED:
            checks.append((record.get("pid"), record.get("pid_token")))
        elif record is None:
            checks.append((session.pid, None))
    found = statuses(checks)
    for session in sessions:
        record = session.record
        key = (record.get("pid"), record.get("pid_token")) if record is not None else (session.pid, None)
        _evaluate(session, found.get(key, process.UNKNOWN), now, stale_min * 60, continued)
        _attach_delivery(session)
    sessions.sort(key=lambda item: (item.created_at, item.session_id or ""))
    return sessions


def caller_sessions(sessions: Sequence[Session], environ=None) -> List[str]:
    """Ids of the session this command runs in.

    The live id and the launch id differ after /clear (same process) and in a nested `claude`,
    which inherits the launch id of the role session that started it; only the first counts.
    """
    environ = os.environ if environ is None else environ
    launch = environ.get("AW_SESSION_ID") or None
    live = environ.get("CLAUDE_CODE_SESSION_ID") or launch
    if not live:
        return []
    if not launch:
        return [live]
    mine = next((session for session in sessions if session.session_id == live), None)
    if mine is None or mine.nested or not mine.record or not mine.pid or not mine.record.get("pid_token"):
        return [live]
    related = {session.session_id: session for session in sessions
               if session.record and not session.nested and session.pid == mine.pid
               and session.record.get("pid_token") == mine.record.get("pid_token")
               and session.record.get("launch_id") == mine.record.get("launch_id")}
    links = {session_id: [] for session_id in related}
    for session_id, session in related.items():
        previous = session.record.get("previous_session")
        if previous in related:
            links[session_id].append(previous)
            links[previous].append(session_id)
    callers = [live]
    if launch in related and launch != live:
        callers.append(launch)
    for session_id in callers:
        for neighbor in links[session_id]:
            if neighbor not in callers:
                callers.append(neighbor)
    # The launch remains the notice owner even when the live conversation returns to it.
    return [session_id for session_id in callers if session_id != launch] + ([launch] if launch in callers else [])


def current_topic(explicit: Optional[str] = None, environ=None) -> Optional[Path]:
    environ = os.environ if environ is None else environ
    if explicit:
        return paths.find_topic(explicit=explicit)
    if environ.get("AW_TOPIC"):
        found = paths.find_topic(explicit=environ["AW_TOPIC"])
        if found:
            return found
    return paths.find_topic()


def same_path(left: Optional[str], right: Optional[Path]) -> bool:
    if not isinstance(left, str) or not left or right is None:
        return False
    try:
        return Path(left).resolve() == right.resolve()
    except (OSError, ValueError, RuntimeError):
        return False


def children(sessions: Sequence[Session], parents: Sequence[str]) -> List[Session]:
    wanted = set(parents)
    return [session for session in sessions if session.parent_session in wanted and session.session_id not in wanted]


def find(sessions: Sequence[Session], prefix: str) -> List[Session]:
    exact = [session for session in sessions if session.session_id == prefix]
    return exact or [session for session in sessions if (session.session_id or "").startswith(prefix)]


def recent(session: Session, now: float) -> bool:
    if session.state not in (states.ENDED, states.CRASHED):
        return True
    return now - (session.since or session.updated_at) < RECENT_SEC


def local_time(moment: Optional[float], now: Optional[float] = None) -> str:
    if not moment:
        return "—"
    now = time.time() if now is None else now
    stamp = time.localtime(moment)
    if time.strftime("%Y-%m-%d", stamp) == time.strftime("%Y-%m-%d", time.localtime(now)):
        return time.strftime("%H:%M", stamp)
    return time.strftime("%d.%m %H:%M", stamp)


def short_path(value: Optional[str], topic: Optional[str]) -> str:
    if not value:
        return "—"
    path = Path(value)
    if topic:
        try:
            relative = path.relative_to(topic)
            return str(relative) if str(relative) != "." else "."
        except ValueError:
            pass
    home = str(Path.home())
    return "~" + value[len(home):] if value == home or value.startswith(home + os.sep) else value
