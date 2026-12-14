"""Parse the same shell forms for file boundaries and Git attribution."""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple

PIPES = {"|", "|&"}
CONTROL = {";", "&&", "||", "&", "(", ")"} | PIPES
WRITE_REDIRECTS = {">", ">>", ">|", "&>", "&>>", "<>", ">&"}
INPUT_REDIRECTS = {"<", "<>", "<&", "<<", "<<-", "<<<"}
OPERATORS = sorted(CONTROL | WRITE_REDIRECTS | INPUT_REDIRECTS, key=len, reverse=True)
HEREDOC_OPERATORS = {"<<", "<<-"}
CONTINUATIONS = {(op, True) for op in PIPES | {"&&", "||"}}
ANSI_C = {"a": "\a", "b": "\b", "e": "\x1b", "E": "\x1b", "f": "\f", "n": "\n", "r": "\r", "t": "\t",
          "v": "\v", "\\": "\\", "'": "'", '"': '"', "?": "?"}
ANSI_C_HEX = {"x": r"[0-9A-Fa-f]{1,2}", "u": r"[0-9A-Fa-f]{1,4}", "U": r"[0-9A-Fa-f]{1,8}"}
ASSIGNMENT = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.S)
VARIABLE = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))")
SHELLS = {"bash", "sh", "zsh", "dash", "ksh"}
OPERAND_TARGETS = {"tee", "touch", "rm", "unlink", "rmdir", "mkdir", "truncate", "chmod", "chown", "chgrp"}
TRANSFERS = {"cp", "mv", "install", "ln"}
WRITERS = SHELLS | OPERAND_TARGETS | TRANSFERS | {"git", "gh", "sed", "perl", "dd", "patch"}
WRAPPERS = {"env", "command", "builtin", "exec", "sudo", "nohup", "setsid", "timeout", "nice", "time"}
WRAPPER_FLAGS = {"--", "-i", "--ignore-environment", "-p", "-n", "--non-interactive", "-f", "--fork",
                 "-w", "--wait", "--foreground", "--preserve-status"}
WRAPPER_VALUES = {"-u", "-g", "-h", "--user", "--group", "--unset", "--adjustment", "--signal", "--kill-after"}
DATA_READERS = {"cat", "tee", "wc", "grep", "rg", "head", "tail", "tr", "cut", "sort", "uniq", "jq", "diff",
                "read", "printf", "echo", "true", "false"}
READ_COMMANDS = {"cat", "echo", "printf", "pwd", "true", "false", "test", "[", "ls", "wc", "head", "tail",
                 "grep", "cut", "tr", "date", "dirname", "basename", "which", "whoami", ":", ""}
KEYWORDS = {"if", "then", "elif", "else", "fi", "for", "in", "do", "done", "while", "until", "case", "esac",
            "function", "select", "coproc", "!"}
PROBLEMS = {
    "pipeline": "конвеєр. Запиши його в один рядок із явним джерелом даних",
    "script": "вхідний сценарій. Збережи сценарій у файл замість heredoc і запусти його окремо",
    "heredoc": "межі heredoc. Укажи простий маркер на окремому рядку",
    "descriptor": "перенаправлення через дескриптор. Передай сценарій файлом",
    "redirect": "перенаправлення. Укажи файл окремим аргументом",
    "parent": "шлях після посилання. Укажи шлях без `..`",
    "directory": "зміну теки. Використай `cd DIR && команда` з явним шляхом без `..`",
    "git_directory": "ціль `git -C`. Укажи теку явно без `..`",
    "command": "обчислене імʼя команди. Назви програму явно",
    "compound": "умовну команду або цикл із можливим записом",
    "indirect": "дію `{}`. Передай буквальну команду або запусти файл сценарію",
    "depth": "вкладений сценарій глибше шести рівнів",
    "transfer": "цілі `{}`. Укажи одне джерело й повний шлях призначення",
    "target": "ціль запису. Укажи буквальний шлях до файла",
    "git": "обчислені аргументи Git. Укажи команду, джерело й повідомлення явно",
    "syntax": "команду або шлях запису. Укажи буквальний шлях",
}


