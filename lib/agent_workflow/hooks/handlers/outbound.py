"""Check Git attribution and require consent for recognized GitHub text forms.

Other clients, publication commands and generated commands pass through. An
unknown scope cannot exempt recognized text. This is not process or network isolation.
"""
from __future__ import annotations

import getopt
import json
import os
import re
import shlex
import subprocess
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from agent_workflow.hooks import shell
from agent_workflow.hooks.handlers.write_scope import (
    EntryTarget, file_targets, git_command, git_outputs, git_readonly, real,
)

EVENTS = ("PreToolUse",)
ORDER = 10
KIND = "guard"
BODY_LIMIT = 7000
QUESTION_LIMIT = 20000
WRAPPERS = {"timeout", "env", "command", "builtin", "nice", "nohup", "stdbuf", "time"}
ASSIGNMENT = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.S)
Action = Tuple[str, str, str, List[str]]


class UnshownBody(ValueError):
    """The reference refuses text that cannot be reviewed from a separate file."""


def handle(event: dict, ctx) -> Optional[dict]:
    if ctx.role is None or event.get("tool_name") != "Bash":
        return None
    command = (event.get("tool_input") or {}).get("command")
    if not isinstance(command, str) or not command.strip():
        return None
    cwd = Path(event.get("cwd") or os.getcwd())
    refusal = attribution_refusal(command, cwd, ctx.config)
    if refusal:
        return {"decision": "deny", "reason": refusal}
    try:
        found = find(command, cwd, ctx.config.get("own_repos", []))
    except UnshownBody as error:
        return consent_refusal(str(error))
    if not found:
        return None
    what = "; ".join(sorted({description for description, _, _, _ in found}))
    if ctx.role != "manager":
        return {"decision": "deny", "reason": (
            f"Текст на GitHub відхилено ({what}): публікацію робить лише менеджер, і лише зі згоди людини. "
            "Збережи результат у своїй робочій теці й назви цю дію в здачі — менеджер покаже її людині.")}
    text = (f"Текст на GitHub: {what}. Погодь, лише якщо нижче саме та дія, адресат і текст, які ти дозволяєш.\n\n"
            f"Команда:\n{command.strip()}")
    for description, repo, scope, bodies in found:
        text += f"\n\nДія: {description}\nАдресат: {repo}\n{scope}\n"
        for body in bodies:
            text += f"\n{body}"
    if len(text) > QUESTION_LIMIT:
        return consent_refusal("Питання з повною командою й усіма текстами перевищує 20 000 знаків.")
    return {"decision": "ask", "reason": text}


CO_AUTHOR = re.compile(r"^[ \t]*co-authored-by[ \t]*:", re.I | re.M)
CO_AUTHOR_TRAILER = re.compile(r"^[ \t]*co-authored-by[ \t]*[:=]", re.I)
IDENTITY = re.compile(r"([^<>\r\n]+) <([^<>\s]+)>")
COMMIT_SHORT_VALUES = dict(m="--message", F="--file", C="--reuse-message", c="--reedit-message",
                           t="--template", U="--unified")
COMMIT_FILE_OPTIONS = {"--file", "--template"}
COMMIT_REUSE_OPTIONS = {"--reuse-message", "--reedit-message"}
COMMIT_VALUE_OPTIONS = COMMIT_FILE_OPTIONS | COMMIT_REUSE_OPTIONS | {
    "--message", "--trailer", "--author", "--date", "--cleanup", "--fixup", "--squash",
    "--unified", "--inter-hunk-context", "--pathspec-from-file",
}
# Git accepts any unambiguous prefix of these (git 2.56 `git commit -h`), so `--mess=` is `--message=`.
COMMIT_LONG_OPTIONS = (
    "--ahead-behind --all --allow-empty --allow-empty-message --amend --author --branch --cleanup --date "
    "--dry-run --edit --file --fixup --gpg-sign --include --inter-hunk-context --interactive --long --message "
    "--no-post-rewrite --no-verify --null --only --patch --pathspec-file-nul --pathspec-from-file --porcelain "
    "--post-rewrite --quiet --reedit-message --reset-author --reuse-message --short --signoff --squash "
    "--status --template --trailer --unified --untracked-files --verbose --verify"
).split()
PUSH_FLAGS = ("all atomic branches delete dry-run follow-tags force force-if-includes force-with-lease "
              "ipv4 ipv6 mirror porcelain progress prune quiet set-upstream signed tags thin verbose verify").split()
PUSH_VALUE_OPTIONS = ["repo=", "exec=", "receive-pack=", "push-option=", "recurse-submodules="]
PUSH_CONFIG_PATTERN = (r"^(branch\..*\.(remote|pushremote)|remote\.(pushdefault|.*\.(push|mirror))|"
                       r"push\.(default|recursesubmodules)|submodule\.recurse|remotes\..*)$")
PUSH_UNKNOWN = ("Не вдалося визначити, які коміти надішле `git push`, і звірити `commit_author`. "
                "Запусти пуш окремим викликом Bash із явним джерелом, наприклад `git push origin HEAD`.")
MESSAGE_REWRITTEN = ("Файл повідомлення `{}` може змінитися в цьому виклику. Щоб перевірити `Co-Authored-By` "
                     "у готовому файлі, запусти `git commit` окремим викликом Bash після запису.")


def commit_long_option(flag):
    if flag in COMMIT_LONG_OPTIONS:
        return flag
    matches = [option for option in COMMIT_LONG_OPTIONS if option.startswith(flag)]
    return matches[0] if len(matches) == 1 else flag


