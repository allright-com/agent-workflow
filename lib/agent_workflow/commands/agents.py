"""`agent-workflow agents`: who works, who finished a turn, who waits for a person, from the registry."""
from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter
from typing import List, Sequence

from agent_workflow.registry import store, view
from agent_workflow.words import plural

NAME = "agents"
SUMMARY = "показати стан сесій агентів, зокрема завершені й перервані ходи, запити до людини та аварії"
EXIT_USAGE = 2
EXIT_ENVIRONMENT = 3
LABEL_ORDER = ("працює", "чекає людину", "хід завершено", "хід перервано людиною", "невідомо", "аварія", "сесію закрито")


def configure(parser: argparse.ArgumentParser) -> None:
    parser.epilog = ("Стан видно лише для сесій, де працюють хуки плагіна. Рядок «здача:» лише каже, що файл здачі вже "
                     "є; прийнята здача чи ні, вирішує той, хто приймає. Докладно — docs/agents.md у теці плагіна "
                     "(її показує agent-workflow --version).")
    parser.add_argument("--topic", metavar="<тека>",
                        help="тека теми; типово — тема сесії ролі, а поза нею — найближча тека з topic.md від поточної "
                             "вгору")
    parser.add_argument("--mine", action="store_true", help="лише сесії, які запустила поточна сесія Claude Code")
    parser.add_argument("--all", action="store_true",
                        help="сесії всіх тем, зокрема ті, що закінчились понад добу тому, і вкладені (запущені з Bash "
                             "іншої сесії)")
    parser.add_argument("--stale", type=float, default=view.STALE_MIN, metavar="<хв>",
                        help=f"після скількох хвилин без подій показувати «невідомо» для сесії, чий процес не "
                             f"підтверджено живим; типово — {view.STALE_MIN}")
    parser.add_argument("--json", action="store_true", help="результат у JSON зі сталими англійськими ключами")


def run(args: argparse.Namespace) -> int:
    if args.stale <= 0:
        sys.stderr.write("agent-workflow agents: помилка: --stale має бути більшим за 0.\n")
        return EXIT_USAGE
    now = time.time()
    sessions = view.collect(now=now, stale_min=args.stale)
    topic = None
    if args.mine:
        callers = view.caller_sessions(sessions)
        if not callers:
            sys.stderr.write("agent-workflow agents: помилка: --mine працює лише всередині сесії Claude Code (немає "
                             "CLAUDE_CODE_SESSION_ID). У терміналі запусти без --mine або з --all.\n")
            return EXIT_USAGE
        scope = view.children(sessions, callers)
        title = "Сесій, запущених цією сесією"
    else:
        if args.topic:
            topic = view.current_topic(args.topic)
            if topic is None:
                sys.stderr.write(f"agent-workflow agents: помилка: тему не знайдено: у {args.topic} немає topic.md з "
                                 "kind: topic у шапці. Перейди в теку теми, вкажи --topic <тека> або створи тему: "
                                 "agent-workflow topic init.\n")
                return EXIT_ENVIRONMENT
        elif not args.all:
            topic = view.current_topic()
        scope = [session for session in sessions if topic is None or view.same_path(session.topic, topic)]
        title = f"Сесій у темі {topic.name}" if topic else "Сесій у всіх темах"
    shown = [session for session in scope
             if args.all or (view.recent(session, now) and (args.mine or not session.nested))]
    hidden = len(scope) - len(shown)
    if args.json:
        print(json.dumps({"format": 1, "generated_at": store.iso(now),
                          "scope": {"topic": str(topic) if topic else None, "mine": bool(args.mine), "all": bool(args.all)},
                          "registry": str(store.sessions_dir()), "hidden": hidden,
                          "sessions": [session.to_json() for session in shown]}, ensure_ascii=False, indent=1))
        return 0
    print(render(shown, title, hidden, topic, now))
    return 0


def summary(sessions: Sequence[view.Session]) -> str:
    counts = Counter(session.label for session in sessions)
    return "; ".join(f"{label}: {counts[label]}" for label in LABEL_ORDER if counts.get(label))


def hidden_line(hidden: int) -> str:
    return (f"Ще {plural(hidden, 'сесію', 'сесії', 'сесій')} сховано (закінчились понад добу тому чи вкладені) — "
            "покаже agent-workflow agents --all.")


def render(sessions: Sequence[view.Session], title: str, hidden: int, topic, now: float) -> str:
    if not sessions:
        lines = [f"{title}: немає."]
        if hidden:
            lines.append(hidden_line(hidden))
        lines.append(f"Реєстр: {store.sessions_dir()}")
        return "\n".join(lines)
    lines = [f"{title}: {len(sessions)} ({summary(sessions)}).", ""]
    rows: List[List[str]] = [["роль", "робота", "стан", "відколи", "тека", "сесія"]]
    notes: List[List[str]] = [[]]
    for session in sessions:
        since = view.local_time(session.since, now)
        if session.since:
            since += f", {view.minutes(now - session.since)}"
        where = session.workdir or session.cwd
        rows.append([session.role_word, session.task or "—", session.label, since,
                     view.short_path(where, str(topic) if topic else session.topic), session.short_id])
        notes.append(row_notes(session, topic, now))
    widths = [max(len(row[column]) for row in rows) for column in range(len(rows[0]))]
    for row, extra in zip(rows, notes):
        lines.append("  ".join(cell.ljust(width) for cell, width in zip(row, widths)).rstrip())
        lines.extend("    " + text for text in extra)
    if hidden:
        lines.append("")
        lines.append(hidden_line(hidden))
    return "\n".join(lines)


def row_notes(session: view.Session, topic, now: float) -> List[str]:
    found = []
    if session.note:
        found.append(session.note)
    if session.delivery is not None:
        base = str(topic) if topic else session.topic
        found.append(f"здача: {view.short_path(str(session.delivery), base)} "
                     f"(змінено {view.local_time(session.delivery_mtime, now)})")
    return found
