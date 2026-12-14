"""Where each role may write: executors and researchers stay in their workdir, the manager in its topic.

Check literal file targets and directory entries separately. Ambiguous shell writes require a simpler
command from an agent or a decision from the person reviewing the manager's command.
"""
from __future__ import annotations

import getopt
import os
import re
from pathlib import Path
from typing import Iterable, List, NamedTuple, Optional
from urllib.parse import unquote, urlsplit

from agent_workflow import paths
from agent_workflow.hooks import shell
from agent_workflow.hooks.shell import OPERAND_TARGETS, TRANSFERS

EVENTS = ("PreToolUse",)
ORDER = 20
KIND = "guard"

FILE_TOOLS = {"Write": "file_path", "Edit": "file_path", "NotebookEdit": "notebook_path"}
DEVICES = {"/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty"}
GIT_GLOBAL_VALUES = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env", "--super-prefix"}
GIT_READS = {
    "log", "show", "diff", "status", "rev-parse", "rev-list", "ls-files", "ls-tree",
    "cat-file", "blame", "grep", "describe", "merge-base", "show-ref", "name-rev",
    "for-each-ref", "check-ref-format", "check-ignore", "count-objects", "help", "version",
}


class PushTarget(NamedTuple):
    path: Path


class EntryTarget(NamedTuple):
    path: Path
    creates_link: bool = False


class UnknownCloneTarget(NamedTuple):
    pass


def handle(event: dict, ctx) -> Optional[dict]:
    if ctx.role is None:
        return None
    tool = event.get("tool_name")
    tool_input = event.get("tool_input") or {}
    cwd = Path(event.get("cwd") or os.getcwd())
    if tool in FILE_TOOLS:
        value = tool_input.get(FILE_TOOLS[tool])
        if not isinstance(value, str) or not value:
            return None
        targets = [shell.resolve(os.path.expanduser(value), cwd)]
    elif tool == "Bash" and isinstance(tool_input.get("command"), str):
        targets = bash_targets(tool_input["command"], cwd)
    else:
        return None
    try:
        answer = verdict(ctx, targets)
    except shell.UnclosedQuote:
        return None
    except shell.Unsupported as error:
        answer = shell.uncertain(ctx.role, error, tool_input.get("command", ""))
    except (OSError, ValueError, RuntimeError):
        answer = shell.uncertain(ctx.role, shell.Unsupported("syntax"), tool_input.get("command", ""))
    if answer and answer["decision"] == "ask" and tool == "Bash":
        answer["reason"] += "\n\nКоманда:\n" + tool_input["command"]
    return answer


def verdict(ctx, targets: Iterable) -> Optional[dict]:
    outside: List[str] = []
    asks: List[str] = []
    pushes: List[str] = []
    uncertainty = None
    for target in targets:
        if isinstance(target, shell.Unsupported):
            uncertainty = target
            continue
        if isinstance(target, UnknownCloneTarget):
            return {"decision": "deny", "reason": (
                "Не вдалося визначити теку git clone й перевірити межу запису. "
                "Укажи буквальний шлях призначення в межах своєї ролі.")}
        push, entry = isinstance(target, PushTarget), isinstance(target, EntryTarget)
        creates_link = entry and target.creates_link
        if push or entry:
            target = target.path
        if target is None:
            uncertainty = shell.Unsupported("target")
            continue
        physical = real(target.parent) / target.name if entry else real(target)
        decision = decide(ctx, target, physical, creates_link)
        shown = str(physical) if target.name == physical.name else f"{target} → {physical}"
        if push and decision:
            pushes.append(shown)
            continue
        if decision == "deny":
            outside.append(shown)
        elif decision == "ask":
            asks.append(shown)
    if pushes:
        return {"decision": "deny", "reason": (
            "Локальний git push поза межею ролі заборонено. Ціль: " + ", ".join(sorted(set(pushes))) +
            ". Використай адресу віддаленого репозиторію замість захищеної локальної копії.")}
    if outside:
        return {"decision": "deny", "reason": deny_text(ctx, outside)}
    if uncertainty:
        raise uncertainty
    if asks:
        topic = ctx.topic_root or "тема не задана"
        return {"decision": "ask", "reason": (
            f"Менеджер хоче записати поза темою ({topic}): {', '.join(sorted(set(asks)))}. "
            "Погодь, лише якщо зміна саме цього місця — твоє прохання.")}
    return None


