"""`agent-workflow setup`: put `agent-workflow` and `aw` into a user directory, or take them away.

The installed launcher looks up the plugin Claude Code installed on every run, so a plugin update needs no
new setup. A file that is not this launcher is never overwritten or removed.
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
from pathlib import Path
from typing import Dict, List

from agent_workflow import paths

NAME = "setup"
SUMMARY = "встановити команди agent-workflow і aw у теку користувача або прибрати їх"
MARK = "# agent-workflow launcher v1"
NAMES = ("agent-workflow", "aw")
LOCATOR = r"""
import json, os, sys
try:
    data = json.load(open(sys.argv[1], encoding="utf-8"))
except Exception:
    sys.exit(0)
cwd = os.path.realpath(sys.argv[2])
user = None
for key, entries in sorted(data.get("plugins", {}).items()):
    if key.split("@")[0] != "agent-workflow":
        continue
    for entry in entries:
        root = entry.get("installPath") or ""
        if not os.path.isfile(os.path.join(root, "lib", "agent_workflow", "cli.py")):
            continue
        project = entry.get("projectPath")
        if project and (cwd + os.sep).startswith(os.path.realpath(project) + os.sep):
            print(root)
            sys.exit(0)
        if entry.get("scope") == "user" and user is None:
            user = root
if user:
    print(user)
""".strip("\n")


def configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--bin-dir", metavar="<тека>", help="куди встановити команди; типово — ~/.local/bin")
    parser.add_argument("--uninstall", action="store_true",
                        help="прибрати команди agent-workflow і aw; теми й службова тека плагіна лишаються")
    parser.add_argument("--json", action="store_true", help="результат у JSON зі сталими англійськими ключами")


def launcher(fallback: Path) -> str:
    quoted = "'" + str(fallback).replace("'", "'\\''") + "'"
    return f"""#!/bin/sh
{MARK}: finds the plugin Claude Code installed on every run, so updates need no new setup.
fallback={quoted}
root=${{AW_PLUGIN_ROOT:-}}
if ! command -v python3 >/dev/null 2>&1; then
  echo "agent-workflow: не знайдено python3; потрібен Python 3.9 або новіший." >&2
  exit 3
fi
if [ -z "$root" ]; then
  config=${{CLAUDE_CONFIG_DIR:-$HOME/.claude}}
  root=$(python3 -I -c '{LOCATOR}' "$config/plugins/installed_plugins.json" "$PWD" 2>/dev/null)
fi
if [ -z "$root" ] || [ ! -f "$root/lib/agent_workflow/cli.py" ]; then
  root=$fallback
fi
if [ ! -f "$root/lib/agent_workflow/cli.py" ]; then
  echo "agent-workflow: плагін не знайдено. Встанови його й повтори:" >&2
  echo "  claude plugin install agent-workflow@agent-workflow" >&2
  exit 3
fi
exec python3 -I "$root/lib/agent_workflow/cli.py" "$@"
"""


def default_bin_dir() -> Path:
    return Path.home() / ".local" / "bin"


def is_ours(path: Path) -> bool:
    try:
        with open(path, encoding="utf-8", errors="replace") as stream:
            return MARK in stream.read(4096)
    except OSError:
        return False


def run(args: argparse.Namespace) -> int:
    bin_dir = Path(args.bin_dir).expanduser() if args.bin_dir else default_bin_dir()
    report = uninstall(bin_dir) if args.uninstall else install(bin_dir)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=1))
    else:
        for line in report["lines"]:
            print(line)
    return report["exit_code"]


INSTALL_WORDS = {"installed": "встановлено", "updated": "оновлено", "unchanged": "уже встановлено, без змін"}


def full_command() -> str:
    """This plugin copy's own command by full path: advice must work while agent-workflow is missing from PATH."""
    return shlex.quote(str(paths.plugin_root() / "bin" / "agent-workflow"))