def commit_message_options(args):
    pending = iter(args)
    for arg in pending:
        if arg == "--":
            return
        if arg.startswith("--"):
            flag, equals, value = arg.partition("=")
            flag = commit_long_option(flag)
            if flag in COMMIT_VALUE_OPTIONS:
                yield flag, value if equals else next(pending, "")
        elif arg.startswith("-"):
            for position, short in enumerate(arg[1:], 2):
                if short in "Su":
                    break  # Optional short arguments consume the rest of the word.
                if short in COMMIT_SHORT_VALUES:
                    yield COMMIT_SHORT_VALUES[short], arg[position:] or next(pending, "")
                    break


def git_read(simple, prefix, args, empty_ok=False):
    environment = dict(os.environ)
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_NAMESPACE", "GIT_CONFIG_COUNT",
                "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM",
                "GIT_CEILING_DIRECTORIES", "GIT_DISCOVERY_ACROSS_FILESYSTEM"):
        if key in simple.variables:
            environment[key] = simple.variables[key]
    for key, value in simple.variables.items():
        if key.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")):
            environment[key] = value
    environment.update(GIT_NO_LAZY_FETCH="1", GIT_NO_REPLACE_OBJECTS="1", GIT_OPTIONAL_LOCKS="0")
    result = subprocess.run(["git", *prefix, "--no-pager", *args], cwd=simple.cwd,
                            env=environment, stdin=subprocess.DEVNULL, capture_output=True,
                            encoding="utf-8", timeout=3)
    if result.returncode and not (empty_ok and result.returncode == 1 and not result.stderr):
        raise ValueError("Git could not resolve the local repository or revisions")
    return result.stdout


def commit_has_co_author(simple, prefix, args, cwd):
    has_message = False
    show_message = ["show", "-s", "--no-show-signature", "--no-notes", "--encoding=UTF-8", "--format=%B"]
    for flag, value in commit_message_options(args):
        if flag == "--trailer" and (CO_AUTHOR_TRAILER.match(value) or CO_AUTHOR.search(value)):
            return True
        if flag in COMMIT_FILE_OPTIONS:
            path = cwd / value
            if value in {"", "-"} or not path.is_file():
                raise ValueError("Commit message file is unavailable")
            value = path.read_bytes().decode("utf-8", errors="replace")
        elif flag in COMMIT_REUSE_OPTIONS:
            value = git_read(simple, prefix, [*show_message, "--end-of-options", value, "--"])
        elif flag != "--message":
            continue
        has_message = True
        if CO_AUTHOR.search(value):
            return True
    if not has_message and "--amend" in args and "--no-edit" in args:
        return bool(CO_AUTHOR.search(git_read(simple, prefix, [*show_message, "HEAD", "--"])))
    return False


def push_revisions(simple, prefix, args):
    # Neither a dry run nor a remote query is needed to inspect the local source refs.
    if args in (["-h"], ["--help"]):
        return []
    args = [arg.split("=", 1)[0] if arg.startswith(("--signed=", "--force-with-lease=")) else arg for arg in args]
    options, operands = getopt.gnu_getopt(args, "46dfnqo:uv", [
        *PUSH_FLAGS, *PUSH_VALUE_OPTIONS, "no-recurse-submodules", *["no-" + flag for flag in PUSH_FLAGS],
    ])
    flags = {}
    for flag, value in options:
        name = {"-d": "delete", "--branches": "all", "--no-branches": "no-all"}.get(flag, flag.lstrip("-"))
        if name.startswith("no-"):
            flags[name[3:]] = False
        else:
            flags[name] = value or True
    if flags.get("delete"):
        return []
    if any("$" in option or "`" in option for option in prefix):
        raise ValueError("Unresolved Git options")

    config = {}
    raw_config = git_read(simple, prefix, ["config", "--null", "--get-regexp", PUSH_CONFIG_PATTERN], empty_ok=True)
    for entry in raw_config.split("\0")[:-1]:
        key, separator, value = entry.partition("\n")
        config.setdefault(key, []).append(value if separator else "true")

    def get(key, default=""):
        return config.get(key, [default])[-1]

    remote = operands[0] if operands else flags.get("repo")
    specs = operands[1:]
    if not remote:
        head = git_read(simple, prefix, ["symbolic-ref", "--quiet", "HEAD"], empty_ok=True)
        branch = head.rstrip("\n").removeprefix("refs/heads/")
        remote = get(f"branch.{branch}.pushremote") or get("remote.pushdefault") or get(f"branch.{branch}.remote")
        if not remote:
            remotes = git_read(simple, prefix, ["remote"]).splitlines()
            remote = remotes[0] if len(remotes) == 1 else "origin"
    if "$" in remote or "`" in remote:
        raise ValueError("Unresolved remote")
    mirror = get(f"remote.{remote}.mirror", "false").lower()
    recurse = flags.get("recurse-submodules", get("push.recursesubmodules") or (
        "on-demand" if get("submodule.recurse").lower() in {"true", "yes", "on", "1"} else "no"))
    if (flags.get("mirror") or mirror not in {"false", "no", "off", "0", ""}
            or recurse not in (False, "no", "check") or f"remotes.{remote.lower()}" in config):
        raise ValueError("Push sources are not local to the selected repository")

    sources = [flag for key, flag in (("all", "--branches"), ("tags", "--tags")) if flags.get(key)]
    if not specs and not sources:
        specs = config.get(f"remote.{remote}.push", [])
        if not specs:
            if get("push.default", "simple") in {"simple", "current", "upstream", "tracking"}:
                specs = ["HEAD"]
            else:
                raise ValueError("Push does not select a single default branch")
    for spec in specs:
        if spec in {":", "+:"} or spec.startswith("^"):
            raise ValueError("Push selects a set of matching branches")
        source = spec.lstrip("+").partition(":")[0]
        if source:
            if source.startswith("-") or ".." in source or re.search(r"[$`*?\[\s]", source):
                raise ValueError("Unresolved push source")
            sources.append(source)
    return sources