def decide(ctx, target: Path, physical: Path, creates_link: bool) -> Optional[str]:
    if is_device(target):
        return None
    topic = ctx.topic_root
    # Topic rules come first: a topic inside a temp directory must not turn the whole topic into scratch space.
    named_in_topic = topic is not None and within_literal(target, topic)
    touches_topic = topic is not None and within_resolved(physical, topic)
    if not (named_in_topic or touches_topic) and any(within(target, Path(root), physical) for root in paths.temp_roots()):
        return None
    if ctx.role == "manager":
        if topic is not None and within_resolved(physical, topic / "work"):
            return "deny"
        if not (named_in_topic and touches_topic):
            return "ask"
        return None
    if ctx.workdir is not None and within(target, ctx.workdir, physical):
        return None
    for own in (delivery_file(ctx), executor_state_file(ctx)):
        if own is None or creates_link or not named_in_topic:
            continue
        relative = own.relative_to(topic)
        expected = real(topic) / relative
        # Allow an OS alias above the topic, never a different name inside the topic.
        literal = Path(os.path.abspath(target))
        length = len(relative.parts)
        if (literal.parts[-length:] == relative.parts and len(literal.parts) > length
                and real(literal.parents[length - 1]) == real(topic)
                and physical == expected and real(target) == expected):
            try:
                return "deny" if target.is_symlink() or target.stat().st_nlink > 1 else None
            except FileNotFoundError:
                return None
    return "deny"


def delivery_file(ctx) -> Optional[Path]:
    if ctx.topic_root is not None and ctx.task:
        return ctx.topic_root / "records" / ctx.task / "delivery.md"
    return None


def executor_state_file(ctx) -> Optional[Path]:
    if ctx.role == "executor" and ctx.topic_root is not None and paths.valid_task_id(ctx.task):
        return ctx.topic_root / "records" / "state" / f"{ctx.task}.md"
    return None


def deny_text(ctx, targets: List[str]) -> str:
    shown = ", ".join(sorted(set(targets))[:5])
    if ctx.role == "manager":
        return (f"Менеджер не пише руками в робочі теки виконавців: {shown}. Там працює виконавець за дорученням; "
                "поверни роботу з причиною або дай нове доручення.")
    places = []
    if ctx.workdir:
        places.append(f"робоча тека {ctx.workdir}")
    if ctx.topic_root is not None and ctx.task:
        places.append(f"здача {ctx.topic_root / 'records' / ctx.task / 'delivery.md'}")
    state_file = executor_state_file(ctx)
    if state_file is not None:
        places.append(f"файл стану {state_file}")
    if not places:
        return (f"Запис поза межею ролі: {shown}. Робочу теку й здачу для цієї сесії не задано: писати можна лише в "
                "тимчасові теки.")
    return (f"Запис поза межею ролі: {shown}. Можна писати лише сюди: {'; '.join(places)}; тимчасові теки. "
            "Збережи результат там, а потрібну зміну поза межею назви в здачі.")


def bash_targets(command: str, cwd: Path) -> Iterable:
    for simple in shell.commands(command, cwd):
        if simple.uncertainty:
            yield simple.uncertainty
        yield from file_targets(simple)
        if simple.program == "git":
            yield from git_targets(simple)


