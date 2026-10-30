"""Registry test helpers: an isolated state directory and hook events built like Claude Code's."""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LIB = ROOT / "lib"
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))

ISOLATED = ("AW_ROLE", "AW_TOPIC", "AW_TASK", "AW_WORKDIR", "AW_SESSION_ID", "AW_PARENT_SESSION", "AW_LAUNCH_ID",
            "AW_PROFILE", "AW_STATE_DIR", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_SESSION_ATTENDED")

MANAGER = "aaaaaaaa-0000-4000-8000-000000000001"
EXEC_A = "bbbbbbbb-0000-4000-8000-000000000002"
EXEC_B = "cccccccc-0000-4000-8000-000000000003"


class RegistryTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._saved = {key: os.environ.get(key) for key in ISOLATED}
        for key in ISOLATED:
            os.environ.pop(key, None)
        self.tmp = Path(tempfile.mkdtemp(prefix="aw registry ")).resolve()
        os.environ["AW_STATE_DIR"] = str(self.tmp / "state")
        from agent_workflow.registry import store, view
        store._CACHE.clear()
        view._VERDICTS.clear()

    def tearDown(self) -> None:
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        shutil.rmtree(self.tmp, ignore_errors=True)

    def make_topic(self, name: str = "topic") -> Path:
        topic = self.tmp / name
        topic.mkdir(parents=True, exist_ok=True)
        (topic / "topic.md").write_text("---\nkind: topic\nformat: 1\nid: t\nowner: me\nstatus: active\n---\n# T\n",
                                        encoding="utf-8")
        return topic


def ev(name: str, turn: str = None, **fields) -> dict:
    event = {"hook_event_name": name, "session_id": fields.pop("session_id", EXEC_A), "cwd": "/w"}
    if turn:
        event["prompt_id"] = turn
    event.update(fields)
    return event


def stop(prompt: str, message: str = "done", active: bool = False, tasks=None, **fields) -> dict:
    return ev("Stop", prompt, stop_hook_active=active, last_assistant_message=message,
              background_tasks=list(tasks or []), session_crons=[], **fields)


def tool(name: str, prompt: str, tool_id: str) -> dict:
    return ev(name, prompt, tool_name="Bash", tool_use_id=tool_id, tool_input={"command": "x"})