def push_author_refusal(simple, prefix, args, expected):
    identity = IDENTITY.fullmatch(expected)
    if not identity:
        return "Не вдалося звірити автора й комітера. Людина задає `commit_author` у форматі `Імʼя <пошта>`."
    sources = push_revisions(simple, prefix, args)
    if not sources:
        return None
    rows = git_read(simple, prefix, ["log", "-z", "--no-show-signature", "--no-notes", "--encoding=UTF-8",
                                    "--format=%H%x00%an <%ae>%x00%cn <%ce>", *sources, "--not", "--remotes", "--"])
    fields = rows.rstrip("\0").split("\0") if rows else []
    if len(fields) % 3:
        raise ValueError("Unexpected Git log record")
    for sha, author, committer in zip(fields[::3], fields[1::3], fields[2::3]):
        if author != expected or committer != expected:
            name, email = map(shlex.quote, identity.groups())
            amend = (f"GIT_COMMITTER_NAME={name} GIT_COMMITTER_EMAIL={email} "
                     f"git commit --amend --no-edit --author={shlex.quote(expected)}")
            return (f"Пуш відхилено. Автор або комітер коміту `{sha[:12]}` не збігається з `commit_author`. "
                    f"Для останнього коміту гілки в теці репозиторію: `{amend}`. "
                    "Для давнішого коміту виправ атрибуцію в історії гілки. "
                    "`--amend -m` замінює повідомлення й стирає трейлер. Збережи `Assisted-by`.")
    return None


def may_change_message(commands, commit, path):
    """Pipelines can run concurrently. Check the whole invocation, including the commit's redirections."""
    try:
        message = real(path)
        for simple in commands:
            if simple.uncertainty:
                return True
            program = simple.program
            targets = list(file_targets(simple))
            if program == "git":
                git = git_command(simple)
                if simple is not commit and not git_readonly(git.verb, git.args):
                    return True
                targets.extend(git_outputs(git.verb, git.args, git.cwd, simple.variables))
            elif program in shell.SHELLS:
                if simple.shell_mode not in {"command", "noexec"}:
                    return True
            elif program == "cp" and any(arg in {"--archive", "--recursive"} or re.match(r"^-[^-]*[arR]", arg)
                                         for arg in simple.args):
                return True
            elif program not in shell.READ_COMMANDS | shell.OPERAND_TARGETS | shell.TRANSFERS | {"cd", "pushd", "dd"}:
                return True
            for target in targets:
                if isinstance(target, EntryTarget):
                    target = target.path
                if target is None or any(char in str(target) for char in "*?[{"):
                    return True
                resolved = real(target)
                if resolved == message or resolved in message.parents or resolved.is_dir():
                    return True
                if path.exists() and target.exists() and path.samefile(target):
                    return True
    except (OSError, ValueError, RuntimeError):
        return True
    return False


def attribution_refusal(command, cwd, config):
    expected = config["commit_author"]
    check_message = not config["allow_co_authored_by"]
    if not (expected or check_message):
        return None
    try:
        commands = shell.commands(command, cwd)
        invocations = [(simple, git_command(simple)) for simple in commands if simple.program == "git"]
    except (ValueError, OSError, RuntimeError):
        # The write guard owns the role-specific response for unsupported shell syntax.
        return None
    changed_repository = False
    for simple, git in invocations:
        prefix, verb, args, message_cwd = git.prefix, git.verb, git.args, git.cwd
        if verb == "commit" and check_message:
            for flag, value in commit_message_options(args):
                if flag in COMMIT_FILE_OPTIONS and value not in {"", "-"} and \
                        may_change_message(commands, simple, message_cwd / value):
                    return MESSAGE_REWRITTEN.format(value)
            try:
                if commit_has_co_author(simple, prefix, args, message_cwd):
                    return ("Коміт із `Co-Authored-By` відхилено. Прибери цей трейлер. "
                            "Людина може дозволити його параметром `allow_co_authored_by`.")
            except (OSError, ValueError, subprocess.SubprocessError):
                return ("Не вдалося прочитати повідомлення й перевірити `Co-Authored-By`. "
                        "Передай його через `-m` або `-F` із читаним файлом.")
        if verb == "push" and expected:
            if changed_repository:
                return PUSH_UNKNOWN
            try:
                refusal = push_author_refusal(simple, prefix, args, expected)
            except (getopt.GetoptError, OSError, ValueError, subprocess.SubprocessError):
                return PUSH_UNKNOWN
            if refusal:
                return refusal
        if verb and verb not in {"add", "push"} and not git_readonly(verb, args):
            changed_repository = True
    return None


def consent_refusal(reason: str) -> dict:
    return {"decision": "deny", "reason": reason + " Не можна погодити непоказану редакцію. "
            "Збережи текст окремим файлом, покажи людині й погодь надсилання."}


def split_simple(command: str) -> List[List[str]]:
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|()\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    current, result = [], []
    for token in lexer:
        if token and set(token) <= set(";&|()\n"):
            if current:
                result.append(current)
            current = []
        else:
            current.append(token)
    if current:
        result.append(current)
    return result


def statements(command: str) -> List[List[str]]:
    try:
        return split_simple(command)
    except ValueError:
        result = []
        for line in command.splitlines():
            try:
                result.extend(split_simple(line))
            except ValueError:
                continue
        return result


def substitution(command: str, start: int, depth=0):
    if depth > 32:
        raise ValueError("command substitution nesting limit")
    backtick = command[start] == "`"
    first = index = start + (1 if backtick else 2)
    quote, parentheses = "", 1
    while index < len(command):
        char = command[index]
        if char == "\\" and quote != "'":
            index += 2
            continue
        if backtick and char == "`":
            return command[first:index], index + 1
        if quote != "'" and (command.startswith("$(", index) or char == "`"):
            _, index = substitution(command, index, depth + 1)
            continue
        if quote:
            if char == quote:
                quote = ""
        elif char in "'\"":
            quote = char
        elif char == "#" and (index == first or command[index - 1].isspace()):
            end = command.find("\n", index)
            index = len(command) if end < 0 else end
            continue
        elif char == "(":
            parentheses += 1
        elif char == ")":
            parentheses -= 1
            if not parentheses:
                return command[first:index], index + 1
        index += 1
    raise ValueError("unclosed command substitution")


