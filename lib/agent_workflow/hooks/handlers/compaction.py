"""Before compaction: summary instructions. After it: disk state, reviews and human words.

PreCompact text becomes instructions for the summary. SessionStart with source=compact returns the
session state file from records/state/ when one names this session or this task.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import List, Optional

from agent_workflow import paths, transcript
from agent_workflow.compact_words import Word, clip_recovery, human_word, recovery_with_words, redact_secrets
from agent_workflow.hooks.handlers import pastes
from agent_workflow.hooks.handlers.answer_first import prompt_source
from agent_workflow.records.criteria import prose_lines
from agent_workflow.records.documents import RecordError, normalize_record_name, without_unicode_formatting
from agent_workflow.records.storage import read_bytes

EVENTS = ("PreCompact", "SessionStart")
ORDER = 80
KIND = "advisory"

STATE_LIMIT = 3000
SCAN_BYTES = 65536
REVIEW_HEADING = "### Зауваження ревʼю"
REVIEW_FIELDS = ("Джерело", "Загроза", "Межа обіцянки")
CLOSURE_TOKEN = re.compile(r"\[[^\]]+\]\(([^)]*)\)|`([^`]*)`|([^\s`]+)")
LINK_TARGET = re.compile(r"(?!todo$)(?=[^\s<>]*\w)[^\s<>]+", re.I)
OPEN_CLOSURE = re.compile(
    r"(?<![\w./#-])(?:ще\s+ні|ні|н\s*/\s*д|немає|не\s+перевірено|так\s*/\s*ні)(?![\w/#-]|\.\w)"
    r"|^[`\"«*_]*(?:[—–]|-(?=$|[\s.,;:!?`\"»*_(\[]))",
    re.I,
)
CLOSURE_POINTER = re.compile(
    r"[0-9a-f]{7,64}|https?://[^\s<>]+|#[\w.-]+|"
    r"(?=[\w./~ -]*[^\W\d_])"
    r"(?:/?(?:[\w.~ -]+/)+[\w. -]+|/[\w. -]+|[\w. -]+\.[^\W\d_][\w-]*)(?::[0-9]+|#[\w.-]+)?",
    re.I,
)
FIELD_LIMIT = 180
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

    budget = ctx.context_remaining_chars
    words = recent_human_words(event.get("transcript_path"), int(ctx.config["compact_human_messages"]))
    reviews = ""
    if ctx.role == "manager" and ctx.topic_root is not None and not event.get("agent_id"):
        reviews = fit_reviews(ctx.topic_root, budget // 2 if words else budget)
        if reviews:
            budget -= len(reviews) + 2

    recovery = recovery_context(ctx)
    if words:
        recovery = recovery_with_words(recovery, words, budget, saved_pastes(ctx, words))
    else:
        recovery = clip_recovery(recovery, budget)
    return {"context": "\n\n".join(part for part in (reviews, recovery) if part)}


def recent_human_words(path: object, count: int) -> List[Word]:
    if not count or not isinstance(path, str) or not path:
        return []
    words = []
    for record in transcript.records(path):
        word = human_word(record)
        if word is not None and prompt_source(word[1], record) == "human":
            words.append(word)
    return sorted(words, key=lambda word: word[0])[-count:]


def saved_pastes(ctx, words):
    saved = {}
    if ctx.topic_root is not None and ctx.config.get("save_pastes"):
        directory = ctx.topic_root / "input" / "pastes"
        for text in {text for _, text in words}:
            try:
                target = pastes.find_saved(directory, pastes.paste_digest(text))
            except (OSError, UnicodeError):
                continue
            if target is not None:
                saved[text] = target.relative_to(ctx.topic_root)
    return saved


def review_sections(text: str):
    current = None
    for number, line in prose_lines(text):
        if line.lstrip().startswith("#"):
            if current is not None:
                yield current
            current = (number, {}) if normalize_record_name(line) == REVIEW_HEADING else None
        elif current is not None:
            label, separator, value = line.partition(":")
            if separator:
                if normalize_record_name(label) == "Закрито":
                    current[1]["Закрито"] = value.strip()
                elif label in REVIEW_FIELDS:
                    current[1][label] = value.strip()
    if current is not None:
        yield current


def has_closure_pointer(value: str) -> bool:
    if OPEN_CLOSURE.search(without_unicode_formatting(value).strip()):
        return False
    for link, code, plain in CLOSURE_TOKEN.findall(value):
        link = link.strip()
        if LINK_TARGET.fullmatch(link):
            return True
        if link.startswith("<") and link.endswith(">"):
            link = link[1:-1]
        target = link or (code or plain).strip().rstrip(".,;")
        if CLOSURE_POINTER.fullmatch(target):
            return True
    return False


def scan_reviews(topic: Path):
    reviews = []
    has_closed = False
    incomplete = False
    for brief in sorted((topic / "records").glob("*/brief.md")):
        if not paths.valid_task_id(brief.parent.name):
            continue
        try:
            raw, _ = read_bytes(brief)
            body = raw.decode("utf-8")
        except (OSError, UnicodeError, RecordError):
            incomplete = True
            continue
        for number, fields in review_sections(body):
            if has_closure_pointer(fields.get("Закрито", "")):
                has_closed = True
                continue
            details = []
            for label in REVIEW_FIELDS:
                value = " ".join(redact_secrets(fields.get(label) or "не вказано").split())
                if len(value) > FIELD_LIMIT:
                    value = value[:FIELD_LIMIT - 1].rstrip() + "…"
                details.append(f"{label}: {value}")
            reviews.append((f"{brief.relative_to(topic)}:{number}", " · ".join(details)))
    return reviews, has_closed and not incomplete


def fit_reviews(topic: Path, budget: int) -> str:
    reviews, has_closed = scan_reviews(topic)
    if not reviews:
        closed = "Відкритих зауважень ревʼю немає."
        return closed if has_closed and len(closed) <= budget else ""
    header = "Відкриті зауваження ревʼю:"
    text = header
    for index, (source, details) in enumerate(reviews):
        row = f"\n- `{source}` · {details}"
        remaining = len(reviews) - index - 1
        suffix = f"\nЩе {remaining} у дорученнях в `records/`." if remaining else ""
        if len(text) + len(row) + len(suffix) > budget:
            if index == 0:
                pointer = f"{header} {len(reviews)}. Почни з `{source}`."
                if len(pointer) <= budget:
                    return pointer
                pointer = f"{header} {len(reviews)} у `records/`."
                return pointer if len(pointer) <= budget else ""
            return text + f"\nЩе {remaining + 1} у дорученнях в `records/`."
        text += row
    return text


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
