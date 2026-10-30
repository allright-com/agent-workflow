"""Plugin options with their defaults: Claude Code does not apply manifest defaults at runtime."""
from __future__ import annotations

import os
import re
from typing import Dict, Mapping, Optional

DEFAULTS: Dict[str, object] = {
    "subagent_limit": 5,
    "turn_time_limit_min": 0,
    "save_pastes": False,
    "paste_min_chars": 3000,
    "compact_human_messages": 5,
    "context_cap_chars": 6000,
    "own_repos": [],
}
BOUNDS = {
    "subagent_limit": (0, 100),
    "turn_time_limit_min": (0, 240),
    "paste_min_chars": (200, 1_000_000),
    "compact_human_messages": (0, 20),
    "context_cap_chars": (500, 10_000),
}
ENV_PREFIX = "CLAUDE_PLUGIN_OPTION_"


def _parse(key: str, raw: str) -> object:
    default = DEFAULTS[key]
    if isinstance(default, list):
        # Claude Code exports multiple string options with JavaScript String(array).
        values = [value.strip().lower() for value in raw.split(",")] if raw.strip() else []
        if any(not re.fullmatch(r"[a-z0-9_.-]+/[a-z0-9_.-]+", value) for value in values):
            raise ValueError(raw)
        return list(dict.fromkeys(values))
    if isinstance(default, bool):
        lowered = raw.strip().lower()
        if lowered in ("true", "1", "yes", "on"):
            return True
        if lowered in ("false", "0", "no", "off", ""):
            return False
        raise ValueError(raw)
    value = float(raw)
    low, high = BOUNDS[key]
    if not low <= value <= high:
        raise ValueError(raw)
    return int(value)


def load(environ: Optional[Mapping[str, str]] = None, problems: Optional[list] = None) -> Dict[str, object]:
    """Saved option values from the hook environment; an invalid value falls back to the default."""
    environ = os.environ if environ is None else environ
    values = {key: list(value) if isinstance(value, list) else value for key, value in DEFAULTS.items()}
    for key in DEFAULTS:
        raw = environ.get(ENV_PREFIX + key.upper())
        if raw is None:
            continue
        try:
            values[key] = _parse(key, raw)
        except ValueError:
            if problems is not None:
                problems.append(f"{key}={raw!r}")
    return values
