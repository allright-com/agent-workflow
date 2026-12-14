"""Ask a manager to state the limit of an unsupported readiness claim once."""
from __future__ import annotations

from typing import Optional

from agent_workflow import live_check, transcript

EVENTS = ("Stop",)
ORDER = 70
KIND = "advisory"


def handle(event: dict, ctx) -> Optional[dict]:
    if ctx.role != "manager" or event.get("stop_hook_active"):
        return None
    reply = event.get("last_assistant_message")
    if not isinstance(reply, str):
        reply = transcript.last_assistant_text(transcript.records(event.get("transcript_path") or ""))
    results, _ = live_check.assess_claims(reply, event.get("cwd") or ".")
    unsupported = [claim for claim, status in results if status == "unsupported"]
    if not unsupported:
        return None
    return {"decision": "block", "reason": (
        f'Ти називаєш готовим для людей "{unsupported[0].text[:140]}", але немає файла звірки з живим '
        "для того самого предмета, середовища й названої версії чи зрізу. У цьому фіналі назви межу перевірки: "
        'для цього предмета прямо напиши "на живому не звірено" або вкажи вже наявний відповідний файл '
        "`LIVE_CHECK_….md`, що проходить `agent-workflow doc live-check <файл>` із рішенням на кожне «ні». "
        "Саму звірку дороби окремо, "
        "якщо вона входить у прохання.")}