def file_targets(simple: shell.Simple) -> Iterable:
    """Files one command writes through redirections and its own operands; None marks a computed target."""
    for operator, word in simple.redirects:
        if shell.writes_file(operator, word):
            value = shell.expand(word, simple.redirect_variables)
            yield shell.resolve(value, simple.redirect_cwd) if literal_target(value) else None
    if simple.program in TRANSFERS:
        yield from transfer_targets(simple)
    for word in command_targets(simple):
        value = shell.expand(word, simple.variables)
        entry = simple.program in {"rm", "rmdir", "unlink"}
        if not literal_target(value, entry):
            yield None
            continue
        path = shell.resolve(value, simple.cwd)
        if entry:
            yield EntryTarget(path)
        else:
            yield path


def literal_target(value, entry=False):
    # A glob in the final component of rm still removes entries from a single known directory.
    if not value or "{" in value:
        return False
    directory = os.path.dirname(value) if entry else value
    return not any(char in directory for char in "*?[")


class GitCommand(NamedTuple):
    prefix: List[str]
    verb: str
    args: List[str]
    cwd: Path
    git_dir: Optional[str]
    roots: List[str]


def git_command(simple: shell.Simple) -> GitCommand:
    """Keep the original path for the boundary and the same -C sequence for every Git check."""
    args, cwd, variables = simple.args, simple.cwd, simple.variables
    git_dir = variables.get("GIT_DIR")
    roots = [variables[key] for key in ("GIT_DIR", "GIT_WORK_TREE") if variables.get(key)]
    index = 0
    while index < len(args) and args[index].startswith("-"):
        flag = args[index]
        index += 1
        if flag in GIT_GLOBAL_VALUES and index < len(args):
            value = args[index]
            index += 1
        elif flag.startswith(("-C", "-c")):
            flag, value = flag[:2], flag[2:]
        else:
            flag, _, value = flag.partition("=")
        if flag == "-C" and value:
            directory = shell.expand(shell.Word(value), variables)
            if not literal_target(directory):
                raise shell.Unsupported("git_directory")
            cwd = cwd / directory
            if ".." in cwd.parts:
                shell.physical(cwd)
            args[index - 1] = directory if args[index - 1] == value else "-C" + directory
        elif flag in {"--git-dir", "--work-tree"}:
            if flag == "--git-dir":
                git_dir = value
            roots.append(value)
        elif flag == "-c" and value.lower().startswith("core.worktree="):
            roots.append(value.split("=", 1)[1])
    verb = args[index] if index < len(args) else ""
    if verb != "clone" and any(word.dynamic for word in simple.argv):
        raise shell.Unsupported("git")
    return GitCommand(args[:index], verb, args[index + 1:], cwd, git_dir, roots)


def git_targets(simple: shell.Simple) -> Iterable:
    git = git_command(simple)
    subcommand, rest, cwd, variables = git.verb, git.args, git.cwd, simple.variables
    if not subcommand:
        return

    def resolve(value):
        return shell.resolve(shell.expand(shell.Word(value), variables), cwd)

    targets = [cwd, *map(resolve, git.roots)]
    if subcommand == "clone":
        expanded = [shell.expand(shell.Word(arg), variables) or arg for arg in rest]
        for value in git_clone_targets(expanded, cwd):
            destination = resolve(value) if value is not None else None
            targets.append(destination if destination is not None else UnknownCloneTarget())
    if subcommand == "worktree" and rest and rest[0] in {"add", "move", "remove"}:
        targets.extend(resolve(arg) for arg in rest[1:] if not arg.startswith("-"))
    yield from git_outputs(subcommand, rest, cwd, variables)
    if not git_readonly(subcommand, rest):
        yield from targets
        if subcommand == "push":
            yield from git_push_targets(rest, cwd, git.git_dir, variables)


