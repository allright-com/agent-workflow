from __future__ import annotations

from pathlib import Path

from agent_workflow import live_check
from agent_workflow.records import doc_check
from agent_workflow.records.documents import RecordError, result
from agent_workflow.records.storage import local_path
from agent_workflow.commands.task import actions, localize_help, location_options, output, topic_root


NAME = "doc"
SUMMARY = "перевірити шапки й стани документів теми або форму звірки з живим"


def configure(parser):
    choices = actions(parser)
    check = choices.add_parser("check", help="перевірити шапки документів, нічого не змінюючи")
    check.add_argument("files", nargs="+", metavar="<файл>", help="документ теми в UTF-8")
    location_options(check)
    live = choices.add_parser("live-check", help="перевірити форму файла звірки з живим, не його зміст")
    live.add_argument("file", metavar="<файл>", help="файл звірки в UTF-8; зразок — templates/live-check.md")
    location_options(live)
    localize_help(parser)


def run(args):
    is_live = args.action == "live-check"
    files = [args.file] if is_live else args.files
    if getattr(args, "topic", None) is not None:
        found = topic_root(args)
        if found["code"]:
            return output(args, found)
        root = Path(found["root"])
        try:
            files = [local_path(root, str(Path(path).relative_to(root) if Path(path).is_absolute() else path))
                     for path in files]
        except (RecordError, ValueError) as exc:
            return output(args, result(2, "Шлях документа має лишатися в обраній темі: {}.".format(exc)))
    if is_live:
        ok, problems = live_check.validate(files[0])
        outcome = result(0 if ok else 1,
                         "Форма прийнятна; позначки збігу й прийняті розбіжності вказані. "
                         "Це перевірка форми, а не змісту: живі числа й справжність згоди не перевірено."
                         if ok else "Live-check document format rejected.")
        if problems:
            outcome["errors"] = problems
        return output(args, outcome)
    return output(args, doc_check(files))
