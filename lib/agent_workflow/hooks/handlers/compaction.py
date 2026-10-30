"""Before compaction: summary instructions. After it: disk state and human words from the transcript.

PreCompact text becomes instructions for the summary. SessionStart with source=compact returns the
session state file from records/state/ when one names this session or this task.
"""
from __future__ import annotations

from pathlib import Path
from typing import List, Optional

from agent_workflow.compact_words import recovery_with_words, recent_words

EVENTS = ("PreCompact", "SessionStart")
ORDER = 80
KIND = "advisory"

STATE_LIMIT = 3000
SCAN_BYTES = 65536
SUMMARY = (
    "Підсумок пиши мовою, якою з тобою говорить людина; код, команди, шляхи, ідентифікатори й цитати лишай дослівно.\n"
    "Рішення й вказівки людини збережи дослівно, з часом повідомлення.\n"
    "Про кожен файл, який змінювала сесія, напиши, що він змінювався, і познач «перевірити на диску перед наступною "
    "зміною»: підсумок — памʼять, а не стан диска.\n"
    "Останні повідомлення можуть лишитися після підсумку дослівно, тож про поточний хід пиши «звірити з "
    "повідомленнями після підсумку», а не «не зроблено»."
)


def handle(event: dict, ctx) -> Optional[dict]:
    if ctx.role is None:
        return None
    if ctx.event_name == "PreCompact":
        return {"context": SUMMARY + "\n" + identity(ctx)}
    if event.get("source") != "compact":
        return None
    text = recovery_context(ctx)
    words = recent_words(event.get("transcript_path"), int(ctx.config["compact_human_messages"]))
    if words:
        text = recovery_with_words(text, words, ctx.context_remaining_chars)
    return {"context": text}


def recovery_context(ctx) -> str:
    found = state_file(ctx)
    text = ("Контекст стиснуто. Перш ніж змінювати файл, згаданий у підсумку, прочитай його з диска; "
            "рішення людини звір із записами теми.")
    if found is None:
        return text + " Файла стану цієї сесії в records/state/ не знайдено."
    try:
        body = found.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return text + f" Файл стану {found} не прочитано — відкрий його сам."
    if len(body) > STATE_LIMIT:
        body = body[:STATE_LIMIT].rstrip() + f"\n… далі у файлі {found}"
    return f"{text}\nФайл стану сесії {found}, як він є на диску зараз:\n{body}"


def identity(ctx) -> str:
    roles = {"manager": "менеджер", "executor": "виконавець", "researcher": "дослідник"}
    line = f"Роль сесії: {roles.get(ctx.role, ctx.role)}"
    if ctx.topic_root:
        line += f"; тема {ctx.topic_root}"
    if ctx.task:
        line += f"; робота {ctx.task}"
    return line + ". Збережи це в підсумку."


def state_file(ctx) -> Optional[Path]:
    """The newest state file that names this session, else the one named after the task."""
    if ctx.topic_root is None:
        return None
    directory = ctx.topic_root / "records" / "state"
    candidates: List[Path] = []
    try:
        files = sorted(directory.glob("*.md"))
    except OSError:
        return None
    for path in files:
        if ctx.task and path.stem == ctx.task:
            candidates.append(path)
            continue
        if ctx.session_id and mentions(path, ctx.session_id):
            candidates.append(path)
    if not candidates:
        return None
    return max(candidates, key=lambda path: path.stat().st_mtime)


def mentions(path: Path, session_id: str) -> bool:
    try:
        with open(path, "rb") as stream:
            head = stream.read(SCAN_BYTES).decode("utf-8", "replace")
    except OSError:
        return False
    return session_id in head or (len(session_id) >= 8 and session_id[:8] in head)
