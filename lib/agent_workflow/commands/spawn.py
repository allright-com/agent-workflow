"""`agent-workflow spawn <role> --task <id>`: a background session without a terminal, for the manager's Bash."""
from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import time
import uuid
from contextlib import nullcontext

from agent_workflow import config, launch
from agent_workflow.commands.start import EXIT_FAILED, extra_args, fail, locate, resolve_task

NAME = "spawn"
PASS_THROUGH = True
SUMMARY = "запустити фонову сесію виконавця чи дослідника для роботи, без термінала"
STARTUP_CHECK_SECONDS = 2.0


def configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("role", choices=launch.TASK_ROLES, metavar="<роль>", help="executor або researcher")
    parser.add_argument("--task", metavar="<id>", required=True, help="ID роботи з дорученням records/<id>/brief.md")
    parser.add_argument("--topic", metavar="<тека>", help="тека теми; типово — найближча тека з topic.md від поточної вгору")
    parser.add_argument("--model", metavar="<модель>", help="модель сесії; типово — параметр ролі (opus або sonnet)")
    parser.add_argument("--dry-run", action="store_true", help="показати команду й змінні оточення, нічого не запускаючи")
    parser.epilog = "Після -- можна передати інші параметри для claude."


def relative(path, topic) -> str:
    try:
        return str(path.relative_to(topic))
    except ValueError:
        return str(path)


def run(args: argparse.Namespace) -> int:
    code, claude, topic = locate(args, "spawn")
    if code is not None:
        return code
    code, task_paths = resolve_task(args.role, args.task, topic, "spawn")
    if code is not None:
        return code
    with nullcontext(True) if args.dry_run else launch.task_lock(topic, task_paths.task) as acquired:
        if not acquired:
            return fail(EXIT_FAILED, f"робота {task_paths.task} уже запускається або має інтерактивну сесію. "
                                     "Дочекайся її завершення й повтори.", "spawn")
        return run_locked(args, claude, topic, task_paths)


def run_locked(args, claude, topic, task_paths) -> int:
    busy = launch.busy_task(topic, task_paths.task)
    if busy:
        return fail(EXIT_FAILED, f"робота {task_paths.task} уже має живу фонову сесію {busy[0].get('session_id')} "
                                 f"(процес {busy[0].get('pid')}). Дочекайся її або зупини процес, тоді запускай нову.",
                    "spawn")
    workdir = task_paths.workdir
    session_id = str(uuid.uuid4())
    launch_id = launch.new_launch_id()
    role_profile = launch.profile(args.role)
    parent = launch.parent_session()
    options = config.load_launch_options()
    model, _ = launch.role_model(args.role, options, headless=True)
    message = launch.FIRST_MESSAGE.format(brief=task_paths.brief, delivery=task_paths.delivery)
    command = [claude, "-p", message] + launch.claude_args(claude, args.role, session_id, False, topic,
                                                           args.model or model, extra_args(args))[1:]
    command += ["--output-format", "stream-json", "--verbose"]
    env = launch.session_env(dict(os.environ), args.role, topic, task_paths.task, workdir, session_id, launch_id,
                             role_profile, parent, options.get("autocompact_window", 0))
    log = workdir / f"session-{session_id}.jsonl"
    errors = workdir / f"session-{session_id}.stderr.log"
    if args.dry_run:
        shown = {key: env[key] for key in launch.ENV_KEYS if key in env}
        print(json.dumps({"command": command, "cwd": str(workdir), "log": str(log), "env": shown},
                         ensure_ascii=False, indent=1))
        return 0
    workdir.mkdir(parents=True, exist_ok=True)
    with open(log, "xb") as out, open(errors, "xb") as err:
        process = subprocess.Popen(command, cwd=str(workdir), env=env, stdin=subprocess.DEVNULL, stdout=out,
                                   stderr=err, start_new_session=True, close_fds=True)
    launch.write_record(launch.record(launch_id, session_id, args.role, task_paths.task, topic, workdir, parent,
                                      "headless", role_profile, workdir, pid=process.pid, log=log))
    deadline = time.time() + STARTUP_CHECK_SECONDS
    while time.time() < deadline and process.poll() is None:
        time.sleep(0.1)
    if process.poll() not in (None, 0):
        tail = errors.read_text(encoding="utf-8", errors="replace")[-600:].strip() if errors.exists() else ""
        return fail(EXIT_FAILED, f"фонова сесія завершилась одразу з кодом {process.returncode}."
                                 + (f" Останні рядки {errors}:\n{tail}" if tail else f" Подробиці — {errors}."), "spawn")
    print(f"Фонову сесію запущено: {launch.ROLE_NAMES[args.role]}, робота {task_paths.task}.")
    print(f"Сесія: {session_id}")
    print(f"Процес: {process.pid}")
    print(f"Вивід сесії: {relative(log, topic)}")
    print(f"Здача очікується: {relative(task_paths.delivery, topic)}")
    if parent:
        print("Дізнатися, що вона закінчила: agent-workflow wait --children — у Bash цієї сесії, фоном (run_in_background).")
    else:
        print(f"Дочекатися, доки вона закінчить: agent-workflow wait --task {task_paths.task}")
    print("Продовжити цю сесію в терміналі, коли вона завершиться: "
          f"agent-workflow start {args.role} --task {task_paths.task} --resume {session_id}")
    print(f"Без ролі, з тієї самої теки: cd {shlex.quote(str(workdir))} && claude --resume {session_id}")
    return 0
