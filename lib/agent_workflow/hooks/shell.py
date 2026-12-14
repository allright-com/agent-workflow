"""Read literal shell targets with the reference workspace hook's parser and fallback.

This is a textual scan, not shell evaluation. Unknown programs and computed code pass through.
A here-document body stays data unless a shell reads it as its script; an unquoted body also
exposes the command substitutions Bash runs while expanding it.
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple

CONTROL = {";", "&&", "||", "|", "&", "(", ")", "{", "}"}
WRITE_REDIRECTS = {">", ">>", ">|", "&>", "&>>", "<>", ">&"}
INPUT_REDIRECTS = {"<", "<>", "<&", "<<", "<<-", "<<<"}
OPERATORS = ("&>>", "<<<", "<<-", "&&", "||", ">>", "<<", ">&", "<&", ">|", "&>", "<>")
HEREDOC_OPERATORS = {("<<", True), ("<<-", True)}
ANSI_C = {"a": "\a", "b": "\b", "e": "\x1b", "E": "\x1b", "f": "\f", "n": "\n", "r": "\r", "t": "\t",
          "v": "\v", "\\": "\\", "'": "'", '"': '"', "?": "?"}
ANSI_C_HEX = {"x": r"[0-9A-Fa-f]{1,2}", "u": r"[0-9A-Fa-f]{1,4}", "U": r"[0-9A-Fa-f]{1,8}"}
ASSIGNMENT = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.S)
VARIABLE = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))")
SHELLS = {"bash", "sh", "zsh", "dash", "ksh"}
WRAPPERS = {"env", "command", "builtin", "exec", "sudo", "nohup", "setsid", "timeout"}


class Word:
    def __init__(self, text: str, dynamic: bool = False) -> None:
        self.text = text
        self.dynamic = dynamic


class Heredoc(str):
    """A here-document delimiter; body stays None when the end of the body is unknown."""
    body: Optional[str] = None
    quoted = False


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


def tokens(command: str) -> List[Tuple[str, bool]]:
    """Keep quoted punctuation distinct from shell operators and here-document bodies out of the stream.

    Bash runs the complete lines before a line with an unmatched quote, so only those are returned.
    """
    result: List[Tuple[str, bool]] = []
    word, started, quoted, quote, index, complete = "", False, False, "", 0, 0
    pending: List[Tuple[Heredoc, bool, bool]] = []
    while index < len(command):
        char = command[index]
        if quote:
            if char == quote:
                quote = ""
            elif char == "\\" and quote == '"' and command.startswith("\n", index + 1):
                index += 1
            elif char == "\\" and quote == '"' and index + 1 < len(command) and command[index + 1] in '$`"\\':
                index += 1
                word += command[index]
            else:
                word += char
            index += 1
            continue
        if char == "\\" and command.startswith("\n", index + 1):
            index += 2
            continue
        if char == "$" and command.startswith("'", index + 1):
            text, index = ansi_c(command, index + 2)
            if text is None:
                return unclosed(result, complete)
            word, started, quoted = word + text, True, True
            continue
        if char == "$" and command.startswith('"', index + 1):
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
                if result and result[-1] in HEREDOC_OPERATORS:
                    heredoc = Heredoc(word)
                    heredoc.quoted = quoted
                    # Bash keeps braces and parentheses inside the delimiter word; this scan would split it.
                    pending.append((heredoc, result[-1][0] == "<<-", char not in "({}"))
                    result.append((heredoc, False))
                else:
                    result.append((word, False))
                word, started, quoted = "", False, False
            if char == "\n":
                result.append((";", True))
                index += 1
                if pending:
                    index = read_heredocs(command, index, pending)
                    pending = []
                complete = len(result)
                continue
            if not char.isspace():
                operator = next((op for op in OPERATORS if command.startswith(op, index)), char)
                result.append((operator, True))
                index += len(operator) - 1
        else:
            word += char
            started = True
        index += 1
    if quote:
        return unclosed(result, complete)
    if started:
        result.append((word, False))
    return result


def unclosed(result: List[Tuple[str, bool]], complete: int) -> List[Tuple[str, bool]]:
    if not complete:
        raise ValueError("unclosed quote")
    return result[:complete]


def ansi_c(command: str, index: int) -> Tuple[Optional[str], int]:
    """Decode Bash's $'…' quoting from just after the opening quote; None when it does not close."""
    text: List[str] = []
    while index < len(command):
        char = command[index]
        if char == "'":
            return "".join(text), index + 1
        if char != "\\" or index + 1 == len(command):
            text.append(char)
            index += 1
            continue
        escape, index = command[index + 1], index + 2
        digits = re.match(r"[0-7]{0,2}" if escape in "01234567" else ANSI_C_HEX.get(escape, r"(?!)"),
                          command[index:index + 8])
        if escape in ANSI_C:
            text.append(ANSI_C[escape])
        elif escape in "01234567":
            text.append(chr(int(escape + digits[0], 8) & 0xFF))
            index += len(digits[0])
        elif digits:
            value = int(digits[0], 16)
            text.append(chr(value) if value <= 0x10FFFF else "")
            index += len(digits[0])
        elif escape == "c" and index < len(command):
            text.append(chr(ord(command[index]) & 0x1F))
            index += 1
        else:
            text.append("\\" + escape)
    return None, index