def git_outputs(verb, args, cwd, variables):
    """The file names generated under a format-patch output directory are unknown before Git runs."""
    pending = iter(args)
    for arg in pending:
        if arg == "--":
            break
        option, equal, value = arg.partition("=")
        if option == "--output" or (verb == "format-patch" and option == "--output-directory"):
            destination = value if equal else next(pending, "")
        elif verb == "format-patch" and arg.startswith("-o"):
            destination = arg[2:] or next(pending, "")
        else:
            continue
        value = shell.expand(shell.Word(destination), variables)
        yield shell.resolve(value, cwd) if literal_target(value) else None


def git_readonly(subcommand: str, rest: List[str]) -> bool:
    """The reference's read-only forms: they change neither files nor refs."""
    readonly = subcommand in GIT_READS
    if subcommand in {"branch", "tag"}:
        readonly = git_ref_readonly(subcommand, rest)
    elif subcommand == "hash-object":
        readonly = git_hash_readonly(rest)
    elif subcommand == "remote":
        position = 0
        while position < len(rest) and rest[position] in {"-v", "--verbose"}:
            position += 1
        readonly = position == len(rest) or rest[position] in {"show", "get-url"}
    elif subcommand == "stash":
        readonly = bool(rest) and rest[0] in {"list", "show"}
    elif subcommand == "worktree":
        readonly = bool(rest) and rest[0] == "list"
    elif subcommand == "config":
        readonly = git_config_readonly(rest)
    if subcommand == "apply" and rest and all(
        arg in {"--stat", "--numstat", "--summary", "--check"} or not arg.startswith("-") for arg in rest
    ):
        readonly = any(arg in {"--stat", "--numstat", "--summary", "--check"} for arg in rest)
    return readonly


def git_clone_directory(source: str, bare: bool, cwd: Path) -> Optional[str]:
    if any(char in source for char in "$`*?["):
        return None
    try:
        if any((cwd / (source + suffix)).is_file() for suffix in ("", ".bundle")):
            return None
    except OSError:
        return None
    value = source.split("://", 1)[-1]
    host, slash, tail = value.partition("/")
    value = host.rsplit("@", 1)[-1] + slash + tail
    value = value.rstrip("/ \t\r\n\v\f")
    if len(value) > 5 and value.endswith("/.git"):
        value = value[:-5].rstrip("/")
    if "/" not in value and ":" in value:
        value = re.sub(r":[0-9]*$", "", value)
    name = re.split(r"[/:]", value)[-1].removesuffix(".git")
    if not name:
        return None
    # Git normalizes the inferred name before checking whether its directory exists.
    name = re.sub(r"[\x00-\x20]+", " ", name + (".git" if bare else "")).strip(" ")
    return name or None


def git_clone_targets(args: List[str], cwd: Path) -> List[Optional[str]]:
    valued = {"--template", "--origin", "--branch", "--revision", "--upload-pack", "--reference",
              "--reference-if-able", "--separate-git-dir", "--depth", "--shallow-since", "--shallow-exclude",
              "--jobs", "--config", "--server-option", "--filter", "--bundle-uri", "--ref-format",
              "-o", "-b", "-u", "-j", "-c"}
    switches = {"--quiet", "--verbose", "--progress", "--reject-shallow", "--no-checkout", "--bare", "--naked",
                "--mirror", "--local", "--no-hardlinks", "--shared", "--dissociate", "--single-branch", "--tags",
                "--shallow-submodules", "--remote-submodules", "--sparse", "--also-filter-submodules",
                "--ipv4", "--ipv6"}
    optional = {"--recurse-submodules", "--recursive"}
    operands, targets, index, options, bare, mirror = [], [], 0, True, False, False
    while index < len(args):
        arg = args[index]
        if options and arg == "--":
            options = False
        elif options and arg in valued:
            index += 1
            if index >= len(args):
                return targets + [None]
            if arg == "--separate-git-dir":
                targets.append(args[index])
        elif options and arg.startswith("--"):
            name, equals, value = arg.partition("=")
            positive = "--" + name[5:] if name.startswith("--no-") else name
            if name in valued and equals:
                if name == "--separate-git-dir":
                    targets.append(value)
            elif not equals and (name in switches or positive in switches):
                if positive in {"--bare", "--naked"}:
                    bare = not name.startswith("--no-")
                elif positive == "--mirror":
                    mirror = not name.startswith("--no-")
            elif name not in optional and positive not in optional:
                return targets + [None]
        elif options and arg.startswith("-"):
            for position, letter in enumerate(arg[1:], 2):
                if "-" + letter in valued:
                    if position == len(arg):
                        index += 1
                        if index >= len(args):
                            return targets + [None]
                    break
                if letter not in "qvnls46":
                    return targets + [None]
        elif not options or not arg.startswith("-"):
            operands.append(arg)
        index += 1
    if len(operands) == 2:
        targets.append(operands[1])
    else:
        targets.append(git_clone_directory(operands[0], bare or mirror, cwd) if len(operands) == 1 else None)
    return targets


