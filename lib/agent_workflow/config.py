"""Plugin options with their defaults: Claude Code does not apply manifest defaults at runtime."""
from __future__ import annotations

import json
import os
import re
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Dict, Mapping, Optional

DEFAULTS: Dict[str, object] = {
    "subagent_limit": 5,
    "turn_time_limit_min": 5,
    "away_summary_min": 60,
    "save_pastes": False,
    "paste_min_chars": 3000,
    "compact_human_messages": 5,
    "context_cap_chars": 6000,
    "own_repos": [],
    "executor_model": "opus",
    "researcher_model": "sonnet",
    "manager_model": "",
    "autocompact_window": 0,
    "mcp_allow": [],
    "mcp_deny": [],
    "allow_co_authored_by": False,
    "commit_author": "",
}
BOUNDS = {
    "subagent_limit": (0, 100),
    "turn_time_limit_min": (0, 240),
    "away_summary_min": (0, 525_600),
    "paste_min_chars": (200, 1_000_000),
    "compact_human_messages": (0, 20),
    "context_cap_chars": (500, 10_000),
    "autocompact_window": (0, 1_000_000),
}
ENV_PREFIX = "CLAUDE_PLUGIN_OPTION_"
PLUGIN_ID = "agent-workflow@agent-workflow"
LAUNCH_OPTIONS = ("executor_model", "researcher_model", "manager_model", "autocompact_window")
MINUTE_OPTIONS = ("turn_time_limit_min", "away_summary_min")


def _parse(key: str, raw: str) -> object:
    default = DEFAULTS[key]
    if isinstance(default, list):
        # Claude Code exports multiple string options with JavaScript String(array).
        values = [value.strip() for value in raw.split(",")] if raw.strip() else []
        if key == "own_repos":
            values = [value.lower() for value in values]
            if any(not re.fullmatch(r"[a-z0-9_.-]+/[a-z0-9_.-]+", value) for value in values):
                raise ValueError(raw)
        else:
            values = [value for value in values if value]
        return list(dict.fromkeys(values))
    if isinstance(default, bool):
        lowered = raw.strip().lower()
        if lowered in ("true", "1", "yes", "on"):
            return True
        if lowered in ("false", "0", "no", "off", ""):
            return False
        raise ValueError(raw)
    if isinstance(default, str):
        return raw.strip()
    low, high = BOUNDS[key]
    if key in MINUTE_OPTIONS:
        if "_" in raw:
            raise ValueError(raw)
        try:
            minutes = Decimal(raw)
        except InvalidOperation as error:
            raise ValueError(raw) from error
        if not minutes.is_finite() or not low <= minutes <= high or minutes != int(minutes):
            raise ValueError(raw)
        return int(minutes)
    value = float(raw)
    if not low <= value <= high:
        raise ValueError(raw)
    if key == "autocompact_window" and value and (value < 100_000 or not value.is_integer()):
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


def _saved_options(environ: Mapping[str, str]) -> dict:
    directory = environ.get("CLAUDE_CONFIG_DIR")
    settings = (Path(directory).expanduser() if directory else Path.home() / ".claude") / "settings.json"
    # A terminal or Bash tool may lack the option variables exported for plugin hooks.
    try:
        data = json.loads(settings.read_text(encoding="utf-8"))
        saved = data["pluginConfigs"][PLUGIN_ID]["options"]
    except (OSError, ValueError, KeyError, TypeError):
        saved = {}
    return saved if isinstance(saved, dict) else {}


def minute_option_problems(environ: Optional[Mapping[str, str]] = None) -> list:
    """Invalid minute options for diagnostics, with hook environment values taking precedence."""
    environ = os.environ if environ is None else environ
    saved = _saved_options(environ)
    problems = []
    for key in MINUTE_OPTIONS:
        variable = ENV_PREFIX + key.upper()
        if variable not in environ and key not in saved:
            continue
        raw = environ.get(variable, saved.get(key))
        try:
            _parse(key, str(raw))
        except ValueError:
            problems.append(f"{key}={raw!r}")
    return problems


def load_launch_options(environ: Optional[Mapping[str, str]] = None) -> Dict[str, object]:
    """Explicit launch options from the environment or Claude Code's user settings."""
    environ = os.environ if environ is None else environ
    saved = _saved_options(environ)
    options = {}
    for key in LAUNCH_OPTIONS:
        raw = environ.get(ENV_PREFIX + key.upper(), saved.get(key))
        if isinstance(raw, str) or (key == "autocompact_window" and type(raw) in (int, float)):
            try:
                options[key] = _parse(key, str(raw))
            except ValueError:
                continue
    return options
