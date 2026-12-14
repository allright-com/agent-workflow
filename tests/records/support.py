from __future__ import annotations

import json
import sys
from itertools import product
from pathlib import Path


sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "lib"))

from agent_workflow.records.documents import check_document, render_template


REPO = Path(__file__).resolve().parents[2]
RUNNER = Path(__file__).with_name("runner.py")
APOSTROPHES = "'‘’ʼʻ`´′"
COLON_SPACES = ("", " ", "  ", "\t")


def placeholder_replies():
    invisible = ("", "\u200b", "\u200c", "\u200d", "\u2060", "\ufeff", "\u00ad")
    placeholders = ("", " … ", "...", "—", "–", "-", "_", "?", '“”', "_ . ? —",
                    "<її дослівні слова>", "її дослівні слова", "<точні слова>", "точні слова", "<>")
    for mark, placeholder in product(invisible, placeholders):
        yield mark + mark.join(placeholder) + mark
    brackets = (("", ""), ("[", "]"), ("(", ")"), ("{", "}"), ("（", "）"), ("[(", ")]"))
    for (left, right), words, punctuation, mark, selector in product(
            brackets, ("", "…", "⋯", "...", "А", "42"), ("", "!?—"),
            ("", "\u034f", "\u0301"), ("", "\ufe0f", "\U000e0100")):
        if left or words not in ("А", "42"):
            yield punctuation + mark + left + words + selector + right
    yield from ("+\ufe0f", "+\u200b", "її дослівні слова\u034f")


def fill_brief(root, task_id):
    root = Path(root)
    path = root / "records" / task_id / "brief.md"
    parsed = check_document(path.read_text(encoding="utf-8"))
    assert parsed["code"] == 0, parsed
    header = render_template("---\n---\n", parsed["header"])
    body = """# Доручення {task_id}: перевірка тексту

Тема: [перша сторінка](../../topic.md); корінь даних: ../..; робоча тека: work/{task_id}/.
Здача: records/{task_id}/delivery.md; приймає відповідальний за тему за навчальним делегуванням.

## Мотив

Навчальна потреба: перевірити наявність одного рядка у файлі; джерело — цей навчальний сценарій.

## Читач

Учасник навчальної перевірки; відкриває текстовий результат.

## Що зробити

Записати один рядок у work/{task_id}/result.txt.

## Що на виході

Текстовий файл result.txt і здача з версією sample-1. CI немає; перевірки названо нижче.

## Заборонено

Дії назовні та зміни поза робочою текою.

## Критерій приймання

C1. `grep -c '^рядок$' 'work/{task_id}/result.txt'` → 1.

C2. `grep -c 'помилка' 'work/{task_id}/result.txt'` → 0.
Позитивний контроль: `grep -c '^рядок$' 'work/{task_id}/result.txt'` → 1.
""".format(task_id=task_id)
    path.write_text(header + body, encoding="utf-8")


def write_delivery(root, task_id):
    root = Path(root)
    artifact = root / "work" / task_id / "result.txt"
    artifact.write_text("рядок\n", encoding="utf-8")
    template = (REPO / "templates/delivery.md").read_text(encoding="utf-8")
    fields = {"kind": "delivery", "format": "1", "id": task_id + "-delivery", "owner": "task-worker", "status": "submitted"}
    text = render_template(template, fields, {
        "<що готово, чого немає, що змінилося для читача>": "Навчальний текст готовий; читач має один потрібний рядок. Реального пілоту не було.",
        "<brief-id і посилання>": task_id + "-brief, [доручення](brief.md)", "<task-id>": task_id, "<тека теми>": "../..",
        "<шлях до результату>": "work/" + task_id + "/result.txt",
        "<контрольна сума чи версія: «cksum 2102693323 509», «sha256 …» чи «версія 1.2»>": "версія sample-1",
        "<коміт, стан дерева та патч; або чому не застосовується>": "Це навчальна робота з текстом, програмного коду немає",
        "<зміна поведінки й де її побачити>": "Файл result.txt містить один потрібний рядок",
        "<невиконане й причина; або чому доручення виконано повністю>": "Усі кроки навчального доручення виконано",
        "<неперевірене, причина й наступна дія>": "Користь для реального читача; це навчальна перевірка",
        "<факт, джерело й кому передати; без самовільного розширення роботи>": "Знахідок немає; інших джерел не досліджували",
    }, template_name="templates/delivery.md")
    start = text.index("Для кожного критерію з доручення окремо:")
    end = text.index("## Чого не перевірено", start)
    text = text[:start] + "C1: grep -c у корені теми → 1. Наслідок: result.txt збережено з потрібним рядком. Межа: лише навчальний файл.\n\nC2: пошук названої помилки → 0. Наслідок: пошук знаходить відомий рядок. Межа: інші помилки не шукали.\nПозитивний контроль: `grep -c '^рядок$' 'work/{task_id}/result.txt'`\n```text\n1\n```\n\n".format(task_id=task_id) + text[end:]
    (root / "records" / task_id / "delivery.md").write_text(text, encoding="utf-8")


def verify_e2e(root, logs):
    root, logs = Path(root), Path(logs)
    brief = check_document((root / "records/task-1/brief.md").read_text(encoding="utf-8"))
    assert brief["header"]["status"] == "closed", brief
    act = check_document((root / "records/task-1/acceptance.md").read_text(encoding="utf-8"))
    assert act["header"]["status"] == "accepted", act
    events = [json.loads(path.read_text(encoding="utf-8")) for path in sorted((root / "records/task-1/history").glob("*.json"))]
    assert [event["action"] for event in events] == ["start", "submit", "return", "submit", "accept"], events
    assert len(list((root / "records").glob("task-*/brief.md"))) == 1
    assert json.loads((logs / "e2e-step-2.log").read_text(encoding="utf-8")) == json.loads((logs / "e2e-step-3.log").read_text(encoding="utf-8"))
    assert (root / "work/task-1/result.txt").read_text(encoding="utf-8") == "рядок\n"


if __name__ == "__main__":
    action, root, value = sys.argv[1:]
    {"fill": fill_brief, "delivery": write_delivery, "verify": verify_e2e}[action](root, value)