class ShellRedirection(str):
    """A shell operator, distinct from a quoted or expanded argument."""


def scope_tokens(command: str, comments=None):
    result, word, children = [], "", []
    started, literal, quote, index = False, True, "", 0

    def flush():
        if started:
            result.append((word, literal and word in {"{", "}"}, children))

    while index < len(command):
        char = command[index]
        if not quote and command.startswith("((", index):
            raise ValueError("arithmetic command")
        if quote != "'" and (command.startswith("$(", index) or char == "`"):
            if command.startswith("$((", index):
                raise ValueError("arithmetic expansion")
            child, end = substitution(command, index)
            children.append(child)
            word += command[index:end]
            started, index = True, end
            continue
        if quote:
            if char == quote:
                quote = ""
            elif char == "\\" and quote == '"' and index + 1 < len(command) and command[index + 1] in '$`"\\\n':
                index += 1
                if command[index] != "\n":
                    word += command[index]
            else:
                word += char
        elif char in "'\"":
            quote, started, literal = char, True, False
        elif char == "\\" and index + 1 < len(command):
            index += 1
            if command[index] != "\n":
                word += command[index]
                started, literal = True, False
        elif char == "#" and not started:
            end = command.find("\n", index)
            if comments is not None:
                comments.append(command[index:len(command) if end < 0 else end])
            index = len(command) if end < 0 else end
            continue
        elif char in "<>" or command.startswith("&>", index):
            descriptor = word if literal and word.isdigit() else ""
            if not descriptor:
                flush()
            operator = re.match(r"&>>?|<<<|<<-?|<&|<>|<|>>|>&|>\||>", command[index:])[0]
            result.append((ShellRedirection(descriptor + operator), False, []))
            word, children, started, literal = "", [], False, True
            index += len(operator)
            continue
        elif char.isspace() or char in ";&|()":
            flush()
            word, children, started, literal = "", [], False, True
            if char == "\n":
                result.append((";", True, []))
            elif not char.isspace():
                operator = command[index:index + 2]
                if operator not in {"&&", "||", "|&"}:
                    operator = char
                result.append((operator, True, []))
                index += len(operator) - 1
        else:
            word += char
            started = True
        index += 1
    if quote:
        raise ValueError("unclosed quote")
    flush()
    return result


class ShellScope:
    def __init__(self, kind, value, substitutions=()):
        self.kind, self.value, self.substitutions = kind, value, substitutions


class ScopeParser:
    def __init__(self, command, comments=None):
        self.tokens = scope_tokens(command, comments)
        self.index = 0

    def operator(self):
        if self.index < len(self.tokens) and self.tokens[self.index][1]:
            return self.tokens[self.index][0]
        return None

    def sequence(self, closing=None, depth=0):
        if depth > 32:
            raise ValueError("shell scope nesting limit")
        nodes = []
        while self.index < len(self.tokens):
            while self.operator() == ";":
                self.index += 1
            if closing and self.operator() == closing:
                break
            if self.index == len(self.tokens):
                break
            pipeline = [self.unit(depth)]
            while self.operator() in {"|", "|&"}:
                self.index += 1
                while self.operator() == ";":
                    self.index += 1
                pipeline.append(self.unit(depth))
            node = pipeline[0] if len(pipeline) == 1 else ShellScope("pipeline", pipeline)
            operator = self.operator()
            if operator == "&":
                node = ShellScope("copy", [node])
            nodes.append(node)
            if closing and operator == closing:
                break
            if self.index == len(self.tokens):
                break
            if operator not in {";", "&", "&&", "||"}:
                raise ValueError("unknown shell scope")
            self.index += 1
            if operator in {"&&", "||"} and self.index == len(self.tokens):
                raise ValueError("missing command")
        if closing:
            if self.operator() != closing:
                raise ValueError("unclosed shell scope")
            self.index += 1
        return ShellScope("shared", nodes)

    def unit(self, depth):
        operator = self.operator()
        if operator in {"(", "{"}:
            self.index += 1
            node = self.sequence(")" if operator == "(" else "}", depth + 1)
            return ShellScope("copy" if operator == "(" else "shared", [node])
        words, children = [], []
        while self.index < len(self.tokens) and not self.tokens[self.index][1]:
            word, _, substitutions = self.tokens[self.index]
            words.append(word)
            children.extend(substitutions)
            self.index += 1
        if not words:
            raise ValueError("missing command")
        if words[0] in {"if", "then", "elif", "else", "fi", "for", "select", "while", "until",
                        "do", "done", "case", "esac", "function", "[[", "shopt"}:
            raise ValueError("unsupported shell scope")
        return ShellScope("simple", words, children)


def expand(token: str, variables: Dict[str, str]) -> str:
    def substitute(match):
        name = match[1] or match[2]
        return variables.get(name, os.environ.get(name, match[0]))
    return os.path.expanduser(re.sub(r"\$\{(\w+)\}|\$(\w+)", substitute, token))


def command_options(args):
    index, query = 0, False
    while index < len(args):
        flag = args[index]
        if flag == "--":
            return index + 1, query
        if not re.fullmatch(r"-[pvV]+", flag):
            break
        query = query or "v" in flag or "V" in flag
        index += 1
    return index, query


def writer_arguments(args, redirections=None):
    index = 0
    while index < len(args):
        if isinstance(args[index], ShellRedirection):
            if index + 1 == len(args) or isinstance(args[index + 1], ShellRedirection):
                raise ValueError("missing redirection operand")
            if redirections is not None:
                redirections.extend(args[index:index + 2])
            index += 2
        else:
            yield args[index]
            index += 1


