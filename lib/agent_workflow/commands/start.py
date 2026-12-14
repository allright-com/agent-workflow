"""`agent-workflow start <role>`: an interactive Claude Code session of a role in this terminal."""
from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from contextlib import nullcontext
from pathlib import Path
from typing import List, Optional, Tuple

from agent_workflow import config, launch, paths
from agent_workflow.records import task_review_check

NAME = "start"
PASS_THROUGH = True
SUMMARY = "запустити сесію ролі в цьому терміналі: менеджер, виконавець чи дослідник"
EXIT_FAILED, EXIT_USAGE, EXIT_ENVIRONMENT = 1, 2, 3


def configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("role", nargs="?", choices=paths.ROLES, metavar="<роль>",
                        help="manager, executor або researcher")
    parser.add_argument("--task", metavar="<id>",
                        help="ID роботи з дорученням records/<id>/brief.md; потрібен виконавцю й досліднику")
    parser.add_argument("--topic", metavar="<тека>", help="тека теми; типово — найближча тека з topic.md від поточної вгору")
    parser.add_argument("--resume", metavar="<сесія>",
                        help="продовжити сесію, запущену через agent-workflow, з тією самою роллю й тими самими її "
                             "інструкціями")
    parser.add_argument("--model", metavar="<модель>", help="модель сесії; без прапорця діє заданий параметр ролі")
    parser.add_argument("--dry-run", action="store_true", help="показати команду й змінні оточення, нічого не запускаючи")
    parser.epilog = "Після -- можна передати інші параметри для claude."


NO_CLAUDE = "команди claude (Claude Code) немає в PATH: встанови Claude Code і повтори."


def fail(code: int, text: str, command: str = "start") -> int:
    """Every error of start and spawn reads «agent-workflow <command>: помилка: …»."""
    text = text.rstrip()
    text = text if text[:2].isupper() else text[:1].lower() + text[1:]
    sys.stderr.write(f"agent-workflow {command}: помилка: {text}\n")
    return code


def topic_missing(where: str) -> str:
    return (f"Тему не знайдено: {where} немає topic.md з kind: topic у шапці. Перейди в теку теми, вкажи --topic <тека> "
            "або створи тему: agent-workflow topic init.")


def extra_args(args: argparse.Namespace) -> List[str]:
    return list(getattr(args, "passthrough", []) or [])


def resolve_task(role: str, task: Optional[str], topic: Path,
                 command: str) -> Tuple[Optional[int], Optional[paths.TaskPaths]]:
    """Checks shared by start and spawn; returns (exit code, None) on a problem."""
    if role == "manager":
        if task:
            return fail(EXIT_USAGE, "менеджер веде всю тему, а --task — для виконавця й дослідника.", command), None
        return None, None
    if not task:
        return fail(EXIT_USAGE, f"{launch.ROLE_NAMES[role]} працює над однією роботою — вкажи --task <id> "
                                "(доручення records/<id>/brief.md).", command), None
    if not paths.valid_task_id(task):
        return fail(EXIT_USAGE, f"ID роботи «{task}» не підходить: потрібен вигляд <префікс>-<номер>, наприклад "
                                "report-3.", command), None
    task_paths = paths.TaskPaths(topic, task)
    if not task_paths.brief.is_file():
        return fail(EXIT_USAGE, f"доручення {task} немає ({task_paths.brief}). Перевір ID: agent-workflow task list; "
                                "нове доручення — agent-workflow task new \"<назва>\" (отримає наступний вільний "
                                "номер).", command), None
    review = task_review_check(topic, task)
    if review["code"]:
        return fail(EXIT_FAILED, review["message"], command), None
    return None, task_paths


def locate(args: argparse.Namespace, command: str) -> Tuple[Optional[int], Optional[str], Optional[Path]]:
    claude = launch.find_claude()
    if not claude:
        return fail(EXIT_ENVIRONMENT, NO_CLAUDE, command), None, None
    topic = paths.find_topic(Path.cwd(), args.topic)
    if topic is None:
        where = f"у {args.topic}" if args.topic else "ні тут, ні вище"
        return fail(EXIT_ENVIRONMENT, topic_missing(where), command), None, None
    return None, claude, topic