def read_heredocs(command: str, start: int, pending: List[Tuple[Heredoc, bool, bool]]) -> int:
    """Attach each body; when an end is unknown, the rest is read as commands, as the older scan did."""
    index, bodies = start, []
    for heredoc, strip_tabs, supported in pending:
        found = heredoc_body(command, index, str(heredoc), not heredoc.quoted, strip_tabs) if supported else None
        if found is None:
            return start
        bodies.append(found[0])
        index = found[1]
    for (heredoc, _, _), body in zip(pending, bodies):
        heredoc.body = body
    return index


def heredoc_body(command: str, index: int, delimiter: str, unquoted: bool,
                 strip_tabs: bool) -> Optional[Tuple[str, int]]:
    """Bash drops backslash-newline in an unquoted body before it compares a line with the delimiter."""
    lines: List[str] = []
    while index < len(command):
        line: List[str] = []
        while index < len(command) and command[index] != "\n":
            if unquoted and command[index] == "\\" and index + 1 < len(command):
                if command[index + 1] != "\n":
                    line.append(command[index:index + 2])
                index += 2
                continue
            line.append(command[index])
            index += 1
        index += 1
        text = "".join(line)
        if strip_tabs:
            text = text.lstrip("\t")
        if text == delimiter:
            return "".join(lines), min(index, len(command))
        lines.append(text + "\n")
    return None


def substitutions(text: str) -> List[str]:
    """Code of the command substitutions Bash runs while it expands an unquoted here-document body."""
    found: List[str] = []
    index = 0
    while index < len(text):
        if text[index] == "\\":
            index += 2
        elif text.startswith("$(", index) or text[index] == "`":
            index = substitution(text, index, found)
        else:
            index += 1
    return found


def substitution(text: str, start: int, found: List[str]) -> int:
    """Record the code at start and the substitutions nested in it; an unclosed one keeps the rest as code."""
    if text[start] == "`":
        code, index = [], start + 1
        while index < len(text) and text[index] != "`":
            if text[index] == "\\" and index + 1 < len(text) and text[index + 1] in "$`\\":
                index += 1
            code.append(text[index])
            index += 1
        found.append("".join(code))
        return index + 1
    index, depth, quote = start + 2, 1, ""
    while index < len(text):
        char = text[index]
        if quote == "'":
            quote = "" if char == "'" else quote
        elif char == "\\":
            index += 1
        elif text.startswith("$(", index) or char == "`":
            index = substitution(text, index, found)
            continue
        elif quote:
            quote = "" if char == '"' else quote
        elif char in "'\"":
            quote = char
        elif char == "#" and text[index - 1] in " \t\n;&|()":
            end = text.find("\n", index)
            index = len(text) if end < 0 else end
            continue
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if not depth:
                found.append(text[start + 2:index])
                return index + 1
        index += 1
    found.append(text[start + 2:])
    return len(text)