class UnclosedQuote(ValueError):
    """No complete line precedes the unmatched quote."""


class Unsupported(ValueError):
    """The command might run, but the scan cannot establish its effects."""

    def __init__(self, problem, *args):
        super().__init__(PROBLEMS[problem].format(*args))


def uncertain(role, problem, command=""):
    reason = (f"Не вдалося розібрати {problem}. Розділи команду на окремі виклики Bash. "
              "Для запису файла скористайся `Write` або `Edit`.")
    if "commit" in command:
        reason += " Запусти `git commit` окремим викликом Bash після запису."
    return {"decision": "ask" if role == "manager" else "deny", "reason": reason}


class Token(str):
    """Quote and expansion information retained after removing shell quotes."""
    quoted = False
    expands = False
    substitutions: Tuple[str, ...] = ()


class Word:
    def __init__(self, text: str, dynamic: bool = False) -> None:
        self.text = text
        self.dynamic = dynamic


class Heredoc(Token):
    """A here-document delimiter; body stays None when the end of the body is unknown."""
    body: Optional[str] = None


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
        self.shell_mode = None
        self.uncertainty = None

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
    expansions = []
    expands = False

    def finish_word():
        nonlocal word, started, quoted, expands
        previous = result[-1][0].lstrip("0123456789") if result and result[-1][1] else None
        if previous in HEREDOC_OPERATORS:
            token = Heredoc(word)
            pending.append((token, previous == "<<-", not expansions))
        else:
            token = Token(word)
        token.quoted = quoted
        token.expands = expands
        token.substitutions = tuple(expansions)
        result.append((token, False))
        expansions.clear()
        word, started, quoted, expands = "", False, False, False

    while index < len(command):
        char = command[index]
        if char == "$" and quote != "'" and (quote or not command.startswith(("$'", '$"'), index)):
            expands = True
        if (quote != "'" and (command.startswith("$(", index) or char == "`")
                or not quote and command.startswith(("<(", ">("), index)):
            codes = []
            end = substitution(command, index, codes)
            expansions.append(codes[-1])
            word += command[index:end]
            started, index = True, end
            continue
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
        elif char in " \t\n;&|()<>":
            # IO_NUMBER is recognized before quote removal and only against an adjacent < or >.
            descriptor = ""
            if started:
                if char in "<>" and not quoted and re.fullmatch("[0-9]+", word):
                    descriptor = word
                    word, started = "", False
                else:
                    finish_word()
            if char == "\n":
                if not result or result[-1] not in CONTINUATIONS:
                    result.append((";", True))
                index += 1
                if pending:
                    index = read_heredocs(command, index, pending)
                    pending = []
                complete = len(result)
                continue
            if char not in " \t":
                operator = next((op for op in OPERATORS if command.startswith(op, index)), char)
                result.append((descriptor + operator, True))
                index += len(operator) - 1
        else:
            word += char
            started = True
        index += 1
    if quote:
        return unclosed(result, complete)
    if started:
        finish_word()
    if pending:
        raise Unsupported("heredoc")
    return result


def unclosed(result: List[Tuple[str, bool]], complete: int) -> List[Tuple[str, bool]]:
    if not complete:
        raise UnclosedQuote("unclosed quote")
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
    """Attach all bodies before continuing a possibly unfinished pipeline."""
    index, bodies = start, []
    for heredoc, strip_tabs, supported in pending:
        found = heredoc_body(command, index, str(heredoc), not heredoc.quoted, strip_tabs) if supported else None
        if found is None:
            raise Unsupported("heredoc")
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
    """Record a substitution and its nested commands, rejecting ambiguous boundaries."""
    if text[start] == "`":
        code, index = [], start + 1
        while index < len(text) and text[index] != "`":
            if text[index] == "\\" and index + 1 < len(text) and text[index + 1] in "$`\\":
                index += 1
            code.append(text[index])
            index += 1
        if index == len(text):
            raise Unsupported("syntax")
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
    raise Unsupported("syntax")


