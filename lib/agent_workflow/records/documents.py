from __future__ import annotations

import hashlib
import json
import re
import unicodedata


STATUSES = {
    "topic": ("active", "closed", "superseded"),
    "subject": ("active", "closed", "superseded"),
    "brief": ("ready", "running", "submitted", "closed", "cancelled"),
    "delivery": ("submitted",),
    "acceptance": ("accepted", "returned"),
    "state": ("active", "waiting", "closed"),
}
FIELDS = ("kind", "format", "id", "owner", "status")
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*\Z")
RECORD_APOSTROPHES = str.maketrans(dict.fromkeys("'‘’ʼʻ`´′", "ʼ"))
LIST_MARKER = re.compile(r"(?:[-*+>]|[0-9]+[.)])[^\S\r\n]+")
ANGLE_FIELD = re.compile(r"<[^<>\n]*>")
MAIL_ATOM = r"[\w!#$%&'*+=?^`{|}~-]+"
DOMAIN_LABEL = r"[^\W_](?:(?:[^\W_]|-)*[^\W_])?"
MAIL_ADDRESS = rf"<{MAIL_ATOM}(?:\.{MAIL_ATOM})*@(?:{DOMAIN_LABEL}\.)+(?=[^\W\d_]){DOMAIN_LABEL}>"
SIGNER = r"[^\W\d_][\w.'’ʼ-]*"
SIGNATURE = re.compile(rf"(?:Автор|Співавтор):[ \t]+{SIGNER}(?:[ \t]+{SIGNER})*[ \t]+{MAIL_ADDRESS}[ \t]*")
REPLY_MARKS = "….—–-_?\"'‘’“”„ʼʻ`´′«»"
REPLY_PROMPTS = {"".join(prompt.split()) for prompt in ("її дослівні слова", "точні слова")}


def normalize_record_name(value):
    name = unicodedata.normalize("NFC", value).translate(RECORD_APOSTROPHES)
    return re.sub(r" *: *", ":", " ".join(name.split()))


def undecorated_record_name(value):
    """Recognize the name of a malformed field for diagnostics."""
    value = value.lstrip()
    while (marker := LIST_MARKER.match(value)):
        value = value[marker.end():]
    return normalize_record_name(re.sub(r"[*_`]", "", value))


def placeholders(text, *, allow_signature=False):
    if not (allow_signature and SIGNATURE.fullmatch(text)):
        yield from ANGLE_FIELD.finditer(text)


def without_unicode_formatting(value):
    return "".join(char for char in value if unicodedata.category(char) != "Cf")


def meaningful_human_reply(value):
    """Check the reply for template filler while retaining the original quote."""
    if value.strip() == "+":
        return True
    visible = without_unicode_formatting(value)
    content = "".join(char for char in visible.casefold() if not char.isspace()
                      and not unicodedata.category(char).startswith("M")).strip(REPLY_MARKS)
    if content in REPLY_PROMPTS or any(placeholders(visible)):
        return False
    depth = 0
    for char in visible:
        category = unicodedata.category(char)
        if category == "Ps":
            depth += 1
        elif category == "Pe":
            depth = max(0, depth - 1)
        elif depth == 0 and category[0] in "LN" and char not in REPLY_MARKS:
            return True
    return False


class RecordError(Exception):
    def __init__(self, message, code=1):
        super().__init__(message)
        self.code = code


def result(code=0, message="Перевірку пройдено.", **data):
    return {"code": code, "message": message, **data}


def lower_first(message):
    """A message joined after a colon starts lowercase, but an abbreviation such as «ID» stays."""
    return message if message[:2].isupper() else message[:1].lower() + message[1:]


def revision(content):
    if isinstance(content, str):
        content = content.encode("utf-8")
    return hashlib.sha256(content).hexdigest()


def parse_document(text):
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        return result(1, "Немає шапки: перший рядок файла має бути ---.")
    end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    if end is None:
        return result(1, "Шапку не закрито рядком ---.")
    header = {}
    for line in lines[1:end]:
        if not line.strip():
            continue
        match = re.fullmatch(r"([A-Za-z][A-Za-z0-9_-]*):\s*(.*?)\s*", line.rstrip("\r\n"))
        if not match:
            return result(1, "У шапці дозволено лише рядки «ключ: значення».")
        key, value = match.groups()
        if key in header:
            return result(1, "Поле шапки повторено: {}.".format(key))
        try:
            if value.startswith('"'):
                value = json.loads(value)
                if not isinstance(value, str):
                    raise ValueError()
            elif value.startswith("'"):
                if not re.fullmatch(r"'(?:[^']|'')*'", value):
                    raise ValueError()
                value = value[1:-1].replace("''", "'")
            elif not value or value[0] in "[{>|&*!" or " #" in value:
                raise ValueError()
        except (ValueError, json.JSONDecodeError):
            return result(1, "Поле шапки {} має недійсне значення: порожнє або схоже на список чи інший складний YAML — "
                             "візьми значення в лапки.".format(key))
        header[key] = value
    return result(header=header, body="".join(lines[end + 1:]), text=text,
                  revision=revision(text))


