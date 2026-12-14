"""Optional: keep a long message of the human verbatim in the topic, so the source is not lost.

Off unless save_pastes is set. Writes input/pastes/<UTC date>-<12 hex of sha256>.md with owner-only
permissions; the same text is stored once. Only human prompts of role sessions inside a topic are kept.
"""
from __future__ import annotations

import hashlib
import time
from pathlib import Path
from typing import Optional

from agent_workflow import paths
from agent_workflow.hooks.handlers.answer_first import prompt_source
from agent_workflow.words import plural

EVENTS = ("UserPromptSubmit",)
ORDER = 90
KIND = "advisory"


def paste_digest(prompt: str) -> str:
    return hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:12]


def find_saved(directory: Path, digest: str) -> Optional[Path]:
    return next((path for path in sorted(directory.glob(f"*-{digest}.md")) if path.is_file()), None)


def handle(event: dict, ctx) -> Optional[dict]:
    if ctx.role is None or not ctx.config.get("save_pastes") or ctx.topic_root is None or event.get("agent_id"):
        return None
    prompt = event.get("prompt")
    if prompt_source(prompt, event) != "human":
        return None
    if len(prompt) < int(ctx.config.get("paste_min_chars") or 0):
        return None
    digest = paste_digest(prompt)
    directory = ctx.topic_root / "input" / "pastes"
    target = find_saved(directory, digest)
    if target is None:
        target = directory / f"{time.strftime('%Y-%m-%d', time.gmtime())}-{digest}.md"
        paths.atomic_write_text(target, prompt if prompt.endswith("\n") else prompt + "\n", mode=0o600)
    relative = target.relative_to(ctx.topic_root)
    size = plural(len(prompt), "знак", "знаки", "знаків")
    return {"context": (f"Повідомлення людини ({size}) збережено дослівно: {relative}. "
                        "Посилайся на файл замість переказу; це джерело лише для читання.")}
