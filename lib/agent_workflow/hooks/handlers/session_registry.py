"""Session registry: every session with the plugin keeps a record of its state under its session id.

Read by `agent-workflow agents` and `agent-workflow wait`. It never answers Claude Code: a failure
here is logged by the coordinator and the session goes on.
"""
from __future__ import annotations

from agent_workflow.registry import recorder, states

EVENTS = states.EVENTS
ORDER = 50
KIND = "advisory"


def handle(event: dict, ctx) -> None:
    recorder.record_event(event, ctx)
    return None