def declaration_query(program, args):
    if program not in {"declare", "typeset"}:
        return False
    query = False
    for value in args:
        if value == "--" or not value.startswith(("-", "+")) or value in {"-", "+"}:
            break
        if not value.startswith("-") or not set(value[1:]) <= {"p", "g", "f", "F"}:
            return False
        query = query or "p" in value[1:]
    return query


def computed_variable_write(argv):
    if not argv or argv[0] not in {"printf", "read", "mapfile", "readarray", "declare", "typeset", "local",
                                   "export", "readonly", "unset"}:
        return False
    program, args, index = argv[0], list(writer_arguments(argv[1:])), 0
    if declaration_query(program, args):
        return False

    def computed(name):
        return any(char in name for char in "$`")

    if program == "printf":
        while index < len(args):
            value = args[index]
            if value == "-v" and index + 1 < len(args):
                index += 1
                if computed(args[index]):
                    return True
            elif value.startswith("-v") and len(value) > 2:
                if computed(value[2:]):
                    return True
            else:
                break
            index += 1
        return False
    reference = False
    while index < len(args):
        value = args[index]
        if value == "--":
            index += 1
            break
        if not value.startswith(("-", "+")) or value in {"-", "+"}:
            break
        if program in {"read", "mapfile", "readarray"}:
            valued = "adinNptu" if program == "read" else "nOsuCc"
            for position, flag in enumerate(value[1:], 1):
                if flag not in valued:
                    continue
                argument = value[position + 1:]
                if not argument and index + 1 < len(args):
                    index += 1
                    argument = args[index]
                if program == "read" and flag == "a" and computed(argument):
                    return True
                break
        elif program in {"declare", "typeset", "local"} and "n" in value[1:]:
            reference = value.startswith("-")
        index += 1
    for operand in args[index:]:
        name, separator, value = operand.partition("=")
        if computed(name) or (reference and separator and computed(value)):
            return True
    return False


def repository_syntax(argv, substitutions=()):
    redirections = []
    argv = list(writer_arguments(argv, redirections))
    known, index = set(), 0

    def assignment(position):
        match = ASSIGNMENT.fullmatch(argv[position])
        if match and match[1] == "GH_REPO":
            known.add(position)
        return match is not None

    while index < len(argv) and assignment(index):
        index += 1
    while index < len(argv) and Path(argv[index]).name in WRAPPERS:
        wrapper = Path(argv[index]).name
        if wrapper == "command":
            count, query = command_options(argv[index + 1:])
            if query:
                break
            index += count + 1
            continue
        index += 1
        if wrapper != "env":
            while index < len(argv) and (argv[index].startswith("-") or re.fullmatch(
                    r"(?:\d+(?:\.\d*)?|\.\d+)[smhd]?", argv[index])):
                index += 1
            continue
        options = True
        while index < len(argv):
            value = argv[index]
            if assignment(index):
                index += 1
            elif options and value == "--":
                options, index = False, index + 1
            elif options and value in {"-u", "--unset", "-C", "--chdir"} and index + 1 < len(argv):
                if value in {"-u", "--unset"} and argv[index + 1] == "GH_REPO":
                    known.add(index + 1)
                index += 2
            elif options and value.startswith(("--unset=", "-u")):
                if value in {"--unset=GH_REPO", "-uGH_REPO"}:
                    known.add(index)
                index += 1
            elif options and value.startswith("-"):
                index += 1
            else:
                break
    command = argv[index:]
    if command and command[0] in {"export", "unset", "readonly", "declare", "typeset"}:
        program, options, operands = command[0], True, []
        allowed = {"n", "p", "f"} if program == "export" else {"v", "f"} if program == "unset" else (
            {"x", "r", "g", "p", "f", "F"} if program in {"declare", "typeset"} else {"p", "f"})
        for position in range(index + 1, len(argv)):
            value = argv[position]
            if options and value == "--":
                options = False
            elif options and value.startswith(("-", "+")):
                if not set(value[1:]) <= allowed:
                    operands = []
                    break
            else:
                match = ASSIGNMENT.fullmatch(value)
                if value == "GH_REPO" or (program != "unset" and match and match[1] == "GH_REPO"):
                    operands.append(position)
        known.update(operands)
    def unmodeled(value):
        for child in substitutions:
            value = value.replace("$(" + child + ")", "").replace("`" + child + "`", "")
        # Only these variable references are evaluated by expand().
        return "GH_REPO" in re.sub(r"\$(?:\{GH_REPO\}|GH_REPO\b)", "", value)

    unknown = computed_variable_write(command) or any(
        unmodeled(value) for position, value in enumerate(argv) if position not in known) or any(
        unmodeled(value) for value in redirections)
    return command, unknown


def allexport_changes(args):
    index = 0
    while index < len(args):
        flag = args[index]
        if flag in {"--", "-", "+"} or not flag.startswith(("-", "+")):
            break
        if flag in {"-o", "+o"}:
            if index + 1 < len(args) and not args[index + 1].startswith(("-", "+")):
                index += 1
                if args[index] == "allexport":
                    yield flag == "-o"
        elif not flag.startswith("--") and "a" in flag[1:]:
            yield flag.startswith("-")
        index += 1


