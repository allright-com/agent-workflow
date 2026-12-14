"""Read literal shell targets with the reference workspace hook's parser and fallback.

This is a textual scan, not shell evaluation. Unknown programs and computed code
pass through; callers also pass through commands with unmatched quotes.
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple

CONTROL = {";", "&&", "||", "|", "&", "(", ")", "{", "}"}
WRITE_REDIRECTS = {">", ">>", ">|", "&>", "&>>", "<>", ">&"}
OPERATORS = ("&>>", "<<<", "<<-", "&&", "||", ">>", "<<", ">&", "<&", ">|", "&>", "<>")
HEREDOC_OPERATORS = {("<<", True), ("<<-", True)}
HEREDOC_WORD = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9_-]*")
ASSIGNMENT = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.S)
VARIABLE = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))")
SHELLS = {"bash", "sh", "zsh", "dash", "ksh"}
WRAPPERS = {"env", "command", "builtin", "exec", "sudo", "nohup", "setsid", "timeout"}


class Word:
    def __init__(self, text: str, dynamic: bool = False) -> None:
        self.text = text
        self.dynamic = dynamic


class Simple:
    def __init__(self, argv: List[Word], redirects: List[Tuple[str, Word]], cwd: Path, depth: int,
                 variables: Optional[Dict[str, str]] = None,
                 redirect_variables: Optional[Dict[str, str]] = None, redirect_cwd: Optional[Path] = None) -> None:
        self.argv = argv
        self.redirects = redirects
        self.cwd = cwd
        self.depth = depth
        self.variables = dict(variables or {})
        self.redirect_variables = dict(redirect_variables or {})
        self.redirect_cwd = redirect_cwd if redirect_cwd is not None else cwd

    @property
    def program(self) -> str:
        return os.path.basename(self.argv[0].text) if self.argv else ""

    @property
    def args(self) -> List[str]:
        return [word.text for word in self.argv[1:]]


def tokens(command: str, *, read_heredocs: bool = True) -> List[Tuple[str, bool]]:
    """Keep quoted punctuation distinct from shell operators."""
    result, word, started, quote, index = [], "", False, "", 0
    heredocs: List[Tuple[str, bool, bool]] = []
    quoted = False
    while index < len(command):
        char = command[index]
        if quote:
            if char == quote:
                quote = ""
            elif char == "\\" and quote == '"' and index + 1 < len(command) and command[index + 1] in '$`"\\\n':
                index += 1
                word += command[index]
            else:
                word += char
            index += 1
            continue
        if char in "'\"":
            quote, started, quoted = char, True, True
        elif char == "\\" and index + 1 < len(command):
            index += 1
            word += command[index]
            started = quoted = True
        elif char == "#" and not started:
            end = command.find("\n", index)
            index = len(command) if end < 0 else end
            continue
        elif char.isspace() or char in ";&|()<>{}":
            if char == "{" and word.endswith("$"):
                end = command.find("}", index)
                if end >= 0:
                    word += command[index:end + 1]
                    index = end + 1
                    continue
            if started:
                if read_heredocs and result and result[-1] in HEREDOC_OPERATORS:
                    heredocs.append((word, quoted, result[-1][0] == "<<-"))
                result.append((word, False))
                word, started, quoted = "", False, False
            if char == "\n":
                result.append((";", True))
                if heredocs:
                    end = heredocs_end(command, index + 1, heredocs)
                    if end is None:
                        return tokens(command, read_heredocs=False)
                    heredocs.clear()
                    index = end
                    continue
            elif not char.isspace():
                operator = next((op for op in OPERATORS if command.startswith(op, index)), char)
                result.append((operator, True))
                index += len(operator) - 1
        else:
            word += char
            started = True
        index += 1
    if quote:
        raise ValueError("unclosed quote")
    if started:
        result.append((word, False))
    return result


def heredocs_end(command: str, start: int, heredocs: List[Tuple[str, bool, bool]]) -> Optional[int]:
    """Skip literal input, keeping the conservative scan when an unquoted body can run commands."""
    for delimiter, quoted, strip_tabs in heredocs:
        if not HEREDOC_WORD.fullmatch(delimiter):
            return None
        while start < len(command):
            end = command.find("\n", start)
            end = len(command) if end < 0 else end
            line = command[start:end]
            start = min(end + 1, len(command))
            if (line.lstrip("\t") if strip_tabs else line) == delimiter:
                break
            if not quoted and ("$(" in line or "`" in line or line.endswith("\\")):
                return None
        else:
            return None
    return start


def expand_text(value: str, variables: Dict[str, str]) -> str:
    return VARIABLE.sub(lambda match: variables.get(match[1] or match[2], match[0]), value)


def expand(word: Word, variables: Dict[str, str]) -> Optional[str]:
    value = expand_text(word.text, variables)
    if word.dynamic or not value or "$" in value or "`" in value:
        return None
    if value == "~" or value.startswith("~/"):
        value = variables.get("HOME", str(Path.home())) + value[1:]
    return value


def resolve(value: Optional[str], cwd: Path) -> Optional[Path]:
    if value is None:
        return None
    target = Path(value)
    return Path(os.path.abspath(target if target.is_absolute() else cwd / target))


def writes_file(operator: str, word: Word) -> bool:
    operator = operator.lstrip("0123456789")
    return operator in WRITE_REDIRECTS and not (operator == ">&" and (word.text.isdigit() or word.text == "-"))


def strip_wrappers(args: List[str], cwd: Path, variables: Dict[str, str]):
    while args and Path(args[0]).name in WRAPPERS:
        wrapper = Path(args.pop(0)).name
        while args and (args[0].startswith("-") or ASSIGNMENT.match(args[0])):
            value = args.pop(0)
            match = ASSIGNMENT.match(value)
            if match:
                variables[match[1]] = expand_text(match[2], variables)
            elif value in {"-u", "-g", "-h", "--user", "--group", "--chdir", "-C"} and args:
                argument = args.pop(0)
                if value in {"--chdir", "-C"}:
                    cwd = resolve(expand(Word(argument), variables), cwd) or cwd
        if wrapper == "timeout" and args:
            args.pop(0)
    return args, cwd


def commands(command: str, cwd: Path, variables: Optional[Dict[str, str]] = None, depth: int = 0) -> List[Simple]:
    if depth > 5:
        return []
    variables = dict(os.environ if variables is None else variables)
    result, segment, parents = [], [], []
    for value, operator in tokens(command) + [(";", True)]:
        if not (operator and value in CONTROL):
            segment.append((value, operator))
            continue
        args, redirects, index = [], [], 0
        while index < len(segment):
            text, is_operator = segment[index]
            if is_operator and index + 1 < len(segment):
                target = segment[index + 1][0]
                if writes_file(text, Word(target)):
                    redirects.append((text, Word(target)))
                index += 2
                continue
            if not is_operator and not (text.isdigit() and index + 1 < len(segment) and segment[index + 1][1]):
                args.append(text)
            index += 1
        redirect_variables = dict(variables)
        local = dict(variables)
        while args and ASSIGNMENT.match(args[0]):
            match = ASSIGNMENT.match(args.pop(0))
            local[match[1]] = expand_text(match[2], local)
        if not args:
            variables.update(local)
        redirect_cwd = cwd
        args, simple_cwd = strip_wrappers(args, cwd, local)
        # Wrapper chdir affects the textual scan just as it does in the reference.
        cwd = simple_cwd
        args = [expand_text(arg, local) for arg in args]
        simple = Simple([Word(arg) for arg in args], redirects, cwd, depth, local, redirect_variables, redirect_cwd)
        if args or redirects:
            result.append(simple)
        if simple.program in {"cd", "pushd"}:
            destinations = [arg for arg in simple.args if not arg.startswith("-")]
            destination = destinations[0] if destinations else local.get("HOME", str(Path.home()))
            cwd = resolve(expand(Word(destination), local), cwd) or cwd
        if simple.program in SHELLS:
            for position, arg in enumerate(simple.args[:-1]):
                if arg.startswith("-") and "c" in arg:
                    result.extend(commands(simple.args[position + 1], cwd, local, depth + 1))
                    break
        segment = []
        if value == "(":
            parents.append((cwd, dict(variables)))
        elif value == ")" and parents:
            cwd, variables = parents.pop()
    return result
