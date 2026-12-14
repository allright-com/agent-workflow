"""Review rounds recorded in task briefs."""
from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime

from ..paths import valid_task_id
from .criteria import prose_lines
from .documents import (RecordError, check_document, meaningful_human_reply, normalize_record_name,
                        placeholders, result, undecorated_record_name)

KINDS = "Вид роботи за ревʼю"
SUBJECT = "Предмет ревʼю"
HUMAN_WORD = "Слово людини"
OWNER_WORD = "Слово власника"
FIELD_FORMS = {
    KINDS: "виправлення",
    SUBJECT: "report-12",
    "PR": "team/reports#8",
    "Ревʼю дослівно": "«Підсумок повторює рядок»",
    "Розбір зауваження": "review.md",
    HUMAN_WORD: "«ОК» (14.02 10:15)",
    OWNER_WORD: "«ОК» (14.02 10:15)",
}
FIELD_NAMES = {name.casefold().replace("ʼ", ""): name for name in FIELD_FORMS}
WORD = re.compile(r"«(.*)»\s+\(([0-9]{2}\.[0-9]{2} [0-9]{2}:[0-9]{2})\)")
GITHUB_PULL = re.compile(r"https://github\.com/([a-z0-9-]+)/([a-z0-9_.-]+)/pull/([0-9]+)/?")
SHORT_PULL = re.compile(r"([a-z0-9-]+)/([a-z0-9_.-]+)#([0-9]+)")
INDEX_ENTRY = re.compile(r"^-[ \t]+\[.*<!-- agent-workflow:task:([^ ]+) -->[ \t]*$")


@dataclass(frozen=True)
class ReviewField:
    value: str
    line: int
    exact: bool


def review_fields(text):
    fields = defaultdict(list)
    for number, line in prose_lines(text):
        label, colon, value = line.partition(":")
        plain = undecorated_record_name(label).casefold().replace("ʼ", "")
        if plain in FIELD_NAMES:
            name = FIELD_NAMES[plain]
            exact = bool(colon and not label[0].isspace() and normalize_record_name(label) == name)
            fields[name].append(ReviewField(value.strip(), number, exact))
    return fields


def check_field_forms(fields):
    defect = min(((field.line, name) for name, values in fields.items() for field in values if not field.exact),
                 default=None)
    if defect is not None:
        number, name = defect
        raise RecordError(f'Не розпізнано поле "{name}:" у рядку {number}. '
                          f'Почни рядок так: `{name}: {FIELD_FORMS[name]}`. Підстав свої дані.')


def subject_key(value):
    pull = GITHUB_PULL.fullmatch(value.lower()) or SHORT_PULL.fullmatch(value.lower())
    if pull:
        owner, repository, number = pull.groups()
        return f"{owner}/{repository.removesuffix('.git')}#{number.lstrip('0') or '0'}"
    return value


def review_subject(fields):
    kinds = fields.get(KINDS, [])
    values = [field.value for field in kinds]
    if set(fields) <= {"PR"} or values in (["повторний прохід"], ["звичайна робота"]):
        return None
    if values != ["виправлення"]:
        number = kinds[-1].line if kinds else min(field.line for group in fields.values() for field in group)
        raise RecordError(f'Не розпізнано вид роботи за ревʼю в рядку {number}. Залиши один рядок '
                          '"Вид роботи за ревʼю:" зі значенням "виправлення", "повторний прохід" або "звичайна робота".')
    subjects = fields.get(SUBJECT, [])
    if len(subjects) != 1:
        raise RecordError('Для виправлення заповни один рядок "Предмет ревʼю:" сталим посиланням або ID роботи.')
    value = subjects[0].value
    if not value or value.startswith("—") or any(placeholders(value)):
        raise RecordError(f'Не розпізнано "Предмет ревʼю:" у рядку {subjects[0].line}. '
                          'Заповни поле сталим посиланням або ID роботи.')
    return subject_key(value)


def valid_human_word(value):
    match = WORD.fullmatch(value)
    if not match or not meaningful_human_reply(match[1]):
        return False
    try:
        datetime.strptime("2000." + match[2], "%Y.%d.%m %H:%M")
    except ValueError:
        return False
    return True


def task_order(task_id):
    prefix, _, suffix = task_id.rpartition("-")
    number = suffix.lstrip("0")
    return len(number), number, prefix, task_id


def earlier_tasks(snapshot, task_id):
    names = {name for name in snapshot.names("records") if valid_task_id(name)}
    current_order = task_order(task_id)
    by_number = sorted((name for name in names if task_order(name) < current_order), key=task_order)
    topic = snapshot.read("topic.md", "topic")
    indexed = list(dict.fromkeys(match[1] for _, line in prose_lines(topic["body"])
                                 if (match := INDEX_ENTRY.match(line)) and match[1] in names))
    if task_id not in indexed:
        return by_number
    # The topic index inserts each new task at the top, even after a prefix change.
    earlier = indexed[indexed.index(task_id) + 1:]
    unindexed = names.difference(indexed)
    manual = [name for name in by_number if name in unindexed]
    return list(reversed(earlier)) + manual


def check_review_rounds(snapshot, task_id, text):
    fields = review_fields(text)
    check_field_forms(fields)
    subject = review_subject(fields)
    if subject is None:
        return result()
    checked = check_document(text, "brief", task_id + "-brief")
    if checked["code"]:
        return checked
    words = sorted(((field.line, name, field.value) for name in (HUMAN_WORD, OWNER_WORD)
                    for field in fields.get(name, [])))
    valid_word = len(words) == 1 and valid_human_word(words[0][2])
    rounds = []
    for name in earlier_tasks(snapshot, task_id):
        relative = f"records/{name}/brief.md"
        try:
            raw, _ = snapshot.raw(relative)
        except (FileNotFoundError, NotADirectoryError):
            continue
        other = check_document(raw.decode("utf-8"), "brief", name + "-brief")
        if other["code"] or other["header"]["status"] == "cancelled":
            continue
        other_fields = review_fields(other["text"])
        if not any(subject_key(field.value) == subject
                   or (not field.exact and subject_key(field.value.strip("*_` \t")) == subject)
                   for field in other_fields.get(SUBJECT, [])):
            continue
        try:
            check_field_forms(other_fields)
            if review_subject(other_fields) == subject:
                rounds.append(name)
        except RecordError as error:
            return result(1, f"Підрахунок кіл ревʼю зупинено на `{relative}`. {error}")
    if valid_word:
        return result()
    problems = []
    if words:
        number, name, _ = words[-1]
        problems.append(f'Не розпізнано "{name}:" у рядку {number}. Запиши одне рішення, '
                        f'наприклад `{name}: {FIELD_FORMS[name]}`, з дослівною відповіддю людини й часом.')
    if len(rounds) >= 3:
        problems.append(f"Для ревʼю {subject} уже є три кола виправлень ({', '.join(rounds[:3])}). "
                        "Після третього кола постав людині одне питання — звузити обіцянку чи змінити спосіб? "
                        "Запиши її відповідь одним рядком Слово людини: «…» (ДД.ММ ГГ:ХХ).")
    return result(1, " ".join(problems)) if problems else result()