class RepositoryEnvironment:
    def __init__(self):
        self.variables = dict(os.environ)
        self.variables.setdefault("GH_REPO", "")
        self.exported = set(os.environ)
        self.uncertain = False
        self.cwd_unknown = False
        self.allexport = False
        self.read_only = set()

    def copy(self):
        child = RepositoryEnvironment()
        child.variables = dict(self.variables)
        child.exported = set(self.exported)
        child.uncertain, child.cwd_unknown = self.uncertain, self.cwd_unknown
        child.allexport, child.read_only = self.allexport, set(self.read_only)
        return child

    def builtin(self, argv: List[str], prefix: Dict[str, str]) -> bool:
        if argv[0] in {"source", ".", "eval"}:
            self.variables = {name: "$" + name for name in self.variables}
            self.variables["GH_REPO"] = "$GH_REPO"
            self.uncertain = True
            self.cwd_unknown = True
            return True
        if argv[0] == "set":
            for enabled in allexport_changes(argv[1:]):
                self.allexport = enabled
            return True
        program = argv[0]
        if program not in {"export", "unset", "readonly", "declare", "typeset"}:
            return False
        if declaration_query(program, argv[1:]):
            return True
        declaration = program in {"declare", "typeset"}
        exports, remove_export, functions, global_scope = program == "export", False, False, False
        read_only, options = program == "readonly", True
        for value in argv[1:]:
            if options and value == "--":
                options = False
                continue
            if options and value.startswith(("-", "+")):
                flags, enable = set(value[1:]), value[0] == "-"
                allowed = {"n", "p", "f"} if program == "export" else {"v", "f"} if program == "unset" else (
                    {"x", "r", "g", "p", "f", "F"} if declaration else {"p", "f"})
                if not flags <= allowed:
                    self.uncertain = True
                    self.variables["GH_REPO"] = "$GH_REPO"
                    return True
                functions = bool(flags & {"f", "F"}) or functions
                if "n" in flags:
                    exports, remove_export = False, True
                if "x" in flags:
                    exports, remove_export = enable, not enable
                if "r" in flags:
                    read_only = enable
                global_scope = global_scope or "g" in flags
                continue
            if functions:
                continue
            match = ASSIGNMENT.fullmatch(value)
            name = match[1] if match else value
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
                self.uncertain = True
                continue
            if program == "unset":
                if name in prefix or name in self.read_only:
                    continue
                self.variables[name] = ""
                self.exported.discard(name)
            else:
                temporary = name in prefix and not global_scope
                persists = temporary and (exports or read_only)
                if temporary and not persists and not match:
                    continue
                assigned = match[2] if match else prefix[name] if persists else None
                if assigned is not None and name not in self.read_only:
                    self.variables[name] = assigned
                if persists or exports or (assigned is not None and self.allexport):
                    self.exported.add(name)
                elif remove_export and not temporary:
                    self.exported.discard(name)
                if read_only:
                    self.read_only.add(name)
            if name == "GH_REPO":
                self.uncertain = False
        return True

    def prepare(self, argv: List[str], cwd: Path, substitutions=()):
        _, unknown = repository_syntax(argv, substitutions)
        argv = list(writer_arguments(argv))
        if unknown:
            self.variables["GH_REPO"], self.uncertain = "$GH_REPO", True
        local, assigned = dict(self.variables), set()
        while argv and ASSIGNMENT.fullmatch(argv[0]):
            name, value = argv.pop(0).split("=", 1)
            local[name] = expand(value, local)
            assigned.add(name)
        if not argv:
            self.variables.update({name: local[name] for name in assigned if name not in self.read_only})
            if self.allexport:
                self.exported.update(assigned)
            if "GH_REPO" in assigned and any(char in local["GH_REPO"] for char in "$`"):
                self.uncertain = True
            return None
        repository = (local["GH_REPO"] if "GH_REPO" in assigned else "$GH_REPO" if self.uncertain else
                      self.variables.get("GH_REPO", "") if "GH_REPO" in self.exported else "")
        # Shell expands arguments before applying a command's temporary environment.
        argv = [expand(arg, self.variables) for arg in argv]
        through_env, origin_known = False, not self.cwd_unknown
        while argv and Path(argv[0]).name in WRAPPERS:
            if Path(argv[0]).name == "command":
                count, query = command_options(argv[1:])
                if query:
                    break
                del argv[:count + 1]
                continue
            wrapper = Path(argv.pop(0)).name
            if wrapper != "env":
                while argv and (argv[0].startswith("-") or re.fullmatch(
                        r"(?:\d+(?:\.\d*)?|\.\d+)[smhd]?", argv[0])):
                    argv.pop(0)
                continue
            through_env, options = True, True
            while argv:
                value = argv[0]
                match = ASSIGNMENT.fullmatch(value)
                if match:
                    argv.pop(0)
                    if match[1] == "GH_REPO":
                        repository = match[2]
                elif options and value == "--":
                    options = False
                    argv.pop(0)
                elif options and value in {"-i", "--ignore-environment"}:
                    repository = ""
                    argv.pop(0)
                elif options and value in {"-u", "--unset", "-C", "--chdir"} and len(argv) > 1:
                    flag, argument = argv.pop(0), argv.pop(0)
                    if flag in {"-C", "--chdir"}:
                        cwd = cwd / argument
                        origin_known = (origin_known or Path(argument).is_absolute()) and not any(
                            char in argument for char in "$`")
                    elif argument == "GH_REPO":
                        repository = ""
                    elif "$" in argument or "`" in argument:
                        repository = "$GH_REPO"
                elif options and value.startswith(("--unset=", "-u")):
                    argv.pop(0)
                    name = value.split("=", 1)[1] if value.startswith("--unset=") else value[2:]
                    if name == "GH_REPO":
                        repository = ""
                    elif "$" in name or "`" in name:
                        repository = "$GH_REPO"
                elif options and value.startswith("-"):
                    argv.pop(0)
                    repository = "$GH_REPO"
                else:
                    break
        if not argv or (not through_env and self.builtin(argv, {name: local[name] for name in assigned})):
            return None
        return argv, cwd, repository, origin_known


