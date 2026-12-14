"""The session registry on disk: one JSON record per session id and an append-only journal beside it.

Records are replaced atomically under a per-session lock, so parallel hook processes of one session
never lose each other's update. Times in files are UTC ISO 8601.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, Iterator, List, Optional, Tuple

from agent_workflow import paths
from agent_workflow.registry import process, states

TIME_KEYS = ("state_since", "stop_at", "last_event_at", "activity_at", "created_at", "updated_at", "quota_reset_at")
SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
KEEP_DAYS = 14
PRUNE_EVERY_SEC = 6 * 3600
LOCK_WAIT_SEC = 2.0

Update = Callable[[Optional[dict]], Tuple[Optional[dict], Optional[dict]]]


def sessions_dir() -> Path:
    return paths.state_dir() / "sessions"


def private_directory(directory: Path) -> None:
    root = paths.state_dir()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    root.chmod(0o700)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory.chmod(0o700)


def private_append(path: Path):
    handle = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.fchmod(handle, 0o600)
        return os.fdopen(handle, "a", encoding="utf-8")
    except BaseException:
        os.close(handle)
        raise


def iso(moment: float) -> str:
    return datetime.fromtimestamp(moment, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def epoch(value: object) -> Optional[float]:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def file_stem(session_id: str) -> str:
    """Session ids are uuids; anything else is hashed so it can never name a path outside the registry."""
    if SAFE_ID.match(session_id or ""):
        return session_id
    return "x" + hashlib.sha256((session_id or "").encode("utf-8", "replace")).hexdigest()[:32]


def record_path(session_id: str) -> Path:
    return sessions_dir() / f"{file_stem(session_id)}.json"


def journal_path(session_id: str) -> Path:
    return sessions_dir() / f"{file_stem(session_id)}.events.jsonl"


def lock_path(session_id: str) -> Path:
    return sessions_dir() / f"{file_stem(session_id)}.lock"


def to_disk(record: dict) -> dict:
    data = dict(record)
    for key in TIME_KEYS:
        if isinstance(data.get(key), (int, float)):
            data[key] = iso(float(data[key]))
    data["seen"] = [[mark, iso(float(at))] for mark, at in record.get("seen") or []]
    return data


def valid_record(data: object) -> bool:
    return (isinstance(data, dict) and data.get("format") == states.FORMAT
            and isinstance(data.get("session_id"), str))


def from_disk(data: object) -> Optional[dict]:
    if not valid_record(data):
        return None
    record = dict(data)
    for key in TIME_KEYS:
        record[key] = epoch(data.get(key))
    seen = []
    for entry in data.get("seen") or []:
        if isinstance(entry, list) and len(entry) == 2 and epoch(entry[1]) is not None:
            seen.append([entry[0], epoch(entry[1])])
    record["seen"] = seen
    for key in ("recent_turns", "background"):
        if not isinstance(record.get(key), list):
            record[key] = []
    return record


def _read(path: Path) -> Optional[dict]:
    try:
        with open(path, encoding="utf-8") as stream:
            data = json.load(stream)
    except (OSError, ValueError, RecursionError):
        return None
    return data if valid_record(data) else None


def load(session_id: str) -> Optional[dict]:
    return from_disk(_read(record_path(session_id)))


def stopped_subagents(session_id: str) -> List[str]:
    record = _read(record_path(session_id))
    return states.stopped_subagent_ids(record or {})


_CACHE: Dict[str, Tuple[Tuple[int, ...], dict, Optional[dict]]] = {}


def load_all(directory: Optional[Path] = None, *, include: Optional[Callable[[dict], bool]] = None,
             on_unreadable: Optional[Callable[[], None]] = None) -> List[dict]:
    """Read records selected by their raw fields, caching unchanged files for `wait`."""
    directory = directory or sessions_dir()
    try:
        names = sorted(name for name in os.listdir(directory) if name.endswith(".json"))
    except FileNotFoundError:
        return []
    except OSError:
        if on_unreadable is not None:
            on_unreadable()
        return []
    found = []
    for name in names:
        path = directory / name
        try:
            info = path.stat()
        except OSError:
            if on_unreadable is not None:
                on_unreadable()
            continue
        key = str(path)
        stamp = (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size)
        cached = _CACHE.get(key)
        if cached and cached[0] == stamp:
            raw, record = cached[1:]
        else:
            raw = _read(path)
            if raw is None:
                if on_unreadable is not None:
                    on_unreadable()
                continue
            record = None
            _CACHE[key] = (stamp, raw, record)
        if include is not None and not include(raw):
            continue
        if record is None:
            try:
                record = from_disk(raw)
            except (ValueError, TypeError, OverflowError, OSError):
                if on_unreadable is None:
                    raise
                on_unreadable()
                continue
            _CACHE[key] = (stamp, raw, record)
        found.append(dict(record))
    return found


class Locked:
    """Exclusive lock on one session; gives up after LOCK_WAIT_SEC rather than hang a hook."""

    def __init__(self, session_id: str, timeout: float = LOCK_WAIT_SEC) -> None:
        self.path = lock_path(session_id)
        self.stream = None
        self.timeout = timeout

    def __enter__(self) -> "Locked":
        private_directory(self.path.parent)
        self.stream = private_append(self.path)
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                fcntl.flock(self.stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    self.stream.close()
                    raise TimeoutError(f"registry lock busy: {self.path.name}")
                time.sleep(0.01)

    def __exit__(self, *exc: object) -> None:
        if self.stream is not None:
            self.stream.close()


def write(record: dict) -> None:
    private_directory(sessions_dir())
    paths.atomic_write_json(record_path(record["session_id"]), to_disk(record))


def append_journal(session_id: str, note: dict) -> None:
    entry = dict(note)
    if isinstance(entry.get("at"), (int, float)):
        entry["at"] = iso(float(entry["at"]))
    line = json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n"
    with private_append(journal_path(session_id)) as stream:
        stream.write(line)


def update(session_id: str, change: Update) -> Tuple[Optional[dict], Optional[dict]]:
    """Apply `change` to the stored record under the session lock; writes only what it returns."""
    with Locked(session_id):
        current = load(session_id)
        new, note = change(current)
        if new is not None:
            write(new)
        if note is not None:
            append_journal(session_id, note)
        return new if new is not None else current, note


def journal(session_id: str, limit: int = 200) -> List[dict]:
    try:
        with open(journal_path(session_id), encoding="utf-8") as stream:
            lines = stream.readlines()[-limit:]
    except OSError:
        return []
    found = []
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            found.append(entry)
    return found


def prune(now: Optional[float] = None, keep_days: int = KEEP_DAYS) -> int:
    """Remove sessions untouched for `keep_days`; runs at most once per PRUNE_EVERY_SEC. Returns how many."""
    now = time.time() if now is None else now
    directory = sessions_dir()
    marker = directory / ".pruned"
    try:
        if marker.exists() and now - marker.stat().st_mtime < PRUNE_EVERY_SEC:
            return 0
        private_directory(directory)
        with private_append(marker):
            pass
        os.utime(marker, (now, now))
    except OSError:
        return 0
    horizon = now - keep_days * 86400
    removed = 0
    for record in load_all(directory):
        updated = record.get("updated_at") or 0
        if updated >= horizon:
            continue
        sid = record["session_id"]
        try:
            with Locked(sid, timeout=0):
                current = load(sid)
                if current is None or (current.get("updated_at") or 0) >= horizon:
                    continue
                if process.status(current.get("pid"), current.get("pid_token")) != process.GONE:
                    continue
                # Keep the inode: another writer may already have opened this lock before pruning.
                record_path(sid).unlink()
                try:
                    journal_path(sid).unlink()
                except FileNotFoundError:
                    pass
                _CACHE.pop(str(record_path(sid)), None)
                removed += 1
        except (OSError, TimeoutError):
            continue
    return removed


def iter_launches() -> Iterator[dict]:
    """Launch records the start commands write (contract §6); unreadable ones are skipped."""
    directory = paths.launches_dir()
    try:
        names = sorted(name for name in os.listdir(directory) if name.endswith(".json"))
    except OSError:
        return
    for name in names:
        try:
            with open(directory / name, encoding="utf-8") as stream:
                data = json.load(stream)
        except (OSError, ValueError, UnicodeDecodeError):
            continue
        if isinstance(data, dict) and isinstance(data.get("session_id"), str):
            yield data


def launches_by_session() -> Dict[str, dict]:
    found: Dict[str, dict] = {}
    for launch in iter_launches():
        found[launch["session_id"]] = launch
    return found