def git_ref_readonly(subcommand: str, args: List[str]) -> bool:
    branch, patterns, index = subcommand == "branch", False, 0
    optional_refs = {"--contains", "--no-contains", "--merged", "--no-merged"} if branch else {
        "--contains", "--points-at",
    }
    required_values = {"--format", "--sort", "--points-at"} if branch else {"--format", "--sort"}
    while index < len(args):
        arg = args[index]
        option, equals, _ = arg.partition("=")
        if arg == "--":
            return patterns or index + 1 == len(args)
        if arg in {"-l", "--list"}:
            patterns = True
        elif branch and re.fullmatch(r"-[arlvi]+", arg):
            patterns = patterns or "l" in arg
        elif not branch and re.fullmatch(r"-l*n[0-9]*", arg):
            patterns = True
        elif option in optional_refs:
            if not branch:
                patterns = True
            if not equals and index + 1 < len(args) and not args[index + 1].startswith("-"):
                index += 1
        elif option in required_values:
            if not equals:
                index += 1
                if index >= len(args):
                    return False
        elif branch and (arg in {"--show-current", "--all", "--remotes", "--verbose", "--no-color"}
                         or option in {"--color", "--column"}):
            pass
        elif arg.startswith("-") or not patterns:
            return False
        index += 1
    return True


def git_hash_readonly(args: List[str]) -> bool:
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--":
            break
        if arg in {"-t", "--path"}:
            index += 1
        elif arg.startswith("-") and not arg.startswith("--"):
            for option in arg[1:]:
                if option == "w":
                    return False
                if option == "t":
                    break
        index += 1
    return True


def git_config_readonly(args: List[str]) -> bool:
    if args[:1] == ["get"]:
        args = ["--get", *args[1:]]
    actions = {"--get", "--get-all", "--get-regexp", "--list", "-l"}
    switches = {"--global", "--system", "--local", "--worktree", "--show-origin", "--show-scope",
                "--includes", "--no-includes", "--null", "-z", "--name-only", "--fixed-value",
                "--bool", "--int", "--bool-or-int", "--path", "--expiry-date"}
    values = {"--file", "-f", "--blob", "-b", "--type", "-t", "--default"}
    action, operands, show_origin, index = None, [], False, 0
    while index < len(args):
        arg = args[index]
        option, equals, _ = arg.partition("=")
        if arg == "--":
            operands.extend(args[index + 1:])
            break
        if arg in actions:
            if action is not None:
                return False
            action = arg
        elif arg in switches:
            show_origin = show_origin or arg == "--show-origin"
        elif option in values:
            if not equals:
                index += 1
                if index >= len(args):
                    return False
        elif arg.startswith(("-f", "-b", "-t")) and not arg.startswith("--"):
            pass
        elif arg.startswith("-"):
            return False
        else:
            operands.append(arg)
        index += 1
    if action in {"--list", "-l"}:
        return not operands
    if action is not None:
        return 1 <= len(operands) <= 2
    return show_origin and (not operands or (len(operands) == 1 and "." in operands[0]))