def scoped_commands(command, cwd, environment=None, depth=0):
    environment = environment if environment is not None else RepositoryEnvironment()
    try:
        if depth > 32:
            raise ValueError("command substitution nesting limit")
        tree = ScopeParser(command).sequence()
    except ValueError:
        # A flattened fallback can locate a gh action but cannot justify an exemption.
        for argv in statements(command):
            prepared = environment.prepare(argv, cwd)
            if prepared:
                yield (*prepared, False)
        return
    yield from walk_scope(tree, environment, cwd, depth)


def walk_scope(node, environment, cwd, depth):
    if node.kind != "simple":
        for child in node.value:
            if node.kind in {"copy", "pipeline"}:
                yield from walk_scope(child, environment.copy(), cwd, depth)
            else:
                cwd = yield from walk_scope(child, environment, cwd, depth)
        return cwd
    for child in node.substitutions:
        yield from scoped_commands(child, cwd, environment.copy(), depth + 1)
    prepared = environment.prepare(list(node.value), cwd, node.substitutions)
    if prepared:
        argv, command_cwd, _, origin_known = prepared
        if argv[:1] == ["cd"] and len(argv) > 1:
            environment.cwd_unknown = not ((origin_known or Path(argv[1]).is_absolute()) and not any(
                char in argv[1] for char in "$`"))
            return command_cwd / argv[1]
        yield (*prepared, True)
    return cwd


def option(args: List[str], longs, shorts=()) -> Optional[str]:
    for index, arg in enumerate(args):
        for name in longs:
            if arg == name and index + 1 < len(args):
                return args[index + 1]
            if arg.startswith(name + "="):
                return arg.split("=", 1)[1]
        if arg in shorts and index + 1 < len(args):
            return args[index + 1]
        for name in shorts:
            if arg.startswith(name) and len(arg) > len(name):
                return arg[len(name):]
    return None


def gh_write(argv: List[str]):
    if len(argv) < 2:
        return None
    group, action, rest = argv[1], (argv[2] if len(argv) > 2 else ""), argv[3:]
    if group in {"pr", "issue", "release"} and action in {"create", "edit", "comment", "review", "merge"}:
        if group == "release" and action not in {"create", "edit"}:
            return None
        if action == "merge":
            if group != "pr":
                return None
            if option(rest, ("--subject",), ("-t",)) is not None:
                return "gh pr merge", "subject", None
        body, short_body, file_flag = "--body", "-b", "--body-file"
        if group == "release":
            body, short_body, file_flag = "--notes", "-n", "--notes-file"
        path = option(rest, (file_flag,), ("-F",))
        if path is not None:
            return f"gh {group} {action}", "stdin" if path == "-" else "file", path
        if option(rest, (body,), (short_body,)) is not None:
            return f"gh {group} {action}", "inline", None
        return None
    if group != "api":
        return None
    expanded = []
    for arg in argv:
        match = re.match(r"^(--(?:raw-)?field)=(.*)$|^(-[fF])(.+)$", arg, re.S)
        if match:
            expanded.extend((match[1] or match[3], match[2] if match[1] else match[4]))
        else:
            expanded.append(arg)
    argv = expanded
    fields = [(arg, argv[index + 1]) for index, arg in enumerate(argv[:-1])
              if arg in {"-f", "-F", "--field", "--raw-field"}]
    bodies = [(flag, value.split("=", 1)[1]) for flag, value in fields
              if value.split("=", 1)[0] in {"body", "notes"}]
    source_file = option(argv, ("--input",))
    if "graphql" in argv and (bodies or source_file or any(
        "mutation" in value and re.search(r"(?i)body|comment|notes", value) for _, value in fields
    )):
        return "gh api graphql", "graphql", None
    if bodies:
        if len(bodies) > 1:
            return "gh api", "inline", None
        flag, value = bodies[0]
        if flag in {"-F", "--field"} and value.startswith("@"):
            return "gh api", "stdin" if value == "@-" else "file", value[1:]
        return "gh api", "inline", None
    if source_file:
        return "gh api", "json", source_file
    return None


def body_text(kind: str, path: str, cwd: Path) -> List[str]:
    target = Path(path)
    if not target.is_absolute():
        target = cwd / target
    try:
        # A JSON container can contain other fields; only body and notes are reviewed.
        raw = target.read_text(encoding="utf-8")
        if kind == "json":
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError("expected a JSON object")
            texts = [data[key] for key in ("body", "notes") if key in data]
            if any(not isinstance(value, str) for value in texts):
                raise ValueError("body and notes must be strings")
        else:
            texts = [raw]
    except (OSError, ValueError) as error:
        raise UnshownBody(f"Текст із файла {target} прочитати не вдалося ({type(error).__name__}).") from error
    if any(len(text) > BODY_LIMIT for text in texts if text.strip()):
        raise UnshownBody(f"Текст із файла {target} перевищує межу 7 000 знаків.")
    return [f"Текст із файла {target}:\n{text}" for text in texts if text.strip()]


def repo_of(cwd: Path) -> Optional[str]:
    environment = dict(os.environ)
    environment.setdefault("GIT_CEILING_DIRECTORIES", str(Path.home() / "projects"))
    try:
        process = subprocess.run(["git", "-C", str(cwd), "remote", "get-url", "origin"],
                                 capture_output=True, text=True, timeout=10, env=environment)
    except (OSError, subprocess.TimeoutExpired):
        return None
    match = re.search(r"github\.com[:/]([^/]+/[^/]+?)(?:\.git)?$", process.stdout.strip())
    return match[1] if process.returncode == 0 and match else None


