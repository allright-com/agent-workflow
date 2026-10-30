from __future__ import annotations

from pathlib import Path

from agent_workflow.records import topic_init, topic_status
from agent_workflow.commands.task import actions, localize_help, location_options, mutation_options, output, topic_root


NAME = "topic"
SUMMARY = "створити тему або показати її стан"


def configure(parser):
    location_options(parser)
    choices = actions(parser)
    initialize = choices.add_parser("init", help="створити тему: topic.md і теки current/, records/, work/, input/")
    initialize.add_argument("directory", nargs="?", default=".", metavar="<тека>",
                            help="тека нової теми; типово — поточна")
    initialize.add_argument("--title", required=True, metavar="<назва>", help="назва теми")
    initialize.add_argument("--owner", required=True, metavar="<господар>", help="господар теми: хто її веде")
    initialize.add_argument("--prefix", default="task", metavar="<префікс>",
                            help="префікс ID робіт: report дає report-1, report-2…; типово — task")
    mutation_options(initialize)
    for action in initialize._actions:
        if "--topic" in action.option_strings:
            action.help = "те саме, що <тека>, і має перевагу над нею"
    status = choices.add_parser("status", help="показати доручення за станами й файли стану")
    location_options(status)
    localize_help(parser)


def run(args):
    if args.action == "init":
        typed = getattr(args, "topic", None) or args.directory
        root = Path(typed).resolve()
        outcome = topic_init(root, args.title, args.owner, args.prefix, args.op_id, args.expect_rev)
        if not outcome["code"] and root != Path.cwd().resolve():
            outcome["message"] = "{} в {}: topic.md і теки current/, records/, work/, input/.".format(
                outcome["message"].rstrip("."), typed.rstrip("/") + "/")
            outcome["next_step"] = "перейди в {} і {}".format(typed.rstrip("/") + "/", outcome["next_step"])
    else:
        found = topic_root(args)
        outcome = found if found["code"] else topic_status(found["root"])
    return output(args, outcome)
