from __future__ import annotations

from pathlib import Path

from agent_workflow.records import doc_check
from agent_workflow.records.documents import RecordError, result
from agent_workflow.records.storage import local_path
from agent_workflow.commands.task import actions, localize_help, location_options, output, topic_root


NAME = "doc"
SUMMARY = "перевірити шапки й стани документів теми: topic.md, доручень, здач, актів, сторінок предметів, файлів стану"


def configure(parser):
    choices = actions(parser)
    check = choices.add_parser("check", help="перевірити шапки документів, нічого не змінюючи")
    check.add_argument("files", nargs="+", metavar="<файл>", help="документ теми в UTF-8")
    location_options(check)
    localize_help(parser)


def run(args):
    files = args.files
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
    return output(args, doc_check(files))
