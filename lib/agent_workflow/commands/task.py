from __future__ import annotations

import argparse
import json
import os
import types
from pathlib import Path

from agent_workflow.cli import Formatter, Parser
from agent_workflow.records import task_check, task_new, task_transition, topic_status

from agent_workflow.records.documents import RecordError, lower_first, result
from agent_workflow.records.storage import discover_topic, recover


STATUS_LABELS = {"ready": "Готові до видачі", "running": "У роботі", "submitted": "Здачу подано",
                 "closed": "Прийнято", "cancelled": "Скасовано"}
CHECK_LABELS = {"verified": "звірено", "failed": "не пройдено", "unverified": "не звірено"}


def localize_help(parser):
    """Ukrainian help and usage errors, also for a parser created outside the dispatcher (the test runner)."""
    parser.formatter_class = Formatter
    parser.error = types.MethodType(Parser.error, parser)
    parser._positionals.title = "аргументи"
    parser._optionals.title = "параметри"
    for action in parser._actions:
        if isinstance(action, argparse._HelpAction):
            action.help = "показати довідку й вийти"
        if isinstance(action, argparse._SubParsersAction):
            for child in action.choices.values():
                localize_help(child)


def actions(parser):
    return parser.add_subparsers(dest="action", required=True, title="дії", metavar="<дія>", parser_class=Parser)


def location_options(parser):
    parser.add_argument("--topic", default=argparse.SUPPRESS, metavar="<тека>",
                        help="тека теми; типово — найближча тека з topic.md від поточної вгору")
    parser.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                        help="результат у JSON зі сталими англійськими ключами")


def mutation_options(parser):
    location_options(parser)
    parser.add_argument("--op-id", metavar="<ключ>",
                        help="твоя назва операції: повтор із тією самою назвою повертає попередній результат без нової дії")
    parser.add_argument("--expect-rev", metavar="<sha256>",
                        help="sha256 документа, який ти прочитав перед зміною: доручення — для дій над роботою, topic.md "
                             "— для решти; якщо файл відтоді змінився, нічого не буде записано")


def topic_root(args):
    try:
        found = discover_topic(Path.cwd(), getattr(args, "topic", None))
    except RecordError as exc:
        found = result(exc.code, str(exc))
    except OSError:
        found = result(2, "Не вдалося прочитати теку теми.")
    return found


def state_name(args):
    return getattr(args, "name", None) or os.environ.get("AW_SESSION_ID") or "session"


def output(args, outcome, view="topic"):
    if getattr(args, "json", False):
        print(json.dumps(outcome, ensure_ascii=False, sort_keys=True))
        return outcome["code"]
    print(outcome["message"])
    for item in outcome.get("errors", []):
        if isinstance(item, dict):
            print("  - {}: {}".format(item.get("path", ""), lower_first(item["message"])))
        else:
            print("  - {}".format(item))
    for item in outcome.get("findings", []):
        print("  Знахідка — " + item)
    for item in outcome.get("documents", []):
        print("  {}: {}".format(item["path"], lower_first(item.get("message", "шапка дійсна"))))
    for item in outcome.get("checks", []):
        print("  " + check_line(item))
    for item in outcome.get("warnings", []):
        print("  Попередження — критерій {}: {}".format(item["id"], item["message"]))
    if "by_status" in outcome:
        status_lines(outcome, view)
    if outcome.get("written"):
        print("Записано: " + written_text(outcome["written"]))
    if outcome.get("scope"):
        print(outcome["scope"])
    if outcome.get("next_step"):
        print("Далі: " + outcome["next_step"])
    return outcome["code"]


def check_line(item):
    line = "Критерій {}: {}".format(item["id"], CHECK_LABELS[item["status"]])
    if item["status"] == "failed":
        line += " — очікувалось {}".format(item.get("expected"))
        if "actual" in item:
            line += ", вивід {}".format(item["actual"])
        return line + "."
    if item["status"] != "verified":
        line += " — " + item["message"].rstrip(".")
    if "actual" in item:
        line += "; вивід {}".format(item["actual"])
    control = item.get("control") or {}
    if "actual" in control:
        line += "; позитивний контроль — {}".format(control["actual"])
    return line + "."


