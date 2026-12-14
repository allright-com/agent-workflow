"""What `start` and `spawn` share: role files, profile fingerprint, session environment, launch records."""
from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
import shutil
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Tuple

from agent_workflow import config, paths

ROLE_NAMES = {"manager": "менеджер", "executor": "виконавець", "researcher": "дослідник"}
TASK_ROLES = ("executor", "researcher")
PLUGIN_READ_DIRS = ("docs", "templates", "examples")
AUTOCOMPACT_ENV = "CLAUDE_CODE_AUTO_COMPACT_WINDOW"
ENV_KEYS = ("AW_ROLE", "AW_TOPIC", "AW_TASK", "AW_WORKDIR", "AW_SESSION_ID", "AW_PARENT_SESSION", "AW_LAUNCH_ID",
            "AW_PROFILE", AUTOCOMPACT_ENV)
PARENT_ENV_KEYS = frozenset(ENV_KEYS + (
    "CLAUDECODE",
    "CLAUDE_CODE_CHILD_SESSION",
    "CLAUDE_CODE_ENTRYPOINT",
    "CLAUDE_CODE_SESSION_ID",
    "CLAUDE_CODE_SESSION_KIND",
    "CLAUDE_CODE_SESSION_ATTENDED",
    "CLAUDE_CODE_SESSION_BEGAN_AS_COPY",
    "CLAUDE_CODE_SESSION_CREATED_AT_MS",
    "CLAUDE_CODE_SESSION_NAME",
    "CLAUDE_CODE_SESSION_ORIGIN",
    "CLAUDE_CODE_SESSION_OWNER",
    "CLAUDE_CODE_SESSION_ACCESS_TOKEN",
    "CLAUDE_CODE_SESSION_IDENTITY_TOKEN",
    "CLAUDE_CODE_MESSAGING_SOCKET",
    "CLAUDE_CODE_MESSAGING_TOKEN",
    "CLAUDE_CODE_REMOTE_SESSION_ID",
    "CLAUDE_CODE_REMOTE_SESSION_ORIGIN",
    "CLAUDE_CODE_REMOTE_SESSION_UUID",
    "CLAUDE_CODE_WORKER_EPOCH",
    "CLAUDE_CODE_RESUME_INTERRUPTED_TURN",
    "CLAUDE_CODE_USER_DELEGATED_SESSION",
    "CLAUDE_SESSION_ID",
    "CLAUDE_SESSION_SURFACE",
    "CLAUDE_SESSION_IDENTITY_TOKEN_FILE",
    "CLAUDE_SESSION_INGRESS_TOKEN_FILE",
    "CLAUDE_RUNNER_SESSION_ID",
    "CLAUDE_RUNNER_SESSION_UUID",
    "CLAUDE_CODE_EVEN_MORE_DANGEROUSLY_SKIP_PERMISSIONS",
    "CLAUDE_CHROME_PERMISSION_MODE",
))
FIRST_MESSAGE = "Прочитай доручення {brief} цілком і виконай його. Здачу запиши в {delivery}."


def role_text(role: str, root: Optional[Path] = None) -> Path:
    return (root or paths.plugin_root()) / "roles" / f"{role}.md"


def role_settings(role: str, root: Optional[Path] = None) -> Path:
    return (root or paths.plugin_root()) / "roles" / f"{role}.settings.json"


def profile(role: str, root: Optional[Path] = None) -> str:
    """`<role>@<12 hex>` over the role text and its settings: any change makes a new profile."""
    digest = hashlib.sha256()
    digest.update(role_text(role, root).read_bytes())
    digest.update(b"\0")
    digest.update(role_settings(role, root).read_bytes())
    return f"{role}@{digest.hexdigest()[:12]}"


def new_launch_id() -> str:
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-" + uuid.uuid4().hex[:8]


def utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def find_claude() -> Optional[str]:
    return shutil.which("claude")


def parent_session(environ: Optional[Dict[str, str]] = None) -> Optional[str]:
    """The session that runs this command, if any: Claude Code names it, AW_SESSION_ID is the fallback."""
    env = os.environ if environ is None else environ
    return env.get("CLAUDE_CODE_SESSION_ID") or env.get("AW_SESSION_ID") or None


