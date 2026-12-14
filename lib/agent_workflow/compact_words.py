"""Restore explicitly human transcript messages without inferring provenance from their text."""
from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from agent_workflow import transcript

Word = Tuple[datetime, str]
SafeWord = Tuple[datetime, str, int, Optional[Path]]
HEAD_LIMIT = 500
HEADER = "Останні слова людини — бере машина з журналу сесії, не з підсумку (найсвіжіше внизу):"
SECRET_PATTERNS = (
    ("приватний ключ", re.compile(
        r"-----BEGI[N] ((?:(?:RSA|EC|DSA|OPENSSH|ENCRYPTED) )?PRIVATE KE[Y])-----"
        r"[\s\S]*?(?:-----END \1-----|\Z)")),
    ("Anthropic", re.compile(r"(?<!\w)sk-an[t]-[A-Za-z0-9_-]{12,}")),
    ("OpenAI", re.compile(r"(?<!\w)sk-(?!an[t]-)[A-Za-z0-9_-]{12,}")),
    ("GitHub", re.compile(r"(?<!\w)(?:gh[pousr]_|github_pa[t]_)[A-Za-z0-9_]{12,}")),
    ("Google API", re.compile(r"(?<!\w)AIz[a][A-Za-z0-9_-]{12,}")),
    ("AWS access key ID", re.compile(r"(?<!\w)(?:AKIA|ASIA)[A-Z0-9]{16}(?!\w)")),
    ("Slack", re.compile(r"(?<!\w)xox[abprs]-[A-Za-z0-9_-]{12,}")),
    ("JWT", re.compile(r"(?<!\w)eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")),
)
AWS_VALUE = re.compile(
    r"(?i)(\baws[_-](?:secret[_-]access[_-]key|session[_-]token)\s*[:=]\s*[\"']?)"
    r"([A-Za-z0-9/+=]{40,})")


def redact_secrets(text: str) -> str:
    for name, pattern in SECRET_PATTERNS:
        text = pattern.sub(lambda match: f"[секрет: {name}, {len(match[0])} знаків]", text)
    return AWS_VALUE.sub(
        lambda match: f"{match[1]}[секрет: AWS, {len(match[2])} знаків]", text)


def human_word(record: dict) -> Optional[Word]:
    if any(record.get(flag) for flag in ("isMeta", "isCompactSummary", "isSidechain")):
        return None
    source = record
    stamp = record.get("timestamp")
    if record.get("type") == "attachment":
        source = record.get("attachment")
        if (not isinstance(source, dict) or source.get("type") != "queued_command"
                or source.get("commandMode") != "prompt" or source.get("isMeta")):
            return None
        text = source.get("prompt")
        stamp = source.get("timestamp") or stamp
    elif record.get("type") == "user":
        message = record.get("message")
        if not isinstance(message, dict) or message.get("role") != "user":
            return None
        text = message.get("content")
        if isinstance(text, list):
            if not text or any(not isinstance(block, dict) or block.get("type") != "text"
                               or not isinstance(block.get("text"), str) for block in text):
                return None
            text = "\n".join(block["text"] for block in text)
    else:
        return None
    origin = source.get("origin")
    if (not isinstance(origin, dict) or origin.get("kind") != "human"
            or not isinstance(text, str) or not text.strip() or not isinstance(stamp, str)):
        return None
    try:
        when = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        if when.tzinfo is None:
            return None
        return when.astimezone(), text
    except (ValueError, OverflowError, OSError):
        return None


def recent_words(path: object, count: int) -> List[Word]:
    if not count or not isinstance(path, str) or not path:
        return []
    words = [word for record in transcript.records(path) for word in [human_word(record)] if word is not None]
    return sorted(words, key=lambda word: word[0])[-count:]


def render_words(words: List[SafeWord], head: int) -> str:
    lines = [HEADER]
    for when, text, length, saved in words:
        prefix = f"— {when:%d.%m %H:%M}: «{text[:head]}»" if head else ""
        if len(text) > head:
            source = f"у журналі сесії, {when:%d.%m %H:%M:%S}"
            if saved is not None:
                source += f", збережена вставка `{saved}`"
            marker = f"[усього {length} знаків — {source}]"
            lines.append(f"{prefix} {marker}" if prefix else f"— {marker}")
        else:
            lines.append(prefix)
    return "\n".join(lines)


def fit_words(words: List[Word], budget: int, saved: Optional[Dict[str, Path]] = None) -> str:
    saved = saved or {}
    safe = [(when, redact_secrets(text), len(text), saved.get(text)) for when, text in words]
    while safe:
        # Length can drop when a short message no longer needs its truncation marker.
        for head in range(HEAD_LIMIT, -1, -1):
            block = render_words(safe, head)
            if len(block) <= budget:
                return block
        safe.pop(0)
    return ""


def clip_recovery(recovery: str, room: int) -> str:
    if len(recovery) <= room:
        return recovery
    marker = "… [скорочено за лімітом контексту]"
    if room <= len(marker):
        return ""
    return recovery[:room - len(marker) - 1].rstrip() + " " + marker


def recovery_with_words(recovery: str, words: List[Word], budget: int,
                        saved: Optional[Dict[str, Path]] = None) -> str:
    # Reserve half for disk state; short messages leave their unused space to the state.
    reserve = min(len(recovery), budget // 2)
    block = fit_words(words, budget - reserve - 2, saved)
    if not block:
        block = fit_words(words, budget, saved)
    if not block:
        return clip_recovery(recovery, budget)
    room = budget - len(block) - 2
    recovery = clip_recovery(recovery, room)
    return recovery + "\n\n" + block if recovery else block
