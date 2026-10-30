from __future__ import annotations

import argparse
import importlib
import sys
from pathlib import Path


sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "lib"))


def main():
    parser = argparse.ArgumentParser(description="Перевірка документних команд.", usage="%(prog)s КОМАНДА ДІЯ [ПАРАМЕТРИ]")
    commands = parser.add_subparsers(dest="command", required=True, title="команди", metavar="КОМАНДА")
    for name in ("topic", "task", "doc", "state"):
        module = importlib.import_module("agent_workflow.commands." + name)
        command = commands.add_parser(module.NAME, help=module.SUMMARY)
        module.configure(command)
        command.set_defaults(execute=module.run)
    args = parser.parse_args()
    return args.execute(args)


if __name__ == "__main__":
    raise SystemExit(main())