def script_text(heredoc: Heredoc) -> str:
    """What a shell reads from the body: unquoted bodies lose the backslashes that quote $, ` and \\."""
    return heredoc.body if heredoc.quoted else re.sub(r"\\([$`\\])", r"\1", heredoc.body or "")


def shell_input(args: List[str]) -> Tuple[str, Optional[str]]:
    """Where a shell reads its commands: a -c string, its standard input or a script file."""
    command = stdin = noexec = interactive = False
    index = 0
    while index < len(args):
        arg = args[index]
        index += 1
        if arg in {"--", "-"}:
            break
        if arg in {"--rcfile", "--init-file"}:
            index += 1
            continue
        if arg in {"--noprofile", "--norc", "--posix", "--login", "--restricted", "--verbose", "--debugger"}:
            continue
        if len(arg) < 2 or arg[0] not in "-+":
            index -= 1
            break
        enabled = arg[0] == "-"
        for letter in arg[1:]:
            if letter not in "abcefhiklmnpstuvxBCDEHOPTro":
                raise Unsupported("script")
            command = command or letter == "c"
            stdin = stdin or letter == "s"
            if letter == "i":
                interactive = enabled
            if letter == "n":
                noexec = enabled
            if letter in "oO" and index < len(args):
                if letter == "o" and args[index] == "noexec":
                    noexec = enabled
                index += 1
    if noexec:
        if interactive:
            raise Unsupported("script")
        return "noexec", None
    operands = args[index:]
    if command:
        return "command", operands[0] if operands else None
    if stdin or not operands or operands[0] in {"/dev/stdin", "/dev/fd/0"}:
        return "stdin", None
    if operands[0].startswith("/dev/fd/"):
        raise Unsupported("descriptor")
    return "file", operands[0]


def expand_text(value: str, variables: Dict[str, str]) -> str:
    if isinstance(value, Token) and not value.expands:
        return value
    return VARIABLE.sub(lambda match: variables.get(match[1] or match[2], match[0]), value)


def expand(word: Word, variables: Dict[str, str]) -> Optional[str]:
    value = expand_text(word.text, variables)
    if word.dynamic or not value or "$" in value or "`" in value or value.startswith(("<(", ">(")):
        return None
    if value == "~" or value.startswith("~/"):
        value = variables.get("HOME", str(Path.home())) + value[1:]
    elif value.startswith("~"):
        return None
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


def physical(path: Path) -> Path:
    """Resolve existing links before walking parents, as chdir does."""
    try:
        return path.resolve(strict=".." in path.parts)
    except (OSError, RuntimeError, ValueError) as error:
        raise Unsupported("parent") from error


def change_directory(simple: Simple) -> Path:
    physical_mode = False
    args = simple.args
    if simple.variables.get("CDPATH") or simple.program == "pushd" and args and args[0].startswith(("-", "+")):
        raise Unsupported("directory")
    while args and args[0].startswith("-"):
        option = args.pop(0)
        if option == "--":
            break
        if not re.fullmatch("-[LP]+", option):
            raise Unsupported("directory")
        physical_mode = option[-1] == "P"
    value = expand(Word(args[0]), simple.variables) if args else simple.variables.get("HOME", str(Path.home()))
    if value is None or len(args) > 1 or any(char in value for char in "*?[{"):
        raise Unsupported("directory")
    return physical(resolve(value, simple.cwd)) if physical_mode else logical(value, simple.cwd)


def writes_file(operator: str, word: Word) -> bool:
    operator = operator.lstrip("0123456789")
    return operator in WRITE_REDIRECTS and not (operator == ">&" and (word.text.isdigit() or word.text == "-"))