def session_env(base: Dict[str, str], role: str, topic: Path, task: Optional[str], workdir: Optional[Path],
                session_id: str, launch_id: str, role_profile: str, parent: Optional[str],
                autocompact_window: int = 0) -> Dict[str, str]:
    env = {key: value for key, value in base.items() if key not in PARENT_ENV_KEYS and not key.startswith("AW_ALLOW_")}
    env.update(AW_ROLE=role, AW_TOPIC=str(topic), AW_SESSION_ID=session_id, AW_LAUNCH_ID=launch_id,
               AW_PROFILE=role_profile)
    if task:
        env["AW_TASK"] = task
    if workdir is not None:
        env["AW_WORKDIR"] = str(workdir)
    if parent:
        env["AW_PARENT_SESSION"] = parent
    if autocompact_window:
        env[AUTOCOMPACT_ENV] = str(autocompact_window)
    return env


def record(launch_id: str, session_id: str, role: str, task: Optional[str], topic: Path, workdir: Optional[Path],
           parent: Optional[str], mode: str, role_profile: str, cwd: Path, pid: Optional[int] = None,
           log: Optional[Path] = None) -> Dict[str, object]:
    return {"format": 1, "launch_id": launch_id, "session_id": session_id, "role": role, "task": task,
            "topic": str(topic), "workdir": str(workdir) if workdir is not None else None, "parent_session": parent,
            "mode": mode, "pid": pid, "log": str(log) if log is not None else None, "profile": role_profile,
            "started_at": utc_now(), "cwd": str(cwd)}


def write_record(data: Dict[str, object]) -> Path:
    path = paths.launches_dir() / f"{data['launch_id']}.json"
    paths.atomic_write_json(path, data)
    return path


def records_for_session(session_id: str) -> List[Dict[str, object]]:
    """Launch records of one session, newest first."""
    found = []
    directory = paths.launches_dir()
    for path in sorted(directory.glob("*.json")) if directory.is_dir() else []:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get("session_id") == session_id:
            found.append(data)
    found.sort(key=lambda item: str(item.get("started_at") or ""), reverse=True)
    return found


def records_for_task(topic: Path, task: str) -> List[Dict[str, object]]:
    found = []
    directory = paths.launches_dir()
    for path in sorted(directory.glob("*.json")) if directory.is_dir() else []:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get("task") == task and data.get("topic") == str(topic):
            found.append(data)
    return found


@contextmanager
def task_lock(topic: Path, task: str, inherit: bool = False):
    key = hashlib.sha256((str(topic.resolve()) + "\0" + task).encode("utf-8")).hexdigest()
    directory = paths.state_dir() / "launch-locks"
    directory.mkdir(parents=True, exist_ok=True)
    with open(directory / (key + ".lock"), "a") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            if error.errno not in (errno.EAGAIN, errno.EACCES):
                raise
            yield False
            return
        try:
            # An interactive session keeps the task reserved until the exec'd process exits.
            os.set_inheritable(stream.fileno(), inherit)
            yield True
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


def busy_task(topic: Path, task: str) -> List[Dict[str, object]]:
    return [item for item in records_for_task(topic, task)
            if item.get("mode") == "headless" and alive(item.get("pid"))]


def alive(pid: object) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def role_model(role: str, options: Mapping[str, object], *, headless: bool) -> Tuple[Optional[str], str]:
    key = f"{role}_model"
    model = options.get(key)
    if model:
        return str(model), "configured"
    if headless and config.DEFAULTS[key]:
        return str(config.DEFAULTS[key]), "default"
    return None, "unset"


def claude_args(claude: str, role: str, session_id: str, resume: bool, topic: Path, model: Optional[str],
                extra: List[str], root: Optional[Path] = None) -> List[str]:
    command = [claude, "--resume" if resume else "--session-id", session_id,
               "--append-system-prompt-file", str(role_text(role, root)),
               "--settings", str(role_settings(role, root))]
    # Reads outside the working directories ask for approval, which a background session cannot get.
    # The method links its templates and example, so they are readable too; writes there stay refused by the hooks.
    plugin = root or paths.plugin_root()
    for name in PLUGIN_READ_DIRS:
        if (plugin / name).is_dir():
            command += ["--add-dir", str(plugin / name)]
    if role in TASK_ROLES:
        command += ["--add-dir", str(topic)]
    if model:
        command += ["--model", model]
    return command + list(extra)
