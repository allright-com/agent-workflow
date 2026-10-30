from __future__ import annotations

from agent_workflow.records import state_new, state_path
from agent_workflow.commands.task import actions, localize_help, location_options, mutation_options, output, state_name, topic_root


NAME = "state"
SUMMARY = "створити файл стану сесії або знайти його"


def configure(parser):
    location_options(parser)
    choices = actions(parser)
    for action, description in (("new", "створити файл стану в records/state/ із шаблону"),
                                ("path", "показати повний шлях до файла стану")):
        command = choices.add_parser(action, help=description)
        command.add_argument("--name", metavar="<імʼя>",
                             help="імʼя файла стану; типово — ID сесії з AW_SESSION_ID, без нього — session")
        if action == "new":
            mutation_options(command)
        else:
            location_options(command)
    localize_help(parser)


def run(args):
    found = topic_root(args)
    if found["code"]:
        return output(args, found)
    name = state_name(args)
    outcome = state_new(found["root"], name, args.op_id, args.expect_rev) if args.action == "new" else state_path(found["root"], name)
    return output(args, outcome)