def strip_wrappers(args: List[str], cwd: Path, variables: Dict[str, str]):
    uncertainty = None
    while args and Path(args[0]).name in WRAPPERS:
        wrapper = Path(args.pop(0)).name
        while args and (args[0].startswith("-") or ASSIGNMENT.match(args[0])):
            value = args.pop(0)
            match = ASSIGNMENT.match(value)
            if match:
                variables[match[1]] = expand_text(match[2], variables)
            elif wrapper == "env" and value.startswith(("-C", "--chdir")):
                directory = value[2:] if value.startswith("-C") else value.partition("=")[2]
                if value in {"--chdir", "-C"} and args:
                    directory = args.pop(0)
                path = resolve(expand(Word(directory), variables), cwd)
                if path is None:
                    raise Unsupported("directory")
                cwd = physical(path)
            elif (value in WRAPPER_VALUES or wrapper == "nice" and value == "-n"
                  or wrapper == "timeout" and value in {"-s", "-k"}) and args:
                args.pop(0)
            elif value not in WRAPPER_FLAGS and value.partition("=")[0] not in WRAPPER_VALUES:
                uncertainty = Unsupported("indirect", wrapper)
        if wrapper == "timeout" and args:
            args.pop(0)
    return args, cwd, uncertainty


def split_segment(segment):
    args, redirects, inputs, expansions = [], [], [], []
    items = iter(segment)
    for text, operator in items:
        if not operator:
            args.append(text)
            expansions.extend(text.substitutions)
            continue
        kind = text.lstrip("0123456789")
        descriptor = text[:-len(kind)]
        target, is_operator = next(items, (None, True))
        if is_operator or kind not in WRITE_REDIRECTS | INPUT_REDIRECTS:
            raise Unsupported("redirect")
        expansions.extend(target.substitutions)
        word = Word(target, bool(target.substitutions))
        if writes_file(kind, word):
            redirects.append((text, word))
        if isinstance(target, Heredoc) and not target.quoted:
            expansions.extend(substitutions(target.body))
        if kind in INPUT_REDIRECTS and not descriptor.strip("0"):
            inputs.append((kind, target))
    return args, redirects, inputs, expansions


def simple_command(args, redirects, cwd, variables, depth):
    local = dict(variables)
    while args and ASSIGNMENT.match(args[0]):
        match = ASSIGNMENT.match(args.pop(0))
        local[match[1]] = expand_text(match[2], local)
    if not args:
        variables.update(local)
    args, directory, uncertainty = strip_wrappers(args, cwd, local)
    argv = []
    for arg in args:
        value = expand_text(arg, variables)
        argv.append(Word(value, bool(arg.substitutions) or (arg.expands and "$" in value)))
    simple = Simple(argv, redirects, directory, depth, local, variables, cwd)
    simple.uncertainty = uncertainty
    return simple


UNKNOWN_INPUT = object()


def read_input(inputs, piped):
    source = piped
    for kind, target in inputs:
        if kind in HEREDOC_OPERATORS:
            source = script_text(target)
            if not target.quoted and re.search(r"(?<!\\)[$`]", target.body):
                source = UNKNOWN_INPUT
        elif kind == "<<<":
            source = UNKNOWN_INPUT if target.substitutions or target.expands else target + "\n"
        elif kind == "<&" or target in {"/dev/stdin", "/dev/fd/0"}:
            raise Unsupported("descriptor")
        else:
            source = None
    return source


def nested(code: str, cwd: Path, variables: Dict[str, str], depth: int) -> List[Simple]:
    try:
        return commands(code, cwd, variables, depth)
    except Unsupported:
        raise
    except ValueError as error:
        raise Unsupported("script") from error


def validate_structure(stream):
    """Allow read-only loops without pretending to know the directory after a branch."""
    start = True
    compound = may_write = False
    for text, operator in stream:
        if operator:
            start = text in CONTROL
            may_write |= text.lstrip("0123456789") in WRITE_REDIRECTS
        elif start:
            keyword = not text.quoted and text in KEYWORDS | {"{", "}"}
            compound |= keyword
            may_write |= not keyword and text not in READ_COMMANDS
            start = keyword and text in {"if", "then", "elif", "else", "do", "while", "until", "!", "{"}
    if compound and may_write:
        raise Unsupported("compound")


