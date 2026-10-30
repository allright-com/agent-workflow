"""Where the plugin, its state and the current topic live on disk."""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Dict, Optional

ROLES = ("manager", "executor", "researcher")
TASK_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*-[0-9]+$")


def plugin_root() -> Path:
    return Path(__file__).resolve().parents[2]


def state_dir() -> Path:
    """Shared by hooks and the terminal, so not CLAUDE_PLUGIN_DATA: work must outlive the plugin."""
    explicit = os.environ.get("AW_STATE_DIR")
    if explicit:
        return Path(explicit).expanduser()
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "agent-workflow"
    base = os.environ.get("XDG_STATE_HOME") or ""
    if not os.path.isabs(base):
        base = str(Path.home() / ".local" / "state")
    return Path(base) / "agent-workflow"


def launches_dir() -> Path:
    return state_dir() / "launches"


def logs_dir() -> Path:
    return state_dir() / "logs"


def read_front_matter(path: Path, limit: int = 8192) -> Dict[str, str]:
    """Flat `key: value` pairs between the leading `---` lines; nested YAML is out of scope."""
    try:
        with open(path, encoding="utf-8") as stream:
            text = stream.read(limit)
    except (OSError, UnicodeDecodeError):
        return {}
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    fields: Dict[str, str] = {}
    for line in lines[1:]:
        if line.strip() == "---":
            return fields
        match = re.match(r"^([A-Za-z_][A-Za-z0-9_-]*):\s*(.*?)\s*$", line)
        if match:
            fields[match.group(1)] = match.group(2).strip("'\"")
    return {}


def is_topic(directory: Path) -> bool:
    return read_front_matter(directory / "topic.md").get("kind") == "topic"


def find_topic(start: Optional[Path] = None, explicit: Optional[str] = None) -> Optional[Path]:
    if explicit:
        candidate = Path(explicit).expanduser().resolve()
        return candidate if is_topic(candidate) else None
    current = (start or Path.cwd()).resolve()
    for directory in (current, *current.parents):
        if is_topic(directory):
            return directory
    return None


def valid_task_id(task: str) -> bool:
    return bool(TASK_ID.match(task or ""))


class TaskPaths:
    """Locations of one task inside a topic, as the method lays them out."""

    def __init__(self, topic: Path, task: str) -> None:
        if not valid_task_id(task):
            raise ValueError(f"task id {task!r} is not <prefix>-<number>")
        self.topic = topic
        self.task = task
        self.records = topic / "records" / task
        self.brief = self.records / "brief.md"
        self.delivery = self.records / "delivery.md"
        self.acceptance = self.records / "acceptance.md"
        self.workdir = topic / "work" / task


def atomic_write_text(path: Path, text: str, mode: Optional[int] = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(text)
        if mode is not None:
            os.chmod(temporary, mode)
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def atomic_write_json(path: Path, data: object) -> None:
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True) + "\n")


def temp_roots() -> list:
    """Directories any role may write to: the system temp locations of Linux and macOS."""
    roots = {tempfile.gettempdir(), "/tmp", "/var/tmp"}
    if os.environ.get("TMPDIR"):
        roots.add(os.environ["TMPDIR"])
    if sys.platform == "darwin":
        roots.update({"/private/tmp", "/private/var/folders"})
    roots.update(os.path.realpath(root) for root in tuple(roots))
    return sorted(roots)
