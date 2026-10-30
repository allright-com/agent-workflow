"""Optional: keep a long message of the human verbatim in the topic, so the source is not lost.

Off unless save_pastes is set. Writes input/pastes/<UTC date>-<12 hex of sha256>.md with owner-only
permissions; the same text is stored once. Only human prompts of role sessions inside a topic are kept.
"""
from __future__ import annotations

import hashlib
import time
from typing import Optional

from agent_workflow import paths, transcript
from agent_workflow.words import plural

EVENTS = ("UserPromptSubmit",)
ORDER = 90
KIND = "advisory"


def handle(event: dict, ctx) -> Optional[dict]:
    if ctx.role is None or not ctx.config.get("save_pastes") or ctx.topic_root is None:
        return None
    prompt = event.get("prompt")
    if not isinstance(prompt, str) or transcript.prompt_source(prompt) != "human":
        return None
    if len(prompt) < int(ctx.config.get("paste_min_chars") or 0):
        return None
    digest = hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:12]
    directory = ctx.topic_root / "input" / "pastes"
    existing = sorted(directory.glob(f"*-{digest}.md")) if directory.is_dir() else []
    target = existing[0] if existing else directory / f"{time.strftime('%Y-%m-%d', time.gmtime())}-{digest}.md"
    if not existing:
        paths.atomic_write_text(target, prompt if prompt.endswith("\n") else prompt + "\n", mode=0o600)
    relative = target.relative_to(ctx.topic_root)
    size = plural(len(prompt), "знак", "знаки", "знаків")
    return {"context": (f"Повідомлення людини ({size}) збережено дослівно: {relative}. "
                        "Посилайся на файл замість переказу; це джерело лише для читання.")}
