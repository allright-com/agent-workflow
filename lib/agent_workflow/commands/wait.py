"""`agent-workflow wait`: return as soon as a watched session needs the manager.

Meant for a Bash call with run_in_background: Claude Code wakes the session that started a background
command when the command ends, so the manager gets a turn as soon as an executor stops working.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Callable, List, Sequence, Tuple

from agent_workflow import paths
from agent_workflow.registry import notices, states, store, view

NAME = "wait"
SUMMARY = "чекати у фоні на завершення чи переривання ходу, запит до людини, закриття сесії або аварію"
POLL_SEC = 2.0
DEFAULT_TIMEOUT_MIN = 45.0
# A timeout or "nobody to wait for" is a normal end of waiting: Claude Code reports a background
# command that exits with 1 to the manager as "failed", which reads as a broken alarm.
EXIT_DONE = 0
EXIT_USAGE = 2
EXIT_ENVIRONMENT = 3

Selector = Callable[[view.Session], bool]


def configure(parser: argparse.ArgumentParser) -> None:
    parser.epilog = ("Закінчується, щойно сесія переходить у стан «хід завершено», «хід перервано людиною», "
                     "«чекає людину», «сесію закрито» чи «аварія». Про кожну таку подію той, хто чекає (сесія чи "
                     "термінал), дізнається один раз — зокрема "
                     "про ту, що сталася до початку очікування й ще не повідомлялась. Записи про повідомлені події "
                     "старші за 14 діб очищаються під час наступного запису до журналу, після чого та сама подія може "
                     "надійти знову. Код 0 — очікування закінчилось: "
                     "є подія, минув --timeout або чекати нема на кого (що саме — у першому рядку, у --json — у полі "
                     "result); 2 — неправильний виклик; 3 — тему не знайдено. Подія ще не означає приймання: здачу "
                     "перевіряє той, хто приймає. Докладно — docs/agents.md у теці плагіна (її показує "
                     "agent-workflow --version).")
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--children", action="store_true",
                        help="сесії, які запустила поточна сесія Claude Code; типово — коли команду запущено "
                             "всередині сесії")
    target.add_argument("--task", metavar="<id>", help="сесії роботи з цим ID у поточній темі")
    target.add_argument("--session", metavar="<id>", help="одна сесія: повний ID або його початок")
    parser.add_argument("--topic", metavar="<тека>",
                        help="тека теми для --task; типово — тема сесії ролі, а поза нею — найближча тека з topic.md "
                             "від поточної вгору")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_MIN, metavar="<хв>",
                        help=f"найдовше очікування в хвилинах; типово — {DEFAULT_TIMEOUT_MIN:g}")
    parser.add_argument("--json", action="store_true", help="результат у JSON зі сталими англійськими ключами")


def run(args: argparse.Namespace) -> int:
    if not 0 < args.timeout <= 24 * 60:
        return _usage("--timeout має бути більшим за 0 і не більшим за 1440 хв.")
    started = time.time()
    monotonic_started = time.monotonic()
    deadline = monotonic_started + args.timeout * 60
    sessions = view.collect(now=started)
    callers = view.caller_sessions(sessions)
    chosen = _selector(args, sessions, callers)
    if isinstance(chosen, int):
        return chosen
    selector, scope, again = chosen
    ledger = notices.Ledger(callers[-1] if callers else "terminal")
    hint = " (Bash із run_in_background)" if callers else ""
    while True:
        now = time.time()
        matched = [session for session in sessions if selector(session)]
        announced = ledger.announced()
        due = [session for session in matched if session.wake is not None and session.confirmed
               and session.wake > announced.get(session.session_id, 0)]
        if due:
            try:
                claimed = set(ledger.claim([(session.session_id, session.wake) for session in due], now,
                                           deadline=deadline))
            except TimeoutError:
                return _report("timeout", [], [s for s in matched if s.pending or s in due], matched,
                               started, time.time(), scope, again, args.json, hint,
                               elapsed=time.monotonic() - monotonic_started)
            fresh = [session for session in due if (session.session_id, session.wake) in claimed]
            if fresh:
                rest = [session for session in matched if session not in fresh and session.pending]
                return _report("event", fresh, rest, matched, started, now, scope, again, args.json, hint,
                               elapsed=time.monotonic() - monotonic_started)
        pending = [session for session in matched if session.pending]
        if not pending:
            return _report("idle", [], [], matched, started, now, scope, again, args.json, hint,
                           elapsed=time.monotonic() - monotonic_started)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return _report("timeout", [], pending, matched, started, now, scope, again, args.json, hint,
                           elapsed=time.monotonic() - monotonic_started)
        time.sleep(min(POLL_SEC, remaining))
        sessions = view.collect()
        callers[:] = view.caller_sessions(sessions)


def _usage(text: str) -> int:
    sys.stderr.write(f"agent-workflow wait: помилка: {text}\n")
    return EXIT_USAGE


def _selector(args: argparse.Namespace, sessions: Sequence[view.Session],
              callers: Sequence[str]) -> "Tuple[Selector, str, str] | int":
    if args.session:
        matches = {session.session_id for session in view.find(sessions, args.session)}
        if not matches:
            return _usage(f"сесії {args.session} немає в реєстрі ({store.sessions_dir()}).")
        if len(matches) > 1:
            return _usage(f"початок ID {args.session} збігається з кількома сесіями: {', '.join(sorted(m[:8] for m in matches))}.")
        wanted = matches.pop()
        return (lambda session: session.session_id == wanted), f"сесія {wanted[:8]}", f"--session {wanted}"
    if args.task:
        if not paths.valid_task_id(args.task):
            return _usage(f"ID роботи «{args.task}» не підходить: потрібен вигляд <префікс>-<номер>, наприклад report-3.")
        topic = view.current_topic(args.topic)
        if topic is None:
            sys.stderr.write(f"agent-workflow wait: помилка: тему не знайдено: у {args.topic or Path.cwd()} немає topic.md з kind: "
                             "topic у шапці. Перейди в теку теми, вкажи --topic <тека> або створи тему: agent-workflow "
                             "topic init.\n")
            return EXIT_ENVIRONMENT
        task = args.task
        return ((lambda session: session.task == task and not session.nested
                 and view.same_path(session.topic, topic)),
                f"робота {task}", f"--task {task}")
    if not callers:
        return _usage("поточну сесію не видно (немає CLAUDE_CODE_SESSION_ID): у терміналі вкажи --task або --session.")
    # The running wait follows conversations linked to its launch after /clear or resume.
    mine = callers
    return ((lambda session: session.parent_session in mine and session.session_id not in mine),
            "сесії, запущені цією сесією", "--children")


def _name(session: view.Session) -> str:
    who = f"{session.role_word} {session.task}" if session.task else session.role_word
    return f"{who} ({session.short_id})"


def _headline(session: view.Session, started: float, now: float) -> str:
    if session.state == states.CRASHED:
        text = f"{_name(session)}: аварія, помічено {_at(now, now)}"
    else:
        text = f"{_name(session)}: {session.label} {_at(session.since, now)}"
    if session.note:
        text += f" — {session.note}"
    if session.since and session.since < started and session.state != states.CRASHED:
        text += " (до початку очікування, раніше не повідомлялось)"
    return text + "."


def _details(session: view.Session, now: float) -> List[str]:
    found = []
    if session.delivery is not None:
        found.append(f"Здача: {view.short_path(str(session.delivery), session.topic)} "
                     f"(змінено {view.local_time(session.delivery_mtime, now)}).")
    elif session.task and session.topic and paths.valid_task_id(session.task) and session.state != states.NEEDS_HUMAN:
        expected = paths.TaskPaths(Path(session.topic), session.task).delivery
        found.append(f"Здачі на диску немає ({view.short_path(str(expected), session.topic)}).")
    if session.state == states.CRASHED:
        where = session.workdir or session.cwd
        text = "Перевір, що встигла зробити сесія: робоча тека " + view.short_path(where, None)
        if session.log:
            text += f" і журнал {view.short_path(session.log, None)}"
        found.append(text + f"; переглянути чи продовжити розмову: claude --resume {session.session_id}.")
    elif session.state == states.NEEDS_HUMAN and (session.detail or "").startswith("dialog"):
        found.append("Відповісти на запит може лише людина в терміналі цієї сесії.")
    return found


def _working_line(rest: Sequence[view.Session], now: float) -> str:
    if not rest:
        return "Ще в роботі: нікого."
    items = [f"{_name(session)} — {session.label} з {view.local_time(session.since, now)}" for session in rest]
    return f"Ще в роботі: {len(rest)} — " + "; ".join(items) + "."


def _at(moment: float, now: float) -> str:
    """«о 06:31», «об 11:05» (before eleven Ukrainian says «об»), or «29.10 о 06:31» for another day."""
    stamp = view.local_time(moment, now)
    date, _, clock = stamp.rpartition(" ")
    preposition = "об" if clock.startswith("11") else "о"
    return f"{date} {preposition} {clock}" if date else f"{preposition} {clock}"


def _report(result: str, fresh: Sequence[view.Session], rest: Sequence[view.Session], matched: Sequence[view.Session],
            started: float, now: float, scope: str, again: str, as_json: bool, hint: str = "",
            elapsed: float = None) -> int:
    code = EXIT_DONE
    elapsed = max(0.0, now - started) if elapsed is None else elapsed
    if as_json:
        print(json.dumps({
            "format": 1, "result": result, "scope": scope, "waited_sec": round(elapsed, 1),
            "events": [dict(session.to_json(), before_wait=bool(session.since and session.since < started
                                                                and session.state != states.CRASHED))
                       for session in fresh],
            "pending": [session.to_json() for session in rest],
        }, ensure_ascii=False, indent=1))
        return code
    lines: List[str] = []
    if result == "event":
        if len(fresh) == 1:
            lines.append(_headline(fresh[0], started, now))
            lines.extend(_details(fresh[0], now))
        else:
            lines.append(f"Подій: {len(fresh)}.")
            for session in fresh:
                lines.append("- " + " ".join([_headline(session, started, now)] + _details(session, now)))
        if any(session.state != states.NEEDS_HUMAN for session in fresh):
            lines.append("Це ще не приймання: відкрий здачу й звір її з дорученням.")
        lines.append(_working_line(rest, now))
    elif result == "timeout":
        lines.append(f"За {view.minutes(elapsed)} подій немає ({scope}).")
        lines.append(_working_line(rest, now))
    else:
        if matched:
            states_text = "; ".join(f"{_name(session)} — {session.label}" for session in matched)
            lines.append(f"Чекати нема на кого ({scope}): ніхто не працює, нових подій немає. Стан: {states_text}.")
        else:
            lines.append(f"Чекати нема на кого ({scope}): сесій немає.")
    if result != "idle" and (rest or result == "timeout"):
        lines.append(f"Чекати далі: agent-workflow wait {again}{hint}.")
    print("\n".join(lines))
    return code