def script_text(heredoc: Heredoc) -> str:
    """What a shell reads from the body: unquoted bodies lose the backslashes that quote $, ` and \\."""
    return heredoc.body if heredoc.quoted else re.sub(r"\\([$`\\])", r"\1", heredoc.body or "")


def shell_input(args: List[str]) -> Tuple[str, Optional[str]]:
    """Where a shell reads its commands: a -c string, its standard input or a script file."""
    command = stdin = False
    index = 0
    while index < len(args):
        arg = args[index]
        index += 1
        if arg in {"--", "-"}:
            break
        if arg.startswith("--"):
            index += arg in {"--rcfile", "--init-file"}
            continue
        if len(arg) < 2 or arg[0] not in "-+":
            index -= 1
            break
        for letter in arg[1:]:
            command = command or letter == "c"
            stdin = stdin or letter == "s"
            index += letter in "oO"
    operands = args[index:]
    if command:
        return "command", operands[0] if operands else None
    return ("stdin", None) if stdin or not operands else ("file", operands[0])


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
    """Join without folding `..`: the kernel applies it after the links before it."""
    if value is None:
        return None
    target = Path(value)
    return target if target.is_absolute() else Path(cwd) / target


def logical(value: Optional[str], cwd: Path) -> Optional[Path]:
    """Folds `..` like the shell's own logical cd and pushd."""
    target = resolve(value, cwd)
    return None if target is None else Path(os.path.abspath(target))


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


def nested(code: str, cwd: Path, variables: Dict[str, str], depth: int) -> List[Simple]:
    """An inner shell whose first line does not parse runs nothing."""
    try:
        return commands(code, cwd, variables, depth)
    except ValueError:
        return []


def commands(command: str, cwd: Path, variables: Optional[Dict[str, str]] = None, depth: int = 0) -> List[Simple]:
    if depth > 5:
        return []
    variables = dict(os.environ if variables is None else variables)
    result, segment, parents = [], [], []
    piped: List[str] = []  # Here-document text a pipe may carry to the next command's standard input.
    flow: List[str] = []
    for value, operator in tokens(command) + [(";", True)]:
        if not (operator and value in CONTROL):
            segment.append((value, operator))
            continue
        args, redirects, inputs, heredocs, descriptor, index = [], [], [], [], "", 0
        while index < len(segment):
            text, is_operator = segment[index]
            if is_operator and index + 1 < len(segment):
                target = segment[index + 1][0]
                if writes_file(text, Word(target)):
                    redirects.append((text, Word(target)))
                if isinstance(target, Heredoc):
                    heredocs.append(target)
                if text in INPUT_REDIRECTS and descriptor in {"", "0"}:
                    inputs.append((text, target))
                descriptor = ""
                index += 2
                continue
            if not is_operator and text.isdigit() and index + 1 < len(segment) and segment[index + 1][1]:
                descriptor = text
            elif not is_operator:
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
        # Bash expands an unquoted body before it runs the command that reads it.
        for heredoc in heredocs:
            if heredoc.body is not None and not heredoc.quoted:
                for code in substitutions(heredoc.body):
                    result.extend(nested(code, redirect_cwd, redirect_variables, depth + 1))
        built = bool(args or redirects)
        if built:
            result.append(simple)
        if simple.program in {"cd", "pushd"}:
            destinations = [arg for arg in simple.args if not arg.startswith("-")]
            destination = destinations[0] if destinations else local.get("HOME", str(Path.home()))
            cwd = logical(expand(Word(destination), local), cwd) or cwd
        stdin = piped
        for kind, source in inputs:
            if kind in {"<<", "<<-"}:
                stdin = [script_text(source)] if isinstance(source, Heredoc) and source.body is not None else []
            else:
                stdin = [source + "\n"] if kind == "<<<" else []
        if simple.program in SHELLS:
            mode, script = shell_input(simple.args)
            for code in [script] if mode == "command" and script is not None else stdin if mode == "stdin" else []:
                result.extend(nested(code, cwd, local, depth + 1))
            stdin = []
        if built:
            flow = stdin
        piped = flow if value == "|" else piped if value in {"(", "{"} else []
        segment = []
        if value == "(":
            parents.append((cwd, dict(variables)))
        elif value == ")" and parents:
            cwd, variables = parents.pop()
    return result
