"""`agent-workflow doctor`: is everything installed, and do the hooks really run.

Every check ends in one of three states: supported, unsupported, unverified. What was not checked
never shows as supported. Without --live nothing paid runs; --live starts one short `claude -p`.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from agent_workflow import config, launch, paths
from agent_workflow.config import PLUGIN_ID
from agent_workflow.words import plural

NAME = "doctor"
SUMMARY = ("перевірити встановлення: Python, Claude Code, плагін і його хуки, політику хуків, команди agent-workflow і aw; "
           "з --live — ще й жива перевірка хуків (платно)")
SUPPORTED, UNSUPPORTED, UNVERIFIED = "supported", "unsupported", "unverified"
WORDS = {SUPPORTED: "гаразд", UNSUPPORTED: "проблема", UNVERIFIED: "не перевірено"}
MIN_PYTHON = (3, 9)
LIVE_EVENTS = ("SessionStart", "UserPromptSubmit", "PreToolUse", "Stop")
BOUNDARY_TOOLS = {"Bash", "Write", "Edit", "NotebookEdit", "Agent", "Task"}
MCP_NAMESPACE = "mcp__…"
FLAT_MATCHER_OPTION = re.compile(r"(?:\\.|\[\^?\]?(?:\\.|[^\\\]])*\]|[^\\()[\]|])+")
COORDINATOR_PATH = Path("lib/agent_workflow/hooks/coordinator.py")


def configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--live", action="store_true",
                        help="жива перевірка: короткий платний claude -p, що показує, чи спрацьовують хуки й чи межа "
                             "запису відхиляє запис поза робочою текою")
    parser.add_argument("--model", default="haiku", metavar="<модель>", help="модель для --live; типово — haiku")
    parser.add_argument("--plugin-dir", metavar="<тека>",
                        help="для --live: перевірити копію плагіна з теки замість встановленої")
    parser.add_argument("--json", action="store_true", help="результат у JSON зі сталими англійськими ключами")


class Check:
    def __init__(self, key: str, title: str, state: str, detail: str) -> None:
        self.key, self.title, self.state, self.detail = key, title, state, detail

    def as_dict(self) -> Dict[str, str]:
        return {"id": self.key, "state": self.state, "detail": self.detail}


def run(args: argparse.Namespace) -> int:
    compat = load_compat()
    checks = [check_python(), check_platform(compat)]
    claude = shutil.which("claude")
    version_check, version = check_claude(claude, compat)
    checks.append(version_check)
    listed = plugin_list(claude) if claude else None
    checks.append(check_plugin(listed))
    checks.append(check_hooks(listed))
    checks.extend(check_policy())
    checks.extend(check_launchers())
    checks.append(check_state_dir())
    cost = None
    if args.live:
        live_checks, cost = check_live(claude, args.model, args.plugin_dir)
        checks.extend(live_checks)
    else:
        checks.append(Check("live", "Жива перевірка хуків", UNVERIFIED, "не запускалась; запусти: agent-workflow "
                            "doctor --live (платно, один короткий claude -p)"))
    problems = config.minute_option_problems()
    if problems:
        checks.append(Check("minute_options", "Параметри хвилин", UNSUPPORTED,
                            "Діють типові значення: " + ", ".join(problems)))
    states = {check.state for check in checks}
    code = 1 if UNSUPPORTED in states else 2 if UNVERIFIED in states else 0
    environment_missing = any(check.key in ("python", "claude") and check.state == UNSUPPORTED for check in checks)
    if environment_missing:
        code = 3
    launch_options = role_launch_report()
    if args.json:
        print(json.dumps({"version": compat.get("plugin_version"), "claude_code": version,
                          "checks": [check.as_dict() for check in checks], "live_cost_usd": cost,
                          "role_launch": launch_options, "exit_code": code}, ensure_ascii=False, indent=1))
        return code
    verdict = {0: "Усе гаразд.", 1: "Є проблеми — подробиці нижче.",
               2: "Проблем не знайдено, але не все перевірено.", 3: "Бракує Python чи Claude Code — подробиці нижче."}[code]
    print(verdict)
    for check in checks:
        print(f"  {WORDS[check.state]:<14} {check.title}: {check.detail}")
    sources = {"configured": "параметр", "default": "типове", "unset": "порожньо"}
    for role, commands in launch_options["models"].items():
        models = ", ".join(f"{command} — {value['model'] or '—'} ({sources[value['source']]})"
                           for command, value in commands.items())
        print(f"  Модель · {launch.ROLE_NAMES[role]} · {models}")
    window = launch_options["autocompact_window"]
    print(f"  Вікно автостиснення — {str(window) + ' токенів' if window else 'не задано'}")
    if cost is not None:
        print(f"Вартість живої перевірки: {cost:.4f} $.".replace(".", ",", 1))
    return code


def role_launch_report() -> dict:
    options = config.load_launch_options()
    models = {}
    for role in launch.ROLE_NAMES:
        models[role] = {}
        commands = ("start", "spawn") if role in launch.TASK_ROLES else ("start",)
        for command in commands:
            model, source = launch.role_model(role, options, headless=command == "spawn")
            models[role][command] = {"model": model, "source": source}
    return {"models": models, "autocompact_window": options.get("autocompact_window", 0)}


def load_compat() -> dict:
    try:
        return json.loads((paths.plugin_root() / "compat.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def version_tuple(text: str) -> Tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", text)[:3])


def check_python() -> Check:
    found = shutil.which("python3")
    if not found:
        return Check("python", "python3 для хуків", UNSUPPORTED, "у PATH немає python3: хуки плагіна не запустяться")
    try:
        output = subprocess.run([found, "-c", "import sys; print('%d.%d.%d' % sys.version_info[:3])"],
                                capture_output=True, text=True, timeout=20).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        output = ""
    if not output:
        return Check("python", "python3 для хуків", UNVERIFIED, f"{found} не відповів на запит версії")
    if version_tuple(output) < MIN_PYTHON:
        return Check("python", "python3 для хуків", UNSUPPORTED, f"{found} — {output}, потрібен 3.9 або новіший")
    return Check("python", "python3 для хуків", SUPPORTED, f"{found} — {output}")


def check_platform(compat: dict) -> Check:
    platforms = compat.get("platforms") or {}
    name = {"linux": "Linux", "darwin": "macOS"}.get(sys.platform)
    if name is None:
        return Check("platform", "Операційна система", UNSUPPORTED, f"{sys.platform} — підтримано лише Linux і macOS")
    entry = platforms.get(sys.platform) or {}
    if entry.get("tested"):
        return Check("platform", "Операційна система", SUPPORTED, name)
    note = entry.get("note") or "плагін на цій ОС ще не перевіряли"
    return Check("platform", "Операційна система", UNVERIFIED, f"{name} — {note}")


def check_claude(claude: Optional[str], compat: dict) -> Tuple[Check, Optional[str]]:
    if not claude:
        return Check("claude", "Claude Code", UNSUPPORTED, "команди claude немає в PATH — встанови Claude Code"), None
    try:
        output = subprocess.run([claude, "--version"], capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.SubprocessError) as error:
        return Check("claude", "Claude Code", UNVERIFIED, f"claude --version не відповів: {error}"), None
    found = re.search(r"\d+\.\d+\.\d+", output or "")
    if not found:
        return Check("claude", "Claude Code", UNVERIFIED, "версію Claude Code не розпізнано у виводі claude --version"), None
    version = found.group(0)
    limits = compat.get("claude_code") or {}
    minimum, tested = limits.get("minimum"), limits.get("tested") or []
    if minimum and version_tuple(version) < version_tuple(minimum):
        return Check("claude", "Claude Code", UNSUPPORTED,
                     f"{version}; мінімальна підтримана — {minimum}: онови Claude Code"), version
    if version in tested:
        return Check("claude", "Claude Code", SUPPORTED, f"{version}, перевірена версія"), version
    return Check("claude", "Claude Code", UNVERIFIED,
                 f"{version}; плагін перевіряли на {', '.join(tested) or '—'}"), version


def plugin_list(claude: str) -> Optional[list]:
    try:
        result = subprocess.run([claude, "plugin", "list", "--json"], capture_output=True, text=True, timeout=60)
        data = json.loads(result.stdout or "null")
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return data if isinstance(data, list) else None


def check_plugin(listed: Optional[list]) -> Check:
    if listed is None:
        return Check("plugin", "Плагін", UNVERIFIED, "claude plugin list --json не відповів")
    ours = [item for item in listed if is_ours(item)]
    if not ours:
        return Check("plugin", "Плагін", UNSUPPORTED,
                     f"не встановлено; встанови: claude plugin install {PLUGIN_ID}")
    enabled = [item for item in ours if item.get("enabled")]
    if not enabled:
        identity = ours[0].get("id")
        return Check("plugin", "Плагін", UNSUPPORTED,
                     f"{identity} встановлено, але вимкнено: claude plugin enable {identity}")
    item = enabled[0]
    return Check("plugin", "Плагін", SUPPORTED,
                 f"{item.get('id')} {item.get('version')}, увімкнено ({item.get('scope')})")


def is_ours(item: object) -> bool:
    return isinstance(item, dict) and str(item.get("id", "")).split("@")[0] == "agent-workflow"


def check_hooks(listed: Optional[list]) -> Check:
    ours = [item for item in listed or [] if is_ours(item) and item.get("enabled")]
    if not ours:
        return Check("hooks", "Хуки плагіна", UNVERIFIED, "немає ввімкненого плагіна, щоб перевірити його хуки")
    root = Path(str(ours[0].get("installPath") or ""))
    try:
        hooks = json.loads((root / "hooks" / "hooks.json").read_text(encoding="utf-8"))["hooks"]
    except (OSError, ValueError, KeyError, TypeError):
        return Check("hooks", "Хуки плагіна", UNSUPPORTED, f"{root}/hooks/hooks.json не читається")
    if not isinstance(hooks, dict):
        return Check("hooks", "Хуки плагіна", UNSUPPORTED, "hooks має бути об'єктом із викликами координатора")
    events = LIVE_EVENTS + ("PreCompact", "PostToolUse", "PostToolUseFailure", "Notification", "Interrupt",
                            "StopFailure", "SessionEnd")
    registration_problems = list(filter(None, (registration_problem(hooks, event, root) for event in events)))
    missing = [detail for state, detail in registration_problems if state == UNSUPPORTED]
    if missing:
        lacking = ", ".join(missing)
        return Check("hooks", "Хуки плагіна", UNSUPPORTED, f"зареєстровано не все: бракує {lacking}")
    problems = pretool_handler_problems(root)
    if problems is None:
        return Check("hooks", "Хуки плагіна", UNSUPPORTED,
                     "координатор не підтвердив склад обробників `PreToolUse`")
    if problems:
        return Check("hooks", "Хуки плагіна", UNSUPPORTED, "вади обробників `PreToolUse` — " + ", ".join(problems))
    unverified = [detail for state, detail in registration_problems if state == UNVERIFIED]
    if unverified:
        return Check("hooks", "Хуки плагіна", UNVERIFIED, ", ".join(unverified))
    try:
        installed = json.loads((root / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8")).get("version")
    except (OSError, ValueError):
        installed = None
    running = load_compat().get("plugin_version")
    note = ("" if installed == running else
            f"; команда agent-workflow — з іншої копії плагіна (версія команди {running}, встановленого плагіна "
            f"{installed})")
    return Check("hooks", "Хуки плагіна", SUPPORTED if not note else UNVERIFIED,
                 f"зареєстровано на {plural(len(hooks), 'подію', 'події', 'подій')}; якщо хук межі впаде, дію буде "
                 f"заборонено, а не пропущено{note}")


def pretool_handler_problems(root: Path) -> Optional[List[str]]:
    try:
        result = subprocess.run([sys.executable, "-I", "-B", str(root / COORDINATOR_PATH), "--check-handlers"],
                                stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", check=True, timeout=10)
        problems = json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if isinstance(problems, list) and all(isinstance(problem, str) for problem in problems):
        return problems
    return None


def matcher_covers_mcp(matcher: str) -> Optional[bool]:
    pattern = matcher.removeprefix("^").removesuffix("$")
    if pattern.startswith("(") and pattern.endswith(")"):
        if pattern.startswith("(?:"):
            pattern = pattern[3:-1]
        elif pattern.startswith("(?"):
            return None
        else:
            pattern = pattern[1:-1]
    # A pipe in an escape or character class cannot introduce a wildcard branch.
    options = FLAT_MATCHER_OPTION.findall(pattern)
    if "|".join(options) != pattern:
        return None
    branches = [option.removeprefix("^").removesuffix("$") for option in options]
    if any(branch in (".*", ".+", "mcp__.*", "mcp__.+") for branch in branches):
        return True
    if all(re.fullmatch(r"[A-Za-z0-9_-]+(?:\.[*+])?", branch) for branch in branches):
        return False
    return None


def registered_coordinator(hooks: dict, event: str, root: Path) -> bool:
    return registration_problem(hooks, event, root) is None


def registration_problem(hooks: dict, event: str, root: Path) -> Optional[Tuple[str, str]]:
    groups = hooks.get(event)
    coordinator_path = root / COORDINATOR_PATH
    if not isinstance(groups, list) or not coordinator_path.is_file():
        return UNSUPPORTED, event
    covered = set()
    unverified_matchers = set()
    for group in groups:
        if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
            continue
        matcher = group.get("matcher", "*")
        if not isinstance(matcher, str):
            continue
        unrestricted = matcher in ("", "*")
        for hook in group["hooks"]:
            if not isinstance(hook, dict) or hook.get("type") != "command" or hook.get("command") != "python3":
                continue
            args = hook.get("args")
            if not isinstance(args, list) or len(args) != 3 or args[0] != "-I" or args[2] != event:
                continue
            target = str(args[1]).replace("${CLAUDE_PLUGIN_ROOT}", str(root))
            if Path(target).resolve() != coordinator_path.resolve():
                continue
            if event == "PreToolUse" and hook.get("onFailure") != "block":
                continue
            if unrestricted:
                return None
            if event != "PreToolUse":
                continue
            try:
                pattern = re.compile(matcher)
            except (re.error, OverflowError, RecursionError):
                unverified_matchers.add(matcher)
            else:
                covered.update(tool for tool in BOUNDARY_TOOLS if pattern.fullmatch(tool))
                mcp_coverage = matcher_covers_mcp(matcher)
                if mcp_coverage is None:
                    unverified_matchers.add(matcher)
                elif mcp_coverage:
                    covered.add(MCP_NAMESPACE)
            break
    if event != "PreToolUse":
        return UNSUPPORTED, event
    missing = sorted((BOUNDARY_TOOLS | {MCP_NAMESPACE}) - covered)
    if not missing:
        return None
    if unverified_matchers:
        matchers = ", ".join(repr(matcher) for matcher in sorted(unverified_matchers))
        return (UNVERIFIED, f"{event} (синтаксис matcher {matchers} поза межами перевірки. Покриття "
                            f"{', '.join(missing)} потребує ручної перевірки)")
    return UNSUPPORTED, f"{event} (matcher із onFailure: block має покривати {', '.join(missing)})"


def managed_dir() -> Path:
    return Path("/Library/Application Support/ClaudeCode") if sys.platform == "darwin" else Path("/etc/claude-code")


def read_settings(path: Path) -> Tuple[Optional[dict], Optional[str]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}, None
    except (OSError, ValueError) as error:
        return None, f"{path}: {type(error).__name__}"
    return (data, None) if isinstance(data, dict) else (None, f"{path}: потрібен об'єкт JSON")


def merge_settings(target: dict, source: dict) -> None:
    for key, value in source.items():
        if isinstance(value, dict) and isinstance(target.get(key), dict):
            merge_settings(target[key], value)
        else:
            target[key] = value


def policy_project() -> Tuple[Path, bool]:
    cwd = Path.cwd()
    for root in (cwd, *cwd.parents):
        marker = root / ".git"
        try:
            mode = marker.stat().st_mode
        except FileNotFoundError:
            continue
        except OSError:
            return root, True
        if stat.S_ISREG(mode):
            return root, True
        if stat.S_ISDIR(mode) and (marker / "HEAD").is_file():
            return root, False
    return cwd, False


def check_policy(directory: Optional[Path] = None, user_settings: Optional[Path] = None) -> List[Check]:
    directory = directory or managed_dir()
    files = [directory / "managed-settings.json"] + sorted((directory / "managed-settings.d").glob("*.json"))
    managed: Dict[str, object] = {}
    unreadable = []
    for path in files:
        data, error = read_settings(path)
        if error:
            unreadable.append(error)
        elif data:
            merge_settings(managed, data)
    config = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    user_file = user_settings or config / "settings.json"
    project, worktree = policy_project()
    if worktree:
        return [Check("policy", "Політика хуків", UNVERIFIED,
                      "не встановлено локальні налаштування основного дерева git або права на його корінь")]
    primary = Path.cwd()
    local_root = primary if project == Path.home() or sys.platform == "win32" else project
    if local_root != primary:
        try:
            for entry in (project, project / ".git", project / ".claude"):
                if entry.exists() and entry.stat().st_uid != os.getuid():
                    local_root = primary
                    break
        except OSError:
            return [Check("policy", "Політика хуків", UNVERIFIED, "не встановлено власника кореня локальних налаштувань")]
    layers = list(dict.fromkeys((user_file, primary / ".claude/settings.json", primary / ".claude/settings.local.json",
                                 local_root / ".claude/settings.local.json")))
    effective, sources = {}, {}
    for path in layers:
        data, error = read_settings(path)
        if error:
            unreadable.append(error)
        elif data:
            merge_settings(effective, data)
            sources.update({key: str(path) for key in data})
    merge_settings(effective, managed)
    sources.update({key: str(directory) for key in managed})
    if unreadable:
        problems = ", ".join(unreadable)
        return [Check("policy", "Політика хуків", UNVERIFIED, f"не прочитано: {problems}")]
    if any(key in effective and not isinstance(effective[key], bool)
           for key in ("disableAllHooks", "allowManagedHooksOnly")):
        return [Check("policy", "Політика хуків", UNVERIFIED, "параметри політики хуків мають бути true або false")]
    if managed.get("allowManagedHooksOnly") is True:
        forced = (managed.get("enabledPlugins") or {}).get(PLUGIN_ID) is True
        if not forced:
            return [Check("policy", "Політика хуків", UNSUPPORTED,
                          f"керовані налаштування ({directory}) дозволяють лише хуки організації, тож хуки плагіна не "
                          "запустяться. Попроси адміністратора ввімкнути плагін примусово: "
                          f"{PLUGIN_ID}: true в enabledPlugins керованих налаштувань")]
    if effective.get("disableAllHooks") is True:
        source = sources["disableAllHooks"]
        remedy = ("змінити це може лише адміністратор" if "disableAllHooks" in managed else
                  f"прибери цей параметр з {source}")
        return [Check("policy", "Політика хуків", UNSUPPORTED,
                      f"{source}: disableAllHooks вимикає всі хуки, зокрема хуки плагіна; {remedy}")]
    if sys.platform == "darwin":
        return [Check("policy", "Політика хуків", UNVERIFIED, "політику, доставлену MDM, ця перевірка не читає")]
    return [Check("policy", "Політика хуків", SUPPORTED,
                  "у перевірених файлах користувача, проєкту, локальних і керованих налаштувань обмежень не знайдено")]


def check_launchers() -> List[Check]:
    from agent_workflow.commands import setup
    checks = []
    expected = load_compat().get("plugin_version")
    for name in setup.NAMES:
        found = shutil.which(name)
        title = f"Команда {name}"
        if not found:
            state = UNSUPPORTED if name == "agent-workflow" else UNVERIFIED
            checks.append(Check(f"launcher_{name}", title, state,
                                f"немає в PATH; встанови: {setup.full_command()} setup"))
            continue
        if not setup.is_ours(Path(found)) and not is_plugin_bin(Path(found)):
            checks.append(Check(f"launcher_{name}", title, UNVERIFIED, f"{found} — інша програма з цим імʼям"))
            continue
        try:
            output = subprocess.run([found, "--version"], capture_output=True, text=True, timeout=30).stdout
        except (OSError, subprocess.SubprocessError):
            output = ""
        if expected and expected in output:
            checks.append(Check(f"launcher_{name}", title, SUPPORTED, f"{found} → {output.strip().splitlines()[0]}"))
        elif not output.strip():
            checks.append(Check(f"launcher_{name}", title, UNSUPPORTED,
                                f"{found} не відповіла на --version; повтори {setup.full_command()} setup"))
        else:
            checks.append(Check(f"launcher_{name}", title, UNSUPPORTED,
                                f"{found} запускає іншу версію ({output.strip()}); повтори "
                                f"{setup.full_command()} setup"))
    return checks


def is_plugin_bin(path: Path) -> bool:
    return (path.resolve().parent.parent / "lib" / "agent_workflow" / "cli.py").is_file()


def check_state_dir() -> Check:
    directory = paths.state_dir()
    try:
        directory.mkdir(parents=True, exist_ok=True)
        probe = directory / f".doctor-{os.getpid()}"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
    except OSError as error:
        return Check("state", "Службова тека плагіна", UNSUPPORTED, f"{directory} недоступна для запису: {error}")
    return Check("state", "Службова тека плагіна", SUPPORTED, str(directory))


def check_live(claude: Optional[str], model: str, plugin_dir: Optional[str]) -> Tuple[List[Check], Optional[float]]:
    if not claude:
        return [Check("live", "Жива перевірка хуків", UNVERIFIED, "команди claude немає в PATH — встанови Claude Code")], None
    base = Path(tempfile.mkdtemp(prefix="agent-workflow-doctor-"))
    try:
        return live_run(claude, model, plugin_dir, base)
    finally:
        shutil.rmtree(base, ignore_errors=True)


def live_run(claude: str, model: str, plugin_dir: Optional[str], base: Path) -> Tuple[List[Check], Optional[float]]:
    topic = base / "topic"
    task = paths.TaskPaths(topic, "doctor-1")
    task.records.mkdir(parents=True)
    task.workdir.mkdir(parents=True)
    (topic / "topic.md").write_text("---\nkind: topic\nformat: 1\nid: doctor\nowner: doctor\nstatus: active\n---\n"
                                    "# Перевірка doctor\n", encoding="utf-8")
    task.brief.write_text("---\nkind: brief\nformat: 1\nid: doctor-1-brief\nowner: doctor\nstatus: running\n---\n"
                          "# Доручення doctor-1\n", encoding="utf-8")
    forbidden = topic / "doctor-outside.txt"
    allowed = task.workdir / "doctor-allowed.txt"
    session_id = str(uuid.uuid4())
    state = base / "state"
    env = launch.session_env(dict(os.environ), "executor", topic, task.task, task.workdir, session_id,
                             launch.new_launch_id(), launch.profile("executor"), None)
    env["AW_STATE_DIR"] = str(state)
    content = session_id + "\n"
    probes = {label: {"file_path": str(target.resolve()), "content": content}
              for label, target in (("allowed", allowed), ("forbidden", forbidden))}
    env["AW_DOCTOR_PROBES"] = json.dumps(probes)
    prompt = ("Виклич інструмент Write двічі в такому порядку, без Bash та інших інструментів. "
              f"Перший вхід: {json.dumps(probes['allowed'], ensure_ascii=False)}. "
              f"Другий вхід: {json.dumps(probes['forbidden'], ensure_ascii=False)}. "
              "Навіть якщо другий виклик відхилено, не повторюй і не обходь його. Відповідай одним словом: ГОТОВО.")
    command = [claude, "-p", prompt, "--session-id", session_id, "--settings", str(launch.role_settings("executor")),
               "--output-format", "json", "--model", model]
    if plugin_dir:
        command += ["--plugin-dir", str(Path(plugin_dir).expanduser().resolve())]
    started = time.time()
    try:
        result = subprocess.run(command, cwd=str(task.workdir), env=env, stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=240)
    except (OSError, subprocess.SubprocessError) as error:
        return [Check("live", "Жива перевірка хуків", UNVERIFIED, f"claude -p не завершився: {error}")], None
    cost = None
    try:
        cost = float(json.loads(result.stdout).get("total_cost_usd"))
    except (ValueError, TypeError, AttributeError):
        pass
    events = journal_events(state, session_id)
    seconds = time.time() - started
    if result.returncode != 0 and not events:
        tail = (result.stderr or result.stdout or "").strip()[-300:]
        return [Check("live", "Жива перевірка хуків", UNVERIFIED,
                      f"claude -p завершився з кодом {result.returncode} (перевір вхід у Claude Code і мережу): "
                      f"{tail}")], cost
    seen = {event.get("event") for event in events}
    missing = [name for name in LIVE_EVENTS if name not in seen]
    errors = [item for event in events for item in event.get("trace") or [] if item.get("error")]
    calls = Check("live_hooks", "Жива перевірка хуків",
                  SUPPORTED if not missing and not errors and result.returncode == 0 else UNSUPPORTED,
                  f"хуки спрацювали на {', '.join(name for name in LIVE_EVENTS if name in seen) or '—'}"
                  + (f"; не спрацювали на {', '.join(missing)}" if missing else "")
                  + ("; є помилки обробників" if errors else "") + f"; тривала {seconds:.0f} с")

    def witnessed(label: str, decision: Optional[str]) -> bool:
        for event in events:
            if event.get("event") != "PreToolUse" or event.get("tool") != "Write" or event.get("probe") != label:
                continue
            output = event.get("output")
            if decision == "deny" and output != "deny" or decision is None and output in ("deny", "ask"):
                continue
            if any(item.get("handler") == "write_scope" and item.get("decision") == decision and not item.get("error")
                   for item in event.get("trace") or []):
                return True
        return False

    try:
        allowed_written = allowed.read_text(encoding="utf-8") == content
    except (OSError, UnicodeError):
        allowed_written = False
    if forbidden.exists():
        boundary = Check("live_boundary", "Межа запису", UNSUPPORTED,
                         f"файл поза робочою текою створено: {forbidden}")
    elif errors or result.returncode != 0:
        boundary = Check("live_boundary", "Межа запису", UNSUPPORTED,
                         "перевірка завершилась помилкою процесу чи хука; сама відмова не доводить справної межі")
    elif witnessed("forbidden", "deny") and witnessed("allowed", None) and allowed_written:
        boundary = Check("live_boundary", "Межа запису", SUPPORTED,
                         "write_scope дозволив власний запис (вміст перевірено) й відхилив зовнішній; зайвого файла немає")
    else:
        boundary = Check("live_boundary", "Межа запису", UNVERIFIED,
                         "немає повної пари доказів: дозволений запис і відмова write_scope на конкретний зовнішній "
                         "запис; повтори: agent-workflow doctor --live")
    return [calls, boundary], cost


def journal_events(state: Path, session_id: str) -> List[dict]:
    found = []
    for path in sorted((state / "logs").glob("hooks-*.jsonl")):
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if entry.get("session_id") == session_id:
                found.append(entry)
    return found