def validate_dispatch(simple):
    """Only direct commands and known read-only invocations can be followed through a dispatcher."""
    program, args = simple.program, simple.args
    if any(char in program for char in "$`") or (simple.argv and simple.argv[0].dynamic):
        raise Unsupported("command")
    if program in {"popd", "eval", "source", "."}:
        raise Unsupported("indirect", program)
    if program not in WRITERS | READ_COMMANDS | {"find", "xargs", "cd", "pushd"}:
        if any(os.path.basename(arg) in WRITERS for arg in args):
            raise Unsupported("indirect", program)
    if program == "xargs":
        while args and args[0] in {"-0", "-r", "--null", "--no-run-if-empty"}:
            args.pop(0)
        if not args or args[0] not in READ_COMMANDS:
            raise Unsupported("indirect", program)
    if program == "find":
        for index, arg in enumerate(args):
            if arg == "-delete" or (arg in {"-exec", "-execdir", "-ok", "-okdir"}
                                    and (index + 1 == len(args) or args[index + 1] not in READ_COMMANDS)):
                raise Unsupported("indirect", program)
    if program == "printf" and args[:1] == ["-v"]:
        raise Unsupported("indirect", "printf -v")


def commands(command: str, cwd: Path, variables: Optional[Dict[str, str]] = None, depth: int = 0) -> List[Simple]:
    if depth > 5:
        raise Unsupported("depth")
    variables = dict(os.environ if variables is None else variables)
    result, segment, parents = [], [], []
    stream = tokens(command)
    validate_structure(stream)
    piped = None
    for value, operator in stream + [(";", True)]:
        if not (operator and value in CONTROL):
            segment.append((value, operator))
            continue
        if not segment and (piped is not None or value in PIPES):
            raise Unsupported("pipeline")
        args, redirects, inputs, expansions = split_segment(segment)
        segment = []
        for code in expansions:
            result.extend(nested(code, cwd, variables, depth + 1))
        simple = simple_command(args, redirects, cwd, variables, depth)
        program = simple.program
        if simple.argv or redirects or simple.uncertainty:
            result.append(simple)
        validate_dispatch(simple)
        if program in {"cd", "pushd"}:
            if piped is not None or value in PIPES | {"&", "||"}:
                raise Unsupported("directory")
            cwd = change_directory(simple)
        stdin = read_input(inputs, piped)
        if program in SHELLS:
            mode, script = shell_input(simple.args)
            if mode == "stdin":
                if stdin is UNKNOWN_INPUT:
                    raise Unsupported("pipeline" if piped is not None else "script")
                script = stdin
            elif mode != "noexec" and (not script or any(word.dynamic for word in simple.argv)
                                       or re.match(r"^\s*[$`]", script)):
                raise Unsupported("script")
            simple.shell_mode = "command" if mode == "stdin" and script is not None else mode
            if simple.shell_mode == "command" and script:
                result.extend(nested(script, simple.cwd, simple.variables, depth + 1))
        elif stdin is not None and program not in DATA_READERS | {"", "git", "gh"}:
            interpreter = re.fullmatch(r"(?:python[0-9.]*|node|perl|ruby)", program)
            if inputs or isinstance(stdin, str) or (interpreter and (not simple.args or "-" in simple.args)):
                raise Unsupported("script")
        if value in PIPES:
            forwards = program == "tee" or (program == "cat" and simple.args in ([], ["-"]))
            piped = stdin if forwards and stdin is not None else UNKNOWN_INPUT
        else:
            piped = None
        if value == "(":
            parents.append((cwd, dict(variables)))
        elif value == ")" and parents:
            cwd, variables = parents.pop()
    return result