def run(args: argparse.Namespace) -> int:
    if not args.role:
        return fail(EXIT_USAGE, "вкажи роль: manager, executor або researcher.")
    if args.resume:
        claude = launch.find_claude()
        if not claude:
            return fail(EXIT_ENVIRONMENT, NO_CLAUDE)
        return resume(args, claude)
    code, claude, topic = locate(args, "start")
    if code is not None:
        return code
    code, task_paths = resolve_task(args.role, args.task, topic, "start")
    if code is not None:
        return code
    workdir = task_paths.workdir if task_paths else None
    session_id = str(uuid.uuid4())
    cwd = workdir or topic
    message = launch.FIRST_MESSAGE.format(brief=task_paths.brief, delivery=task_paths.delivery) if task_paths else None
    return execute(args, claude, cwd, topic, task_paths.task if task_paths else None, workdir, session_id, message)


def resume(args: argparse.Namespace, claude: str) -> int:
    found = launch.records_for_session(args.resume)
    if not found:
        return fail(EXIT_USAGE, f"сесію {args.resume} не запускали командою agent-workflow на цій машині, тож її роль "
                                "невідома. Почни нову сесію з потрібною роллю, а стан передай через файл стану: "
                                "agent-workflow state new.")
    previous = found[0]
    if previous.get("role") != args.role:
        return fail(EXIT_FAILED, f"сесію {args.resume} запущено з роллю {previous.get('role')}, а не {args.role}: роль "
                                 "задає перший запуск розмови. Почни нову сесію з потрібною роллю.")
    current = launch.profile(args.role)
    if previous.get("profile") != current:
        return fail(EXIT_FAILED, f"інструкції чи дозволи ролі змінилися після запуску сесії {args.resume}, тож "
                                 f"продовжити її не можна. Почни нову: agent-workflow start {args.role} …, а стан "
                                 "передай через файл стану: agent-workflow state new.")
    task = previous.get("task") if isinstance(previous.get("task"), str) else None
    if args.task and args.task != task:
        if task is None:
            return fail(EXIT_FAILED, f"сесія {args.resume} веде всю тему, а не роботу {args.task}: менеджерові --task "
                                     "не потрібен.")
        return fail(EXIT_FAILED, f"сесія {args.resume} працює над роботою {task}, а не {args.task}. Вкажи --task {task} "
                                 "або почни нову сесію.")
    topic = Path(str(previous.get("topic")))
    if args.topic and Path(args.topic).expanduser().resolve() != topic:
        return fail(EXIT_FAILED, f"сесія {args.resume} належить темі {topic}, а не {args.topic}.")
    if not paths.is_topic(topic):
        return fail(EXIT_ENVIRONMENT, f"теми сесії {args.resume} більше немає: у {topic} немає topic.md.")
    workdir = Path(str(previous["workdir"])) if previous.get("workdir") else None
    cwd = Path(str(previous.get("cwd") or workdir or topic))
    return execute(args, claude, cwd, topic, task, workdir, args.resume)


def execute(args: argparse.Namespace, claude: str, cwd: Path, topic: Path, task: Optional[str],
            workdir: Optional[Path], session_id: str, message: Optional[str] = None) -> int:
    options = config.load_launch_options()
    model, _ = launch.role_model(args.role, options, headless=False)
    command = launch.claude_args(claude, args.role, session_id, bool(args.resume), topic, args.model or model,
                                 extra_args(args))
    if message:
        command.insert(1, message)
    launch_id = launch.new_launch_id()
    role_profile = launch.profile(args.role)
    parent = launch.parent_session()
    env = launch.session_env(dict(os.environ), args.role, topic, task, workdir, session_id, launch_id, role_profile,
                             parent, options.get("autocompact_window", 0))
    if args.dry_run:
        print(json.dumps({"command": command, "cwd": str(cwd),
                          "env": {key: env[key] for key in launch.ENV_KEYS if key in env}},
                         ensure_ascii=False, indent=1))
        return 0
    with launch.task_lock(topic, task, inherit=True) if task else nullcontext(True) as acquired:
        if not acquired:
            return fail(EXIT_FAILED, f"робота {task} уже запускається або має інтерактивну сесію. "
                                     "Дочекайся її завершення й повтори.")
        busy = launch.busy_task(topic, task) if task else []
        if busy:
            return fail(EXIT_FAILED, f"робота {task} уже має живу фонову сесію {busy[0].get('session_id')}. "
                                     "Дочекайся її завершення, тоді продовжуй сесію.")
        if workdir is not None:
            workdir.mkdir(parents=True, exist_ok=True)
        launch.write_record(launch.record(launch_id, session_id, args.role, task, topic, workdir, parent, "interactive",
                                          role_profile, cwd))
        try:
            os.chdir(cwd)
            os.execvpe(command[0], command, env)
        except OSError as error:
            return fail(EXIT_ENVIRONMENT, f"не вдалося запустити {command[0]}: {error}.")
    return 0