def install(bin_dir: Path) -> Dict[str, object]:
    content = launcher(paths.plugin_root())
    lines: List[str] = []
    results: Dict[str, str] = {}
    try:
        bin_dir.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        return {"exit_code": 3, "results": {}, "lines": [f"Теку {bin_dir} не створено: {error}."]}
    for name in NAMES:
        target = bin_dir / name
        if target.exists() or target.is_symlink():
            if not is_ours(target):
                results[name] = "occupied"
                lines.append(f"{name}: не встановлено — {target} займає інша програма.")
                continue
            try:
                same = target.read_text(encoding="utf-8") == content
            except OSError:
                same = False
            if same and target.stat().st_mode & 0o111 == 0o111:
                results[name] = "unchanged"
                lines.append(f"{name}: без змін — {target}.")
                continue
            results[name] = "updated"
        else:
            results[name] = "installed"
        paths.atomic_write_text(target, content, mode=0o755)
        lines.append(f"{name}: {INSTALL_WORDS[results[name]]} — {target}.")
    statuses = set(results.values())
    if len(statuses) == 1 and "occupied" not in statuses:
        # Both commands ended the same way: one line says it all.
        status = statuses.pop()
        lines = [f"Команди agent-workflow і aw уже встановлено в {bin_dir}, без змін." if status == "unchanged"
                 else f"Команди agent-workflow і aw {INSTALL_WORDS[status]} в {bin_dir}."]
    elif results.get("agent-workflow") == "occupied":
        # The first line names the occupied path, so the per-command line would only repeat it.
        lines = [line for line in lines if not line.startswith("agent-workflow: не встановлено")]
        lines.insert(0, f"Команду agent-workflow не встановлено: {bin_dir / 'agent-workflow'} займає інша програма. "
                        f"Встанови в іншу теку: {full_command()} setup --bin-dir <тека>.")
    elif results.get("agent-workflow") == "unchanged":
        lines.insert(0, "Команда agent-workflow уже встановлена.")
    else:
        lines.insert(0, "Команду agent-workflow встановлено.")
    lines += path_notes(bin_dir, results)
    return {"exit_code": 1 if results.get("agent-workflow") == "occupied" else 0, "bin_dir": str(bin_dir),
            "results": results, "lines": lines}


def path_notes(bin_dir: Path, results: Dict[str, str]) -> List[str]:
    notes = []
    entries = [Path(item).expanduser() for item in os.environ.get("PATH", "").split(os.pathsep) if item]
    if not any(entry.resolve() == bin_dir.resolve() for entry in entries if entry.exists()):
        notes.append(f"Теки {bin_dir} немає в PATH. Додай у файл запуску своєї оболонки (~/.zshrc чи ~/.bashrc) "
                     "рядок нижче й відкрий новий термінал:")
        notes.append(f'  export PATH="{bin_dir}:$PATH"')
        return notes
    for name, state in results.items():
        if state == "occupied":
            continue
        found = shutil.which(name)
        if found and Path(found).resolve() != (bin_dir / name).resolve():
            notes.append(f"{name}: у PATH перед нею стоїть інша програма з тим самим імʼям — {found}; запускай "
                         f"повним шляхом: {bin_dir / name}.")
    return notes


def uninstall(bin_dir: Path) -> Dict[str, object]:
    lines: List[str] = []
    results: Dict[str, str] = {}
    for name in NAMES:
        target = bin_dir / name
        if not (target.exists() or target.is_symlink()):
            results[name] = "absent"
            continue
        if not is_ours(target):
            results[name] = "foreign"
            lines.append(f"{name}: не прибрано — {target} не належить agent-workflow.")
            continue
        target.unlink()
        results[name] = "removed"
        lines.append(f"{name}: прибрано — {target}.")
    removed = [name for name, state_name in results.items() if state_name == "removed"]
    if len(removed) == len(NAMES):
        lines = [f"Команди agent-workflow і aw прибрано з {bin_dir}."]
    elif removed:
        lines.insert(0, f"Прибрано: {', '.join(removed)}.")
    else:
        lines.insert(0, f"Команд agent-workflow у {bin_dir} не було.")
    state = paths.state_dir()
    lines.append(f"Лишається службова тека плагіна {state}: записи запусків, реєстр сесій і журнал хуків. Видали її сам, "
                 "якщо вони не потрібні." if state.exists() else "Службової теки плагіна на цій машині немає.")
    lines.append("Теки тем і їхні файли не змінено.")
    lines.append("Плагін видаляють окремо, командою Claude Code: claude plugin uninstall agent-workflow@agent-workflow")
    return {"exit_code": 0, "bin_dir": str(bin_dir), "results": results, "state_dir": str(state), "lines": lines}