TRANSFER_OPTIONS = {
    "cp": ("adfHilLnPpRrsuvx", "archive force interactive link symbolic-link dereference no-dereference "
           "recursive remove-destination preserve no-clobber verbose"),
    "mv": ("finuv", "force interactive no-clobber verbose"),
    "install": ("cCdDg:m:o:psv", "compare directory group= mode= owner= preserve-timestamps strip verbose"),
    "ln": ("dfiLnPrsv", "force interactive logical no-dereference physical relative symbolic verbose"),
}


def transfer_targets(simple: shell.Simple) -> Iterable:
    """Resolve the final directory entry for every source, including -t and implicit directories."""
    program = simple.program
    short, long = TRANSFER_OPTIONS[program]
    try:
        options, operands = getopt.gnu_getopt(simple.args, short + "t:T",
                                             long.split() + ["target-directory=", "no-target-directory"])
    except getopt.GetoptError as error:
        raise shell.Unsupported("transfer", program) from error
    flags = {flag for flag, _ in options}
    directories = [arg for flag, arg in options if flag in {"-t", "--target-directory"}]
    exact = bool(flags & {"-T", "--no-target-directory"})

    def path(arg):
        value = shell.expand(shell.Word(arg), simple.variables)
        if not literal_target(value):
            raise shell.Unsupported("transfer", program)
        return shell.resolve(value, simple.cwd)

    if program == "install" and flags & {"-d", "--directory"}:
        yield from map(path, operands)
        return
    if program == "ln" and len(operands) == 1 and not directories:
        directories = ["."]
    if len(directories) > 1 or (directories and exact) or not operands:
        raise shell.Unsupported("transfer", program)
    destination = path(directories[0] if directories else operands.pop())
    if not operands:
        raise shell.Unsupported("transfer", program)
    directory = bool(directories) or (not exact and destination.is_dir())
    if program == "ln" and flags & {"-n", "--no-dereference"} and destination.is_symlink():
        directory = False
    if not directory and len(operands) > 1:
        raise shell.Unsupported("transfer", program)
    for operand in operands:
        source = path(operand)
        if directory and operand.rstrip("/").split("/")[-1] in {"", ".", ".."}:
            raise shell.Unsupported("transfer", program)
        target = destination / source.name if directory else destination
        link = program == "ln"
        replace = program in {"mv", "ln", "install"}
        if program == "mv":
            yield EntryTarget(source)
            link = source.is_symlink() or (source.is_file() and source.stat().st_nlink > 1)
        if program == "cp":
            link = bool(flags & {"-l", "-s", "--link", "--symbolic-link"})
            if source.is_symlink() and flags & {"-a", "-d", "-P", "-r", "-R", "--archive", "--no-dereference",
                                                "--recursive"}:
                link = True
            replace = "--remove-destination" in flags
        yield EntryTarget(target, link) if replace or link else target


def command_targets(simple: shell.Simple) -> List[shell.Word]:
    program, args = simple.program, simple.args
    operands = [arg for arg in args if not arg.startswith("-")]
    targets = []
    if program in OPERAND_TARGETS:
        targets = operands
    elif program in {"sed", "perl"} and any(
        arg.startswith("--in-place") or (arg.startswith("-") and not arg.startswith("--") and "i" in arg)
        for arg in args
    ):
        script_given, index = False, 0
        while index < len(args):
            arg = args[index]
            if arg in {"-e", "--expression", "-f", "--file"} or (
                program == "perl" and arg.startswith("-") and "e" in arg and arg.endswith("e")
            ):
                script_given = True
                index += 2
                continue
            if arg.startswith(("--expression=", "--file=", "-e", "-f")):
                script_given = True
            elif not arg.startswith("-"):
                if not script_given and program == "sed":
                    script_given = True
                else:
                    targets.append(arg)
            index += 1
    elif program == "dd":
        targets = [arg[3:] for arg in args if arg.startswith("of=")]
    elif program == "patch":
        targets = [str(simple.cwd)]
        for index, arg in enumerate(args[:-1]):
            if arg in {"-d", "--directory"}:
                targets = [args[index + 1]]
    if program in {"chmod", "chown", "chgrp"}:
        targets = targets[1:]
    return [shell.Word(value) for value in targets]


