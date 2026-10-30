"""Recognize an executed wait and the sessions its selectors actually cover."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import pwd
import re
import sys
from functools import lru_cache
from typing import Optional

from agent_workflow import paths
from agent_workflow.registry.background import command_words

ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


@lru_cache(maxsize=1)
def _parser():
    from agent_workflow.commands import wait
    parser = _Parser(add_help=False)
    wait.configure(parser)
    return parser


def _unwrap(words):
    overrides = {}
    cleared = False
    index = 0
    while index < len(words) and ASSIGNMENT.match(words[index]):
        key, _, value = words[index].partition("=")
        overrides[key] = value
        index += 1
    external = False
    while index < len(words):
        if words[index] == "command" and not external:
            index += 1
            if words[index:index + 1] == ["--"]:
                index += 1
        elif os.path.basename(words[index]) == "env":
            # env runs executables, so a following command cannot be the shell builtin.
            external = True
            index += 1
            while index < len(words) and words[index].startswith("-"):
                option = words[index]
                index += 1
                if option == "--":
                    break
                if option in ("-i", "--ignore-environment"):
                    cleared = True
                    overrides.clear()
                elif option in ("-u", "--unset") and index < len(words):
                    key = words[index]
                    index += 1
                    if not key or "=" in key:
                        return None
                    overrides[key] = None
                elif option.startswith("--unset="):
                    key = option.partition("=")[2]
                    if not key or "=" in key:
                        return None
                    overrides[key] = None
                else:
                    return None
            while index < len(words) and ASSIGNMENT.match(words[index]):
                key, _, value = words[index].partition("=")
                overrides[key] = value
                index += 1
        else:
            break
    return words[index:], overrides, cleared


def selection(command: object) -> Optional[dict]:
    words = command_words(command)
    unpacked = _unwrap(words) if words else None
    if unpacked is None:
        return None
    words, overrides, cleared = unpacked
    if not words or os.path.basename(words[0]) not in ("aw", "agent-workflow") or words[1:2] != ["wait"]:
        return None
    try:
        arguments = _parser().parse_args(words[2:])
    except ValueError:
        return None
    if not 0 < arguments.timeout <= 1440:
        return None
    options = {"--" + key: value for key, value in vars(arguments).items() if value is not None and value is not False}
    options.update(environment=overrides, clear_environment=cleared)
    return options


def _expand(value, environ):
    if value == "~" or value.startswith("~/"):
        home = environ.get("HOME")
        if home is None:
            home = pwd.getpwuid(os.getuid()).pw_dir
        return Path(home + value[1:])
    return Path(value).expanduser()


def _registry(environ):
    if environ.get("AW_STATE_DIR"):
        return _expand(environ["AW_STATE_DIR"], environ).resolve()
    if sys.platform == "darwin":
        return _expand("~/Library/Application Support/agent-workflow", environ).resolve()
    base = environ.get("XDG_STATE_HOME") or ""
    if not os.path.isabs(base):
        base = _expand("~/.local/state", environ)
    return (Path(base) / "agent-workflow").resolve()


def covers(command: object, child, sessions, topic, environ=None) -> bool:
    from agent_workflow.registry import view
    options = selection(command)
    if options is None:
        return False
    original = dict(os.environ if environ is None else environ)
    if topic is not None:
        original.setdefault("AW_TOPIC", str(topic))
    effective = {} if options["clear_environment"] else dict(original)
    for key, value in options["environment"].items():
        if value is None:
            effective.pop(key, None)
        else:
            effective[key] = value
    if _registry(original) != _registry(effective):
        return False
    if options.get("--session"):
        matches = view.find(sessions, options["--session"])
        return len(matches) == 1 and matches[0].session_id == child.session_id
    if options.get("--task"):
        if not paths.valid_task_id(options["--task"]):
            return False
        explicit = options.get("--topic")
        if explicit:
            explicit = str(_expand(explicit, effective))
        if effective.get("AW_TOPIC"):
            effective["AW_TOPIC"] = str(_expand(effective["AW_TOPIC"], effective))
        selected_topic = view.current_topic(explicit, environ=effective)
        return bool(selected_topic and not child.nested and child.task == options["--task"]
                    and view.same_path(child.topic, selected_topic))
    callers = view.caller_sessions(sessions, effective)
    return child.parent_session in callers and child.session_id not in callers
