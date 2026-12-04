"""`agent-workflow` command: finds every module in agent_workflow/commands and dispatches to it.

A command module defines NAME, SUMMARY, configure(parser) and run(args) -> int. A module that does not
import stays out of the list and is reported, so one broken command never hides the rest.
"""
from __future__ import annotations

import argparse
import importlib
import json
import sys
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

LIB = Path(__file__).resolve().parents[1]
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))

COMMANDS_DIR = LIB / "agent_workflow" / "commands"
PROG = "agent-workflow"
EXIT_USAGE = 2
EXIT_ENVIRONMENT = 3
MIN_PYTHON = (3, 9)


def discover(directory: Path = COMMANDS_DIR,
             package: str = "agent_workflow.commands") -> Tuple[Dict[str, object], List[Tuple[str, str]]]:
    commands: Dict[str, object] = {}
    failures: List[Tuple[str, str]] = []
    for path in sorted(directory.glob("*.py")):
        if path.stem.startswith("_"):
            continue
        try:
            module = importlib.import_module(f"{package}.{path.stem}")
        except Exception as error:  # report and keep the other commands working
            failures.append((path.stem, f"{type(error).__name__}: {error}"))
            continue
        name = getattr(module, "NAME", None)
        if not isinstance(name, str) or not callable(getattr(module, "run", None)) \
                or not callable(getattr(module, "configure", None)):
            failures.append((path.stem, "модуль не визначає NAME, configure і run"))
            continue
        commands[name] = module
    return commands, failures


class Formatter(argparse.RawDescriptionHelpFormatter):
    def add_usage(self, usage, actions, groups, prefix=None):  # type: ignore[no-untyped-def]
        return super().add_usage(usage, actions, groups, "використання: " if prefix is None else prefix)


class Parser(argparse.ArgumentParser):
    """Help and usage errors in Ukrainian; usage errors exit with code 2, as the contract defines."""

    def __init__(self, *args, **kwargs) -> None:  # type: ignore[no-untyped-def]
        kwargs["formatter_class"] = Formatter
        super().__init__(*args, **kwargs)
        self._positionals.title = "аргументи"
        self._optionals.title = "параметри"

    def error(self, message: str) -> None:  # type: ignore[override]
        self.print_usage(sys.stderr)
        sys.stderr.write(f"{self.prog}: помилка: {translate(message)}\n")
        sys.exit(EXIT_USAGE)


def translate(message: str) -> str:
    # Order matters: longer phrases go before the bare "argument " they contain.
    replacements = (
        ("the following arguments are required:", "не вказано:"),
        ("unrecognized arguments:", "невідомі аргументи:"),
        ("invalid choice:", "невідоме значення:"),
        ("choose from", "можна:"),
        ("expected one argument", "потрібне значення"),
        ("not allowed with argument", "не можна разом із"),
        ("ignored explicit argument", "значення тут не потрібне:"),
        ("invalid float value:", "потрібне число, а не"),
        ("invalid int value:", "потрібне ціле число, а не"),
        ("ambiguous option:", "неоднозначний параметр:"),
        ("could match", "підходить до"),
        ("argument ", ""),
    )
    for old, new in replacements:
        message = message.replace(old, new)
    return message


def build_parser(commands: Dict[str, object], failures: Sequence[Tuple[str, str]]) -> Parser:
    unavailable = "".join(f"\n  {name}: недоступна — {reason}" for name, reason in failures)
    parser = Parser(
        prog=PROG, add_help=False,
        description="Фреймворк роботи з агентами Claude Code: ролі, доручення й здачі, стан агентів, перевірка "
                    "встановлення.",
        epilog=("Коди виходу: 0 — успіх; 1 — перевірка не пройшла або дію відхилено; 2 — неправильний виклик або "
                "результат невідомий: щось не вдалося перевірити чи прочитати; 3 — бракує середовища: Python, "
                "Claude Code, плагіна чи теми."
                + (f"\n\nНедоступні команди:{unavailable}" if unavailable else "")),
    )
    parser.add_argument("-h", "--help", action="help", help="показати довідку й вийти")
    parser.add_argument("--version", action="version", version=version_text(), help="показати версію й теку плагіна")
    sub = parser.add_subparsers(dest="command", title="команди", metavar="<команда>", parser_class=Parser)
    for name in sorted(commands):
        module = commands[name]
        summary = getattr(module, "SUMMARY", "")
        child = sub.add_parser(name, help=summary, description=summary, add_help=False)
        child.add_argument("-h", "--help", action="help", help="показати довідку й вийти")
        module.configure(child)
    return parser


def version_text() -> str:
    root = LIB.parent
    try:
        version = json.loads((root / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8")).get("version")
    except (OSError, ValueError):
        return f"agent-workflow, версія невідома ({root})"
    return f"agent-workflow {version} ({root})"


def main(argv: Optional[Sequence[str]] = None) -> int:
    if sys.platform == "win32":
        sys.stderr.write(
            f"{PROG}: повний набір працює на Linux і macOS.\n"
            "У Windows встанови agent-workflow-kit або відкрий папку starter/ у Claude.\n"
            "Посібник: https://github.com/allright-com/agent-workflow/blob/main/docs/app.md\n"
        )
        return EXIT_USAGE
    if sys.version_info < MIN_PYTHON:
        sys.stderr.write(f"{PROG}: потрібен Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]} або новіший, "
                         f"а запущено {sys.version.split()[0]}.\n")
        return EXIT_ENVIRONMENT
    argv = list(sys.argv[1:] if argv is None else argv)
    commands, failures = discover()
    if argv and not argv[0].startswith("-") and argv[0] not in commands:
        broken = dict(failures).get(argv[0])
        if broken:
            sys.stderr.write(f"{PROG}: команда {argv[0]} недоступна: {broken}\n")
            return EXIT_ENVIRONMENT
    parser = build_parser(commands, failures)
    extra: List[str] = []
    # A command with PASS_THROUGH hands everything after `--` to the program it runs.
    if argv and getattr(commands.get(argv[0]), "PASS_THROUGH", False) and "--" in argv:
        split = argv.index("--")
        argv, extra = argv[:split], argv[split + 1:]
    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help()
        return EXIT_USAGE
    args.passthrough = extra
    return int(commands[args.command].run(args) or 0)


if __name__ == "__main__":
    sys.exit(main())