def is_device(target: Path) -> bool:
    text = str(target)
    return text in DEVICES or text.startswith("/dev/fd/")


def within(target: Path, root: Path, physical: Optional[Path] = None) -> bool:
    """Both the literal path and its symlink destination must stay within the boundary."""
    return within_resolved(physical or real(target), root) and within_literal(target, root)


def within_literal(target: Path, root: Path) -> bool:
    literal_target, literal_root = Path(os.path.abspath(target)), Path(os.path.abspath(root))
    if literal_target == literal_root or literal_root in literal_target.parents:
        return True
    # Resolve aliases above the boundary without erasing links inside it.
    parent_root = real(literal_root.parent)
    for parent in literal_target.parents:
        if real(parent) == parent_root:
            relative = literal_target.relative_to(parent)
            return bool(relative.parts and relative.parts[0] == literal_root.name)
    return False


def within_resolved(target: Path, root: Path) -> bool:
    root = real(root)
    return target == root or root in target.parents


def real(path: Path) -> Path:
    if ".." in path.parts:
        for parent in path.parents:
            if parent.name == ".." and parent.parent.is_symlink():
                shell.physical(parent)
    return Path(os.path.realpath(path))


def push_path(value, cwd, variables):
    return shell.resolve(shell.expand(shell.Word(value), variables), cwd)


def config_value(text):
    result, quoted, index, keep = [], False, 0, 0
    escapes = {"n": "\n", "t": "\t", "b": "\b", '"': '"', "\\": "\\"}
    text = text.lstrip()
    while index < len(text):
        char = text[index]
        if char == '"':
            quoted = not quoted
        elif char in "#;" and not quoted:
            break
        elif char == "\\":
            index += 1
            if index >= len(text) or text[index] not in escapes:
                raise ValueError("invalid config escape")
            result.append(escapes[text[index]])
            keep = len(result)
        else:
            result.append(char)
            if quoted or not char.isspace():
                keep = len(result)
        index += 1
    if quoted:
        raise ValueError("unclosed config quote")
    return "".join(result[:keep])


def config_entries(path):
    entries, section, subsection, continued = [], None, None, ""
    for physical in path.read_text(encoding="utf-8-sig").splitlines():
        line = continued + physical
        quoted, escaped = False, False
        for char in line:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quoted = not quoted
            elif char in "#;" and not quoted:
                break
        if escaped:
            continued = line[:-1]
            continue
        continued = ""
        line = line.strip()
        if not line or line.startswith(("#", ";")):
            continue
        header = re.fullmatch(r'\[([\w-]+)(?:\.([^\]\s]+)|\s+"((?:[^"\\]|\\.)*)")?\]\s*(?:[#;].*)?', line)
        if header:
            section = header[1].lower()
            subsection = header[2].lower() if header[2] is not None else (
                config_value('"' + header[3] + '"') if header[3] is not None else None)
            continue
        entry = re.fullmatch(r'([A-Za-z][A-Za-z0-9-]*)\s*(?:=\s*(.*))?', line)
        if section is None or entry is None:
            raise ValueError("invalid config line")
        entries.append((section, subsection, entry[1].lower(),
                        config_value(entry[2]) if entry[2] is not None else "true"))
    if continued:
        raise ValueError("unfinished config continuation")
    return entries


def config_values(entries, section, subsection, key):
    return [value for group, name, option, value in entries
            if (group, name, option) == (section, subsection, key.lower())]


