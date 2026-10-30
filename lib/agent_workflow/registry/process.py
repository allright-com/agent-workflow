"""Whether the Claude Code process of a session still runs, and whether it is still the same process."""
from __future__ import annotations

import os
import sys
from typing import Dict, Iterable, List, Optional, Tuple

ALIVE = "alive"
STOPPED = "stopped"
GONE = "gone"
UNKNOWN = "unknown"

_PROC = "/proc"
_BOOT: List[str] = []


def _boot_id() -> str:
    """Part of the token on Linux, so a pid and start tick reused after a reboot do not match."""
    if not _BOOT:
        try:
            with open("/proc/sys/kernel/random/boot_id", encoding="ascii") as stream:
                _BOOT.append(stream.read().strip()[:8])
        except OSError:
            _BOOT.append("")
    return _BOOT[0]


def _proc_stat(pid: int) -> Optional[Tuple[str, str]]:
    """(state letter, start time in clock ticks) from /proc/<pid>/stat, or None if the process is gone."""
    try:
        with open(f"{_PROC}/{pid}/stat", encoding="utf-8", errors="replace") as stream:
            text = stream.read()
    except FileNotFoundError:
        return None
    # The command name sits in parentheses and may itself contain spaces or parentheses.
    fields = text.rsplit(")", 1)[-1].split()
    return fields[0], fields[19]


def _ps(pids: Iterable[int]) -> Optional[Dict[int, Tuple[str, str]]]:
    """pid -> (state, start time) via `ps`; None when ps itself cannot run."""
    wanted = sorted({int(pid) for pid in pids})
    if not wanted:
        return {}
    import subprocess  # only where /proc is absent; hooks on Linux never pay for it
    try:
        result = subprocess.run(["ps", "-o", "pid=,stat=,lstart=", "-p", ",".join(map(str, wanted))],
                                capture_output=True, text=True, timeout=5,
                                env=dict(os.environ, LC_ALL="C", LANG="C"))
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    found = {}
    for line in result.stdout.splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3 and parts[0].isdigit():
            found[int(parts[0])] = (parts[1], " ".join(parts[2].split()))
        elif line.strip():
            return None
    return found


def use_proc() -> bool:
    return sys.platform.startswith("linux") and os.path.isdir(_PROC)


def identity(pid: Optional[int]) -> Optional[str]:
    """Linux start ticks or a second-precision ps hint; None when identity cannot be read."""
    if not isinstance(pid, int) or pid <= 1:
        return None
    if use_proc():
        try:
            stat = _proc_stat(pid)
        except (OSError, IndexError, ValueError):
            return None
        return f"{_boot_id()}:{stat[1]}" if stat else None
    rows = _ps([pid])
    row = rows.get(pid) if rows else None
    return row[1] if row else None


def _classify(state: str) -> str:
    letter = state[:1]
    if letter in ("Z", "X", "x"):
        return GONE
    if letter in ("T", "t"):
        return STOPPED
    return ALIVE


def _missing(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        pass
    return False


def statuses(processes: Iterable[Tuple[Optional[int], Optional[str]]]) -> Dict[Tuple[Optional[int], Optional[str]], str]:
    """(pid, token) -> alive | stopped | gone | unknown, with one `ps` call for all pids where /proc is absent.

    A pid that runs under a different token belongs to another process now, so the recorded one is gone.
    """
    pairs = list(dict.fromkeys(processes))
    answer: Dict[Tuple[Optional[int], Optional[str]], str] = {}
    pending = []
    for pid, token in pairs:
        if not isinstance(pid, int) or pid <= 1:
            answer[(pid, token)] = UNKNOWN
        elif use_proc():
            try:
                stat = _proc_stat(pid)
            except (OSError, IndexError, ValueError):
                answer[(pid, token)] = UNKNOWN
                continue
            if stat is None:
                answer[(pid, token)] = GONE
            elif token and token != f"{_boot_id()}:{stat[1]}":
                answer[(pid, token)] = GONE
            else:
                answer[(pid, token)] = _classify(stat[0])
        else:
            pending.append((pid, token))
    if pending:
        rows = _ps(pid for pid, _ in pending)
        for pid, token in pending:
            if rows is None or pid not in rows:
                answer[(pid, token)] = GONE if _missing(pid) else UNKNOWN
            elif token and token != rows[pid][1]:
                answer[(pid, token)] = GONE
            else:
                # lstart cannot distinguish reuse within one second, even if both strings match.
                answer[(pid, token)] = GONE if _classify(rows[pid][0]) == GONE else UNKNOWN
    return answer


def status(pid: Optional[int], token: Optional[str]) -> str:
    return statuses([(pid, token)])[(pid, token)]
