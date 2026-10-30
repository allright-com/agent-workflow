"""Session start: the role session learns its task paths; a session without a role in a topic gets a hint.

The role text is the same for every launch, so the task, its brief, workdir and delivery come from here.
Outside a topic a session without a role gets nothing: the plugin does not change other work.
"""
from __future__ import annotations

from pathlib import Path
from typing import Optional

from agent_workflow import paths

EVENTS = ("SessionStart",)
ORDER = 70
KIND = "advisory"

ROLE_NAMES = {"manager": "менеджер", "executor": "виконавець", "researcher": "дослідник"}


def handle(event: dict, ctx) -> Optional[dict]:
    if ctx.role is None:
        return no_role(event, ctx)
    lines = [f"Фреймворк роботи з агентами: роль — {ROLE_NAMES[ctx.role]}."]
    if ctx.topic_root is not None:
        lines.append(f"Тема: {ctx.topic_root} (перша сторінка — topic.md).")
    if ctx.task and ctx.topic_root is not None:
        task = paths.TaskPaths(ctx.topic_root, ctx.task) if paths.valid_task_id(ctx.task) else None
        if task is not None:
            lines.append(f"Робота {ctx.task}: доручення {task.brief}; здача {task.delivery}; "
                         f"робоча тека {ctx.workdir or task.workdir}.")
            lines.append(f"Шаблон здачі: {ctx.plugin_root / 'templates' / 'delivery.md'}; що вимагає перевірка здачі — "
                         f"{ctx.plugin_root / 'docs' / 'tools.md'}, розділ «Перевірки».")
    docs = ctx.plugin_root / "docs"
    lines.append(f"Метод і контракти: {docs / 'method.md'}, {docs / 'contracts.md'} — відкривай за потребою.")
    if ctx.nested:
        lines.append("Це вкладена сесія: її запустила інша сесія з тією самою роллю, межі ролі діють і тут.")
    return {"context": "\n".join(lines)}


def no_role(event: dict, ctx) -> Optional[dict]:
    if event.get("source") not in (None, "startup"):
        return None
    cwd = event.get("cwd")
    topic = paths.find_topic(Path(cwd)) if isinstance(cwd, str) and cwd else None
    if topic is None:
        return None
    return {"context": (f"Сесію відкрито в темі {topic} без ролі фреймворку: межі запису й дій назовні не діють. "
                        "Запуск із роллю — `agent-workflow start manager`, `agent-workflow start executor --task <id>` "
                        "чи `agent-workflow start researcher --task <id>`.")}
