"""Shared test helpers: import path, isolated environment and fake handler modules."""
from __future__ import annotations

import os
import sys
import tempfile
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LIB = ROOT / "lib"
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))

AW_KEYS = ("AW_ROLE", "AW_TOPIC", "AW_TASK", "AW_WORKDIR", "AW_SESSION_ID", "AW_PARENT_SESSION",
           "AW_LAUNCH_ID", "AW_PROFILE", "AW_STATE_DIR")


def fake_handler(name, events, order=50, kind="advisory", answer=None, error=None):
    module = types.ModuleType(f"agent_workflow.hooks.handlers.{name}")
    module.EVENTS = tuple(events)
    module.ORDER = order
    module.KIND = kind

    def handle(event, ctx):
        if error is not None:
            raise error
        return answer(event, ctx) if callable(answer) else answer

    module.handle = handle
    return module


class IsolatedTestCase(unittest.TestCase):
    """Each test gets its own state directory and no role variables from the caller."""

    def setUp(self):
        self._saved = {key: os.environ.get(key) for key in AW_KEYS + ("TMPDIR",)}
        for key in AW_KEYS:
            os.environ.pop(key, None)
        for key in [key for key in os.environ if key.startswith("CLAUDE_PLUGIN_OPTION_")]:
            self._saved.setdefault(key, os.environ.pop(key))
        self.tmp = Path(tempfile.mkdtemp(prefix="aw test ")).resolve()
        os.environ["AW_STATE_DIR"] = str(self.tmp / "state")
        self._execvpe = os.execvpe

        def refuse_exec(*args):
            raise AssertionError(f"a test tried to replace the test process: {args[0]}")

        os.execvpe = refuse_exec

    def tearDown(self):
        os.execvpe = self._execvpe
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def make_topic(self, name="topic", task=None):
        topic = self.tmp / name
        topic.mkdir(parents=True, exist_ok=True)
        (topic / "topic.md").write_text("---\nkind: topic\nformat: 1\nid: t\nowner: me\nstatus: active\n---\n# T\n",
                                        encoding="utf-8")
        if task:
            records = topic / "records" / task
            records.mkdir(parents=True, exist_ok=True)
            (records / "brief.md").write_text("---\nkind: brief\nformat: 1\n---\n# Доручення\n", encoding="utf-8")
        return topic

    def set_role(self, role, topic=None, task=None, session="11111111-1111-4111-8111-111111111111"):
        os.environ["AW_ROLE"] = role
        os.environ["AW_SESSION_ID"] = session
        if topic is not None:
            os.environ["AW_TOPIC"] = str(topic)
        if task is not None:
            os.environ["AW_TASK"] = task
            os.environ["AW_WORKDIR"] = str(Path(topic) / "work" / task)