def check_document(text, kind=None, document_id=None):
    parsed = parse_document(text)
    if parsed["code"]:
        return parsed
    header = parsed["header"]
    # An unknown format must never reach a writer, even with missing fields.
    if "format" in header and header["format"] != "1":
        return result(2, "Невідома версія формату (format: {}); файл не змінено.".format(header["format"]))
    for key in FIELDS:
        if not header.get(key) or any(placeholders(header[key])):
            return result(1, "Заповни поле шапки {}.".format(key))
    if header["kind"] not in STATUSES:
        return result(1, "Невідомий вид документа {}.".format(header["kind"]))
    if header["status"] not in STATUSES[header["kind"]]:
        return result(1, "Документ виду {} не має стану {}; можна: {}.".format(
            header["kind"], header["status"], ", ".join(STATUSES[header["kind"]])))
    if not IDENTIFIER.fullmatch(header["id"]):
        return result(1, "ID документа може містити лише латинські літери, цифри, крапку, дефіс і підкреслення й має "
                         "починатися з літери чи цифри.")
    if kind and header["kind"] != kind:
        return result(1, "Потрібен документ виду {}.".format(kind))
    if document_id and header["id"] != document_id:
        return result(1, "Команда очікує ID у формі <task-id>-<kind>: для цього файла потрібен {}, а в шапці {}. "
                         "Наприклад, report-1-brief і report-1-delivery для роботи report-1.".format(
                             document_id, header["id"]))
    body = parsed["body"]
    if header["kind"] == "brief" and header["status"] == "closed":
        if not re.search(r"\[[^\]]+\]\([^\n)]*acceptance[^\n)]*\)", body):
            return result(1, "Закрите доручення має посилатися на акт приймання.")
    if header["kind"] == "brief" and header["status"] == "cancelled":
        if not re.search(r"\[[^\]]+\]\([^\n)]*(?:cancel|скас)[^\n)]*\)", body, re.I):
            return result(1, "Скасоване доручення має посилатися на рішення про скасування.")
        if not re.search(r"\[[^\]]+\]\([^\n)]*work/[^\n)]*\)", body):
            return result(1, "Скасоване доручення має посилатися на збережену роботу в work/.")
    return parsed


def replace_fields(text, **values):
    parsed = check_document(text)
    if parsed["code"]:
        raise RecordError(parsed["message"], parsed["code"])
    lines = text.splitlines(keepends=True)
    end = next(i for i in range(1, len(lines)) if lines[i].strip() == "---")
    for i in range(1, end):
        key = lines[i].split(":", 1)[0]
        if key in values:
            lines[i] = "{}: {}\n".format(key, json.dumps(values[key], ensure_ascii=False))
    return "".join(lines)


def sections(body):
    found = {}
    current = None
    fenced = False
    for line in body.splitlines():
        if line.lstrip().startswith(("```", "~~~")):
            fenced = not fenced
        if not fenced and line.startswith("## "):
            current = line[3:].strip()
            found.setdefault(current, [])
        elif current is not None:
            found[current].append(line)
    return {key: "\n".join(value).strip() for key, value in found.items()}


def check_sections(body, required):
    found = sections(body)
    errors = []
    for alternatives in required:
        alternatives = (alternatives,) if isinstance(alternatives, str) else alternatives
        if not any(found.get(name, "").strip(" \n`.-—") for name in alternatives):
            errors.append("Заповни розділ «{}».".format(alternatives[0]))
    return errors


def render_template(template, fields, replacements=None, *, template_name="template"):
    lines = template.splitlines(keepends=True)
    end = next(i for i in range(1, len(lines)) if lines[i].strip() == "---")
    body = "".join(lines[end + 1:])
    replacements = replacements or {}
    for key in replacements:
        if key not in body:
            raise RecordError("Шаблон {}: немає ключа «{}». Поверни текст заповнювача дослівно; нічого не записано."
                              .format(template_name, key))
    for old, new in replacements.items():
        if any(char.isspace() for char in new) or "](" in new:
            # Filled prose or a link reads as text: a code span would show the link as raw markdown.
            quoted = "`" + old + "`"
            body = body.replace(quoted + ".", new.rstrip(".") + ".").replace(quoted, new)
        body = body.replace(old, new)
    header = "---\n" + "".join(
        "{}: {}\n".format(key, "1" if key == "format" and str(value) == "1" else json.dumps(value, ensure_ascii=False))
        for key, value in fields.items()
    ) + "---\n"
    return header + body


def task_index(text, task_id, status):
    marker = "<!-- agent-workflow:task:{} -->".format(task_id)
    entry = "- [{}](records/{}/brief.md): {}. {}\n".format(task_id, task_id, status, marker)
    lines = text.splitlines(keepends=True)
    for i, line in enumerate(lines):
        if marker in line:
            lines[i] = entry
            return "".join(lines)
    for i, line in enumerate(lines):
        if line.strip() == "## Відкрите":
            lines.insert(i + 1, "\n" + entry)
            return "".join(lines)
    return text.rstrip() + "\n\n## Відкрите\n\n" + entry
