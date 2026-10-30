"""Separate work that will return control from services left running after an answer."""
from __future__ import annotations

import os
import shlex
from typing import List, Optional


def command_words(command: object) -> Optional[List[str]]:
    if not isinstance(command, str) or not command.strip():
        return None
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        lexer.commenters = ""
        words = list(lexer)
    except ValueError:
        return None
    if any(word in (";", "&", "&&", "|", "||", "(", ")", "<", ">", ">>")
           or any(char in word for char in "`$\n") for word in words):
        return None
    return words or None


def is_service(task: dict) -> bool:
    if task.get("type") == "service" or task.get("long_running") is True:
        return True
    words = command_words(task.get("command"))
    # A standalone HTTP preview has no natural completion; a test runner that starts one still does.
    if not (words and os.path.basename(words[0]) in ("python", "python3") and words[1:3] == ["-m", "http.server"]):
        return False
    arguments = iter(words[3:])
    port_seen = False
    for argument in arguments:
        if argument in ("--bind", "-b", "--directory", "-d", "--protocol", "-p"):
            if next(arguments, None) is None:
                return False
        elif argument.isdigit() and not port_seen and 0 <= int(argument) <= 65535:
            port_seen = True
        else:
            return False
    return True


def will_wake(task: dict) -> bool:
    return (not task.get("failed") and not task.get("is_error") and not is_service(task)
            and task.get("status") in (None, "running", "pending"))
