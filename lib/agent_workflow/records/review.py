"""Review rounds recorded in task briefs."""
from __future__ import annotations

import re
from collections import defaultdict
from datetime import datetime

from ..paths import valid_task_id
from .criteria import prose_lines
from .documents import FILLER, RecordError, check_document, result

KINDS = "Вид роботи за ревʼю"
SUBJECT = "Предмет ревʼю"
HUMAN_WORD = "Слово людини"
REVIEW_FIELDS = {KINDS, SUBJECT, HUMAN_WORD}
APOSTROPHES = str.maketrans("’'", "ʼʼ")
FIELD = re.compile(r"^ {0,3}([^:]+):[ \t]*(.*)$")
WORD = re.compile(r"«([^«»]+)»\s+\(([0-9]{2}\.[0-9]{2} [0-9]{2}:[0-9]{2})\)")
EMPTY_WORD = re.compile(r"""[\s.…"'‘’“”„ʼ]+""")
GITHUB_PULL = re.compile(r"https://github\.com/([a-z0-9-]+)/([a-z0-9_.-]+)/pull/([0-9]+)/?")
SHORT_PULL = re.compile(r"([a-z0-9-]+)/([a-z0-9_.-]+)#([0-9]+)")
INDEX_ENTRY = re.compile(r"^-[ \t]+\[.*<!-- agent-workflow:task:([^ ]+) -->[ \t]*$")


def review_fields(text):
    fields = defaultdict(list)
    for _, line in prose_lines(text):
        if (match := FIELD.fullmatch(line)) and (label := match[1].translate(APOSTROPHES)) in REVIEW_FIELDS:
            fields[label].append(match[2].strip())
    return fields


def review_subject(fields):
    kinds = fields[KINDS]
    if not kinds or kinds == ["повторний прохід"] or kinds == ["звичайна робота"]:
        return None
    if kinds != ["виправлення"]:
        raise RecordError('Залиши один рядок "Вид роботи за ревʼю:" зі значенням "виправлення", '
                          '"повторний прохід" або "звичайна робота".')
    subjects = fields[SUBJECT]
    if len(subjects) != 1 or not subjects[0] or subjects[0].startswith("—") or FILLER.search(subjects[0]):
        raise RecordError('Для виправлення заповни один рядок "Предмет ревʼю:" сталим посиланням або ID роботи.')
    value = subjects[0]
    pull = GITHUB_PULL.fullmatch(value.lower()) or SHORT_PULL.fullmatch(value.lower())
    if pull:
        owner, repository, number = pull.groups()
        return f"{owner}/{repository.removesuffix('.git')}#{number.lstrip('0') or '0'}"
    return value


def valid_human_word(values):
    match = WORD.fullmatch(values[0]) if len(values) == 1 else None
    if not match or EMPTY_WORD.fullmatch(match[1]) or FILLER.search(match[1]):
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
    subject = review_subject(fields)
    if subject is None:
        return result()
    checked = check_document(text, "brief", task_id + "-brief")
    if checked["code"]:
        return checked
    if valid_human_word(fields[HUMAN_WORD]):
        return result()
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
        try:
            other_subject = review_subject(review_fields(other["body"]))
        except RecordError:
            continue
        if other_subject == subject:
            rounds.append(name)
            if len(rounds) == 3:
                break
    if len(rounds) < 3:
        return result()
    return result(1, f"Для ревʼю {subject} уже є три кола виправлень ({', '.join(rounds)}). "
                  "Після третього кола постав людині одне питання — звузити обіцянку чи змінити спосіб? "
                  "Запиши її відповідь одним рядком Слово людини: «…» (ДД.ММ ГГ:ХХ).")