def git_directory(cwd, explicit, variables):
    if explicit:
        directory = push_path(explicit, cwd, variables)
        if directory is None:
            raise ValueError("computed git directory")
        root = directory.parent if directory.name == ".git" else cwd
    else:
        root = cwd
        for candidate in (cwd, *cwd.parents):
            if (candidate / ".git").exists():
                root, directory = candidate, candidate / ".git"
                break
            if (candidate / "HEAD").is_file() and (candidate / "config").is_file():
                root, directory = candidate, candidate
                break
        else:
            directory = cwd / ".git"
    for _ in range(8):
        if not directory.is_file():
            return directory, root
        pointer = directory.read_text(encoding="utf-8").strip()
        if not pointer.startswith("gitdir:"):
            raise ValueError("invalid gitdir pointer")
        directory = push_path(pointer[7:].strip(), directory.parent, {})
        if directory is None:
            raise ValueError("invalid gitdir path")
    raise ValueError("recursive gitdir pointer")


def rewrite_url(address, entries, key):
    matches = [(prefix, base) for section, base, option, prefix in entries
               if section == "url" and base is not None and option == key and address.startswith(prefix)]
    if not matches:
        return address, False
    prefix, base = max(matches, key=lambda item: len(item[0]))
    return base + address[len(prefix):], True


def push_addresses(addresses, entries, explicit_pushurl=False):
    if not explicit_pushurl:
        rewritten = [rewrite_url(address, entries, "pushinsteadof") for address in addresses]
        push_urls = [address for address, matched in rewritten if matched]
        if push_urls:
            # Git does not apply insteadOf again to pushInsteadOf results.
            return push_urls
    return [rewrite_url(address, entries, "insteadof")[0] for address in addresses]


def git_push_targets(args, cwd, explicit, variables):
    cwd = shell.physical(cwd)
    repository, operands, index, options = None, [], 0, True
    while index < len(args):
        arg = args[index]
        if options and arg == "--":
            options = False
        elif options and arg.startswith("--repo="):
            repository = arg.split("=", 1)[1]
        elif options and arg in {"--repo", "--receive-pack", "--exec", "-o", "--push-option"}:
            index += 1
            if index < len(args) and arg == "--repo":
                repository = args[index]
        elif not options or not arg.startswith("-"):
            operands.append(arg)
        index += 1
    if repository is None and operands:
        repository = operands[0]
    entries, root, directory = [], cwd, None
    config = cwd / ".git/config"
    try:
        directory, root = git_directory(cwd, explicit, variables)
        config = directory / "config"
        if (directory / "commondir").is_file():
            common = push_path((directory / "commondir").read_text(encoding="utf-8").strip(), directory, {})
            if common is None:
                raise ValueError("invalid common directory")
            config = common / "config"
        entries = config_entries(config)
    except (OSError, ValueError, RuntimeError) as error:
        pass
    remotes = list(dict.fromkeys(name for section, name, _, _ in entries if section == "remote" and name))
    if repository is None:
        branch = None
        try:
            head = (directory / "HEAD").read_text(encoding="utf-8").strip() if directory else ""
            if head.startswith("ref: refs/heads/"):
                branch = head[16:]
        except OSError:
            pass
        choices = (config_values(entries, "branch", branch, "pushRemote") or
                   config_values(entries, "remote", None, "pushDefault") or
                   config_values(entries, "branch", branch, "remote"))
        repository = choices[-1] if choices else (remotes[0] if len(remotes) == 1 else "origin")
    named = repository in remotes
    pushurl = config_values(entries, "remote", repository, "pushurl") if named else []
    addresses = (pushurl or config_values(entries, "remote", repository, "url") or [repository]) if named else [repository]
    for address in push_addresses(addresses, entries, bool(pushurl)):
        if address.startswith("file://"):
            address = unquote(urlsplit(address).path)
        elif re.match(r"^[^/]*:", address):
            continue
        if not address:
            continue
        if address == "~" or address.startswith("~/"):
            address = str(Path.home()) + address[1:]
        target = Path(address)
        yield PushTarget(target if target.is_absolute() else root / target)
