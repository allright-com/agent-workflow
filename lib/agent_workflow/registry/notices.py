"""What `wait` has already reported to each waiter, so one episode never wakes the same waiter twice."""
from __future__ import annotations

import fcntl
import json
import time
from pathlib import Path
from typing import Dict, List, Sequence, Tuple

from agent_workflow import paths
from agent_workflow.registry import store

KEEP_DAYS = 14


def waits_dir() -> Path:
    return paths.state_dir() / "wait"


class Ledger:
    """Highest episode reported per session, for one waiter (a session id, or `terminal`)."""

    def __init__(self, waiter: str) -> None:
        self.waiter = waiter
        self.path = waits_dir() / f"{store.file_stem(waiter)}.json"

    def _load(self) -> Dict[str, dict]:
        try:
            with open(self.path, encoding="utf-8") as stream:
                data = json.load(stream)
        except (OSError, ValueError, UnicodeDecodeError):
            return {}
        announced = data.get("announced") if isinstance(data, dict) and data.get("format") == 1 else None
        if not isinstance(announced, dict):
            return {}
        return {sid: entry for sid, entry in announced.items()
                if isinstance(entry, dict) and isinstance(entry.get("episode"), int)}

    def announced(self) -> Dict[str, int]:
        return {sid: entry["episode"] for sid, entry in self._load().items()}

    def claim(self, items: Sequence[Tuple[str, int]], now: float = None,
              deadline: float = None) -> List[Tuple[str, int]]:
        """Record and return the (session, episode) pairs not reported to this waiter yet.

        Done under a lock and before printing, so two waits of one waiter never report the same episode.
        """
        now = time.time() if now is None else now
        deadline = time.monotonic() + store.LOCK_WAIT_SEC if deadline is None else deadline
        store.private_directory(self.path.parent)
        with store.private_append(self.path.with_suffix(".lock")) as lock:
            while True:
                if time.monotonic() >= deadline:
                    raise TimeoutError("notice lock deadline reached")
                try:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("notice lock busy")
                    time.sleep(min(0.01, remaining))
            announced = self._load()
            horizon = now - KEEP_DAYS * 86400
            announced = {sid: entry for sid, entry in announced.items() if (store.epoch(entry.get("at")) or 0) >= horizon}
            fresh = []
            for sid, episode in items:
                if episode > announced.get(sid, {}).get("episode", 0):
                    announced[sid] = {"episode": episode, "at": store.iso(now)}
                    fresh.append((sid, episode))
            paths.atomic_write_json(self.path, {"format": 1, "waiter": self.waiter, "announced": announced})
            return fresh