def recipient(argv: List[str], cwd: Path, variables=None, origin_known=True) -> Optional[str]:
    repo = option(argv, ("--repo",), ("-R",))
    if argv[1:2] == ["api"]:
        valued = {"-X", "--method", "-f", "-F", "--field", "--raw-field", "-H", "--header", "--input",
                  "-q", "--jq", "-t", "--template", "--hostname", "--cache", "-p", "--preview"}
        index = 2
        while index < len(argv):
            if argv[index] in valued:
                index += 2
                continue
            if not argv[index].startswith("-"):
                match = re.match(r"(?:https://api\.github\.com/)?/?repos/([^/]+/[^/]+)/", argv[index])
                if match:
                    repo = match[1]
                break
            index += 1
    if repo is None:
        override = (variables or {}).get("GH_REPO", os.environ.get("GH_REPO", ""))
        repo = override or (repo_of(cwd) if origin_known else None)
    return canonical_repository(repo)


def canonical_repository(value) -> Optional[str]:
    match = re.fullmatch(r"(?:(?:https?://)?github\.com/)?([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)", value or "", re.I)
    return match[1].lower() if match else None


def repository_safeguard(command: str, own_repos):
    # This bound deliberately does not depend on the shell environment model.
    owned = "GH_REPO" not in os.environ or canonical_repository(os.environ["GH_REPO"]) in own_repos
    unknown, comments = False, []
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|()\n")
    lexer.whitespace_split, lexer.commenters = True, ""

    def inspect(node, depth=0):
        nonlocal owned, unknown
        if depth > 32:
            raise ValueError("command substitution nesting limit")
        if node.kind != "simple":
            for child in node.value:
                inspect(child, depth)
            return
        argv, unmodeled = repository_syntax(node.value, node.substitutions)
        unknown = unknown or unmodeled
        if argv[:1] in (["source"], ["."], ["eval"]):
            owned = False
        if argv[:1] == ["set"]:
            if any(allexport_changes(argv[1:])):
                owned = False
        for child in node.substitutions:
            inspect(ScopeParser(child, comments).sequence(), depth + 1)

    try:
        for token in lexer:
            for match in re.finditer(r"(?<![A-Za-z0-9_])GH_REPO(\[[^\]]*\])?(\+?=)", token):
                if match[1] or match[2] != "=" or canonical_repository(token[match.end():]) not in own_repos:
                    owned = False
        inspect(ScopeParser(command, comments).sequence())
    except ValueError:
        return False, True
    unknown = unknown or any("GH_REPO" in comment for comment in comments)
    return owned and not unknown, unknown


def exemption_candidates_are_owned(command: str, own_repos) -> bool:
    return repository_safeguard(command, own_repos)[0]


def find(command: str, cwd: Path, own_repos=()) -> List[Action]:
    if not re.search(r"(^|[\s;&|(])(\S*/)?gh\s", command):
        return []
    result = []
    exemption, unknown = repository_safeguard(command, own_repos)
    exemption = bool(own_repos) and exemption
    for argv, command_cwd, repository, origin_known, scope_known in scoped_commands(command, cwd):
        if Path(argv[0]).name != "gh":
            continue
        found = gh_write(argv)
        if found is None:
            continue
        what, kind, path = found
        repo = recipient(argv, command_cwd, {"GH_REPO": "$GH_REPO" if unknown else repository},
                         origin_known and not unknown) if scope_known else None
        if repo in own_repos and exemption:
            continue
        if kind in {"inline", "stdin", "graphql", "subject"}:
            raise UnshownBody("Збережи текст окремим файлом; текст у команді, stdin, GraphQL і --subject не підтримуються.")
        texts = body_text(kind, path, command_cwd)
        if texts:
            if repo is None:
                raise UnshownBody("Не вдалося визначити адресата тексту. Укажи його явно: -R власник/репозиторій "
                                  "або --repo власник/репозиторій.")
            scope = publication_scope(argv, repo)
            if scope is None:
                raise UnshownBody("Укажи репозиторій і ціль явно: номер чи гілку PR/issue, тег релізу; "
                                  "для створення PR — --head.")
            result.append((what, repo, scope, texts))
    return result


def publication_scope(argv, repo):
    # Exclude only the body transport; all action and recipient arguments remain bound.
    if repo == "?":
        return None
    args, index = [], 0
    files = {"--body-file", "--notes-file", "--input", "-F"}
    while index < len(argv):
        arg = argv[index]
        if arg in {"--repo", "-R"}:
            index += 2
            continue
        if arg.startswith("--repo=") or (arg.startswith("-R") and len(arg) > 2):
            index += 1
            continue
        if argv[1] != "api" and arg.startswith("-F") and len(arg) > 2:
            index += 1
            continue
        if arg in files and index + 1 < len(argv):
            value = argv[index + 1]
            if argv[1] != "api" or arg == "--input" or value.startswith(("body=@", "notes=@")):
                index += 2
                continue
        if any(arg.startswith(flag + "=") for flag in files if flag.startswith("--")):
            index += 1
            continue
        if argv[1] == "api" and arg in {"--field", "--raw-field", "-f"} and index + 1 < len(argv) \
                and argv[index + 1].startswith(("body=@", "notes=@")):
            index += 2
            continue
        if argv[1] == "api" and re.match(r"^(?:-F|--field=)(?:body|notes)=@", arg):
            index += 1
            continue
        args.append("gh" if index == 0 else arg)
        index += 1
    if args[1] in {"pr", "issue", "release"} and args[2] != "create":
        valued = {"--title", "-t", "--base", "-B", "--head", "-H", "--reviewer", "--assignee",
                  "--label", "--milestone", "--project", "--discussion-category", "--target"}
        positional, index = [], 3
        while index < len(args):
            if args[index] in valued:
                index += 2
                continue
            if not args[index].startswith("-"):
                positional.append(args[index])
            index += 1
        if not positional:
            return None
    if args[1:3] == ["pr", "create"] and option(args, ["--head"], ["-H"]) is None:
        return None
    if any("{branch}" in arg for arg in args):
        return None
    return "Дія й адресат: " + shlex.join(args + ["--repo", repo])