def status_lines(outcome, view):
    groups = [(STATUS_LABELS[status], identifiers) for status, identifiers in outcome["by_status"].items() if identifiers]
    if not groups:
        print("  Доручень ще немає.")
    for label, identifiers in groups:
        print("  {}: {}".format(label, ", ".join(identifiers)))
    if outcome["returned"]:
        print("  Повернені на доробку: {}".format(", ".join(outcome["returned"])))
    if outcome["without_delivery"]:
        print("  У роботі без здачі: {}".format(", ".join(outcome["without_delivery"])))
    if view == "topic":
        states = ["records/state/" + Path(item["path"]).name for item in outcome["states"]]
        print("Файли стану: {}".format(", ".join(states) or "немає"))


def written_text(paths):
    """Documents by name; the decision history as its folder; the operation journal is left to --json."""
    documents = [path for path in paths if "/history/" not in path and not path.startswith("records/.operations/")]
    history = sorted({path.split("/history/")[0] + "/history/" for path in paths if "/history/" in path})
    text = ", ".join(documents)
    if history:
        text += "; історія рішень — {}".format(", ".join(history))
    return text


NAME = "task"
SUMMARY = "видати доручення, перевірити здачу й записати рішення про неї"
TRANSITION_HELP = (
    ("start", "позначити початок роботи (ready → running)"),
    ("submit", "подати здачу (→ submitted)"),
    ("accept", "прийняти здачу й закрити роботу (submitted → closed)"),
    ("return", "повернути на доробку (submitted → running)"),
    ("cancel", "скасувати роботу, зберігши зроблене (→ cancelled)"),
)


def configure(parser):
    location_options(parser)
    choices = actions(parser)
    create = choices.add_parser("new", help="створити доручення й робочу теку")
    create.add_argument("title", metavar="<назва>", help="назва доручення")
    create.add_argument("--owner", metavar="<відповідальний>", help="відповідальний за доручення; типово — господар теми")
    mutation_options(create)
    check = choices.add_parser("check", help="перевірити форму й межу кіл ревʼю, а з --delivery — ще й форму здачі")
    check.add_argument("task_id", metavar="<id>", help="ID роботи, наприклад report-1")
    check.add_argument("--delivery", action="store_true",
                       help="ще й перевірити форму здачі: чи на кожен критерій доручення є доказ")
    check.add_argument("--run", action="store_true",
                       help="ще й виконати ті перевірки критеріїв, які команда вміє сама: grep -c, test -f, test -e, "
                            "wc -l, ls | wc -l")
    location_options(check)
    recovery = choices.add_parser("recover", help="припинити решту незавершеного запису, зберігши зроблене")
    mutation_options(recovery)
    recovery.add_argument("--abandon", action="store_true", required=True, help="зберегти файли й припинити решту запису")
    recovery.add_argument("--reason", required=True, metavar="<причина>", help="чому решту запису припинено; йде в архів")
    for action, description in TRANSITION_HELP:
        command = choices.add_parser(action, help=description)
        command.add_argument("task_id", metavar="<id>", help="ID роботи, наприклад report-1")
        mutation_options(command)
        if action == "accept":
            command.add_argument("--evidence", required=True, metavar="<докази>",
                                 help="що прочитано й перевірено повторно, а що лишилось неперевіреним; іде в акт "
                                      "приймання")
            command.add_argument("--updated", metavar="<сторінка>",
                                 help="сторінка предмета current/<назва>.md, яку ти оновив після приймання; іде в акт")
        if action == "return":
            command.add_argument("--reason", required=True, metavar="<причина>", help="що виправити; іде в акт")
        if action == "cancel":
            command.add_argument("--reason", required=True, metavar="<причина>", help="чому роботу скасовано")
            command.add_argument("--authority", required=True, metavar="<повноваження>",
                                 help="хто дозволив скасувати і де це записано")
    listing = choices.add_parser("list", help="показати доручення за станами")
    location_options(listing)
    localize_help(parser)


def run(args):
    found = topic_root(args)
    if found["code"]:
        return output(args, found)
    root = found["root"]
    if args.action == "recover":
        outcome = recover(root, args.reason, args.op_id, args.expect_rev)
    elif args.action == "new":
        outcome = task_new(root, args.title, args.owner, args.op_id, args.expect_rev)
    elif args.action == "check":
        outcome = task_check(root, args.task_id, args.delivery, args.run)
    elif args.action == "list":
        outcome = topic_status(root)
        if not outcome["code"]:
            outcome["message"] = "Доручення за станами:"
        return output(args, outcome, view="tasks")
    else:
        outcome = task_transition(root, args.task_id, args.action, evidence=getattr(args, "evidence", None),
                                  reason=getattr(args, "reason", None), authority=getattr(args, "authority", None),
                                  updated=getattr(args, "updated", None), op_id=args.op_id, expect_rev=args.expect_rev)
    return output(args, outcome)
