from __future__ import annotations

import re
import shlex
import subprocess
from pathlib import Path

from ..words import plural
from .documents import RecordError, check_document, check_sections, lower_first, placeholders, result, sections
from .storage import list_names, open_file, read_bytes


BRIEF_SECTIONS = ("Мотив", "Читач", "Що зробити", "Що на виході", "Заборонено", "Критерій приймання")
DELIVERY_SECTIONS = ("Що зроблено", "Чого не зроблено", "Докази",
                     ("Чого не перевірено", "Чого не перевірив"), "Знахідки поза дорученням")
CRITERION = re.compile(r"^(?:-\s*)?(?:Критерій\s+)?`?([A-Z]+\d+|\d+)`?[.):]\s*(.*)$", re.M)
EXPECTED = re.compile(r"(?:→|[Оо]чіку(?:ється|ються)\s*:)\s*([^\n;]+)")
NUMBER = re.compile(r"(?:код(?: виходу)?\s*)?[`\s]*(>=|<=|≥|≤|>|<|=)?\s*([0-9]+)[`\s]*")
AUTOMATIC = re.compile(r"`([^`\n]+)`[ \t]*(?:→|[Оо]чіку(?:ється|ються)\s*:)[ \t]*([^\n]+)")
MEASURABLE = re.compile(r"`[^`\n]+`[ \t]*(?:→|[Оо]чіку(?:ється|ються)\s*:)")
MAX_MEASURE_BYTES = 16 * 1024 * 1024
MAX_EXPECTATION_DIGITS = 4300
STUB = (r"(?<![\w.\-/])PLACEHOLDER(?![\w.\-])|ЩЕ ЙДЕ|(?i:гейт ще йде|заповнюється нижче)"
        r"|^[ \t>*\-]*⏳")
QUOTED_TEXT = re.compile(r'`[^`]*`|«[^»]*»|"(?:\\.|[^"\\])*"')
CONTROL = re.compile(r"([Пп]озитивний контроль[^:\n—]*[:—])[ \t]*(.*)", re.S)
CONTROL_LABEL = re.compile(r"[Пп]озитивний контроль[ \t]*[:—]")
CLOSURE = "\n\nЗакриття: [акт приймання](acceptance.md)."


def expectation(text):
    automatic = AUTOMATIC.fullmatch(text.strip())
    if automatic:
        return automatic[2].strip().rstrip(".")
    match = EXPECTED.search(text)
    if match:
        return match.group(1).strip().rstrip(".")
    match = re.search(r"[Оо]чіку(?:ється|ються)\s+([^\n;]+)", text)
    return match.group(1).strip().rstrip(".") if match else None


def numeric_expectation(value):
    value = (value or "").strip()
    if "\n" in value or "\r" in value:
        return None
    if value.endswith("."):
        value = value[:-1].rstrip()
    if value.endswith(")"):
        depth = 0
        for index in range(len(value) - 1, -1, -1):
            if value[index] == ")":
                depth += 1
            elif value[index] == "(":
                depth -= 1
                if depth == 0:
                    if re.search(r"`|→|очіку(?:ється|ються)", value[index + 1:-1], re.I):
                        return None
                    value = value[:index].rstrip()
                    break
        else:
            return None
    match = NUMBER.fullmatch(value)
    if match:
        operator, number = match.groups()
        if len(number) > MAX_EXPECTATION_DIGITS:
            return None
        try:
            return operator or "=", int(number)
        except ValueError:
            return None
    if re.fullmatch(r"[`\s]*(?:порожньо|порожній вивід|нуль)[`\s.]*", value, re.I):
        return "=", 0
    return None


def extract_criteria(body, closed=False):
    content = sections(body).get("Критерій приймання", "")
    if closed and content.endswith(CLOSURE):
        content = content[:-len(CLOSURE)]
    starts = list(criterion_starts(content))
    items = []
    for i, match in enumerate(starts):
        block = content[match.start(2):starts[i + 1].start() if i + 1 < len(starts) else len(content)]
        control = CONTROL.search(block)
        primary = block[:control.start()] if control else block
        snippets = re.findall(r"`([^`\n]+)`", primary)
        commands = [part for part in snippets if re.match(r"[A-Za-z][\w-]*\s", part)]
        command = commands[0] if commands else None
        expected = expectation(primary)
        control_text = control.group(2).strip() if control and control.group(2).split("\n", 1)[0].strip(" `.—-") else ""
        control_label_steps = control is not None and CONTROL_LABEL.fullmatch(control.group(1)) is None
        control_commands = re.findall(r"`([^`\n]+)`", control_text)
        automatic = AUTOMATIC.fullmatch(primary.strip())
        control_automatic = AUTOMATIC.fullmatch(control_text.strip())
        cwd = "topic"
        items.append({"id": match.group(1), "text": block, "command": command,
                      "additional_steps": control_label_steps or automatic is None or numeric_expectation(automatic[2]) is None,
                      "control_additional_steps": control_automatic is None or numeric_expectation(control_automatic[2]) is None,
                      "expected": expected, "cwd": cwd,
                      "control": control_text,
                      "control_command": next((s for s in control_commands if " " in s), None),
                      "control_expected": expectation(control_text)})
    return items


def subject(word, document_id, suffix):
    """«Доручення report-1» from report-1-brief; the bare word when the document has no ID yet."""
    if document_id and document_id.endswith(suffix):
        return "{} {}".format(word, document_id[:-len(suffix)])
    return word


def prose_lines(text):
    fence = None
    for number, line in enumerate(text.splitlines(), 1):
        marker = re.match(r"^\s*(`{3,}|~{3,})(.*)$", line)
        if marker:
            if fence is None and (marker[1][0] == "~" or "`" not in marker[2]):
                fence = marker[1]
                continue
            if fence and marker[1][0] == fence[0] and len(marker[1]) >= len(fence) and not marker[2].strip():
                fence = None
                continue
        if fence is None:
            yield number, line


def criterion_starts(text):
    prose = {number for number, _ in prose_lines(text)}
    offset = 0
    for number, line in enumerate(text.splitlines(keepends=True), 1):
        if number in prose:
            match = CRITERION.match(text, offset)
            if match:
                yield match
        offset += len(line)


def admits_zero(numeric):
    return numeric is not None and matches(numeric, 0)


def matches(numeric, actual):
    operator, expected = numeric
    return {"=": actual == expected, ">": actual > expected, "<": actual < expected,
            ">=": actual >= expected, "≥": actual >= expected,
            "<=": actual <= expected, "≤": actual <= expected}[operator]


def filler_error(text):
    """Names the lines where placeholders remain, so the writer does not hunt for them."""
    found = [(number, match[0]) for number, line in prose_lines(text)
             for match in placeholders(line, allow_signature=True)]
    if not found:
        return None
    shown = "; ".join("рядок {} — {}".format(number, value) for number, value in found[:3])
    rest = len(found) - 3
    more = "; і ще {}".format(plural(rest, "заповнювач", "заповнювачі", "заповнювачів")) if rest > 0 else ""
    return "Заміни заповнювачі в кутових дужках: {}{}.".format(shown, more)


def check_brief(text, document_id=None):
    name = subject("Доручення", document_id, "-brief")
    checked = check_document(text, "brief", document_id)
    if checked["code"]:
        return dict(checked, message="{}: {}".format(name, lower_first(checked["message"])))
    errors = check_sections(checked["body"], BRIEF_SECTIONS)
    placeholders = filler_error(text)
    if placeholders:
        errors.append(placeholders)
    items = extract_criteria(checked["body"], closed=checked["header"]["status"] == "closed")
    if not items:
        errors.append("Назви критерії приймання окремими пунктами: «1.» чи «C1.».")
    seen = set()
    for item in items:
        if item["id"] in seen:
            errors.append("Критерій {} повторено.".format(item["id"]))
        seen.add(item["id"])
        if not item["expected"]:
            errors.append("Критерій {}: немає очікуваного результату після «→» чи «Очікується:».".format(item["id"]))
        numeric = numeric_expectation(item["expected"])
        if admits_zero(numeric) or (numeric is None and re.search(r"порожн|нуль", item["expected"] or "", re.I)):
            if not item["control"] or re.match(r"не (?:потріб|застос)|немає|відсут", item["control"], re.I):
                errors.append("Критерій {}: для нуля чи порожнього результату потрібен позитивний контроль.".format(item["id"]))
    message = "{} має вади форми:".format(name) if errors else "{} готове до видачі за формою.".format(name)
    return result(1 if errors else 0, message, errors=errors, criteria=items, revision=checked["revision"])



def check_delivery(text, brief_text, document_id=None):
    name = subject("Здача", document_id, "-delivery")
    checked = check_document(text, "delivery", document_id)
    if checked["code"]:
        return dict(checked, message="{}: {}".format(name, lower_first(checked["message"])))
    brief = check_brief(brief_text)
    if brief["code"]:
        return dict(brief, message="Спершу виправ доручення: воно не проходить перевірки форми, тож здачу нема з чим звірити.")
    errors = check_sections(checked["body"], DELIVERY_SECTIONS)
    placeholders = filler_error(text)
    if placeholders:
        errors.append(placeholders)
    for number, line in prose_lines(checked["body"]):
        masked = QUOTED_TEXT.sub(lambda match: " " * len(match.group()), line)
        if re.search(STUB, masked):
            errors.append("Рядок {}: у здачі лишилась позначка незавершеної роботи.".format(number))
    first = next((line.strip() for line in checked["body"].splitlines() if line.strip()), "")
    if not first.startswith("Вердикт:") or not first[len("Вердикт:"):].strip(" `.-—"):
        errors.append("Здача має починатися заповненим рядком «Вердикт:».")
    artifact = re.search(r"^Артефакт:\s*(.+(?:\n(?!\n|##).+)*)", checked["body"], re.M)
    if not artifact or not re.search(r"(?:версі[яї]|контрольн\w* сум\w*|sha256|cksum|редакці[яї])\s*[:—-]?\s*[A-Za-z0-9][A-Za-z0-9_.-]*", artifact.group(1), re.I):
        errors.append("Назви в рядку «Артефакт:» перевірену версію чи контрольну суму.")
    evidence = sections(checked["body"]).get("Докази", "")
    starts = list(criterion_starts(evidence))
    evidence_blocks = {}
    for i, match in enumerate(starts):
        evidence_blocks[match.group(1)] = evidence[match.start(2):starts[i + 1].start() if i + 1 < len(starts) else len(evidence)]
    for item in brief["criteria"]:
        block = evidence_blocks.get(item["id"], "")
        if not block.strip() or not re.search(r"→\s*\S|[Вв]ивід:\s*\S|дає\s+`?\d|[Жж]урнал:\s*\S", block):
            errors.append("Критерій {}: у «Доказах» немає окремого пункту з виводом чи посиланням на журнал.".format(item["id"]))
        if item["control_command"]:
            marker = re.compile(r"^[ \t]*[Пп]озитивний контроль:[ \t]*`" +
                                re.escape(item["control_command"]) + r"`(?:[ \t]*→[^\n]+)?[ \t]*\n"
                                r"[ \t]*```text[ \t]*\n([^\n]*(?:\n(?![ \t]*```)[^\n]*)*)\n[ \t]*```[ \t]*(?:\n|$)", re.M)
            if not any(match[1].strip() for match in marker.finditer(block)):
                errors.append("Критерій {}: повтори команду позитивного контролю з доручення й одразу подай "
                              "закритий блок ```text з непорожнім виводом.".format(item["id"]))
    message = "{} має вади форми:".format(name) if errors else "{} відповідає дорученню за формою.".format(name)
    return result(1 if errors else 0, message, errors=errors, criteria=brief["criteria"], revision=checked["revision"])


def _local_path(token, root, cwd):
    if any(char in token for char in ("*", "?", "[", "\x00", "\n", "\r")):
        raise ValueError("шаблони шляхів і керувальні символи не підтримуються.")
    path = Path(token)
    if ".." in path.parts:
        raise ValueError("шлях виходить за межі теми.")
    path = cwd / path
    try:
        path.relative_to(root)
    except ValueError:
        raise ValueError("шлях виходить за межі теми.")
    return path


def safe_measure(command, root, cwd=None, inspect_only=False):
    root = Path(root).resolve()
    cwd = Path(cwd) if cwd else root
    try:
        cwd.relative_to(root)
        if any(char in command for char in ("\n", "\r", "\x00")):
            raise ValueError("потрібна одна команда без керувальних символів.")
        lexer = shlex.shlex(command, posix=True, punctuation_chars="|;&<>")
        lexer.whitespace_split = True
        lexer.commenters = ""
        args = list(lexer)
        if not args:
            raise ValueError("немає команди.")
        if args[:2] in (["test", "-f"], ["test", "-e"]) and len(args) == 3:
            path = _local_path(args[2], root, cwd)
            if inspect_only:
                return result()
            try:
                with open_file(path, directory=path.name == "."):
                    value = 0
            except FileNotFoundError:
                value = 1
            except RecordError:
                # A directory exists for test -e; test -f must return a negative result.
                with open_file(path, directory=True):
                    value = 0 if args[1] == "-e" else 1
            return result(actual=value, exit_code=value, kind="existence")
        if args[:2] == ["wc", "-l"] and len(args) == 3:
            path = _local_path(args[2], root, cwd)
            if inspect_only:
                return result()
            content, _ = read_bytes(path, MAX_MEASURE_BYTES)
            return result(actual=content.count(b"\n"), exit_code=0, kind="count")
        if args[0] == "ls" and args[-3:] == ["|", "wc", "-l"] and len(args) in (4, 5):
            path = _local_path(args[1] if len(args) == 5 else ".", root, cwd)
            if inspect_only:
                return result()
            try:
                names = list_names(path)
            except NotADirectoryError:
                with open_file(path):
                    return result(actual=1, exit_code=0, kind="count")
            visible = [name for name in names if not name.startswith(".")]
            if any("\n" in name or "\r" in name for name in visible):
                raise ValueError("у теці є назва з переносом рядка, тож ls | wc -l рахує неоднозначно.")
            return result(actual=len(visible), exit_code=0, kind="count")
        if args[0] == "grep":
            options, i = [], 1
            while i < len(args) and args[i] in ("-c", "-E", "-F", "-i"):
                options.append(args[i])
                i += 1
            if i < len(args) and args[i] == "--":
                i += 1
            if "-c" not in options or len(args[i:]) != 2 or ("-E" in options and "-F" in options):
                raise ValueError("підтримано лише grep -c з -E, -F чи -i, одним шаблоном і одним файлом.")
            pattern, token = args[i:]
            path = _local_path(token, root, cwd)
            if inspect_only:
                return result()
            content, _ = read_bytes(path, MAX_MEASURE_BYTES)
            completed = subprocess.run(["grep"] + options + ["--", pattern], input=content,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5, shell=False)
            if completed.returncode not in (0, 1) or not completed.stdout.strip().isdigit():
                raise ValueError("grep не повернув кількість: перевір шаблон і файл.")
            return result(actual=int(completed.stdout.strip()), exit_code=completed.returncode, kind="count")
        raise ValueError("--run повторює лише grep -c, test -f, test -e, wc -l і ls | wc -l.")
    except (RecordError, OSError, ValueError, MemoryError, subprocess.TimeoutExpired) as exc:
        return result(2, "{}".format(exc), status="unverified")


def automatic_issue(item, control=False):
    if control:
        if (not item.get("control_command") or numeric_expectation(item.get("control_expected")) is None
                or item.get("control_additional_steps")):
            return "позитивному контролю потрібна одна команда з цілим очікуванням до {} цифр.".format(MAX_EXPECTATION_DIGITS)
        return None
    if not item.get("command") or numeric_expectation(item.get("expected")) is None:
        return "ручний крок або непідтримане очікування: потрібне ціле число до {} цифр — звір сам.".format(MAX_EXPECTATION_DIGITS)
    if item.get("additional_steps"):
        return ("для автоматичного звірення потрібна лише одна команда в зворотних лапках з очікуванням; "
                "іншу теку й додаткові дії звір сам.")
    return None


def criterion_warnings(items, root):
    warnings = []
    for item in items:
        control = CONTROL.search(item["text"])
        primary = item["text"][:control.start()] if control else item["text"]
        if not any(MEASURABLE.search(line) for _, line in prose_lines(primary)):
            continue
        issue = automatic_issue(item)
        if issue is None:
            inspected = safe_measure(item["command"], root, inspect_only=True)
            if inspected["code"]:
                issue = inspected["message"]
        if issue is None and (admits_zero(numeric_expectation(item.get("expected"))) or item.get("control")):
            issue = automatic_issue(item, control=True)
            if issue is None:
                inspected = safe_measure(item["control_command"], root, inspect_only=True)
                if inspected["code"]:
                    issue = "позитивний контроль — " + inspected["message"]
        if issue:
            warnings.append({"id": item["id"], "message": "--run не зможе звірити критерій: " + issue})
    return warnings


def run_criterion(item, root, document_dir=None):
    numeric = numeric_expectation(item.get("expected"))
    issue = automatic_issue(item)
    if issue:
        return result(2, issue, status="unverified", id=item["id"])
    measured = safe_measure(item["command"], root)
    if measured["code"]:
        return dict(measured, id=item["id"])
    actual = measured["actual"]
    if not matches(numeric, actual):
        return result(1, "очікувалось {}.".format(item["expected"]), id=item["id"], status="failed",
                      actual=actual, expected=item["expected"], exit_code=measured["exit_code"])
    control = None
    if admits_zero(numeric) or item.get("control"):
        control_numeric = numeric_expectation(item.get("control_expected"))
        issue = automatic_issue(item, control=True)
        if issue:
            return result(2, issue, id=item["id"], status="unverified", actual=actual)
        control = safe_measure(item["control_command"], root)
        if control["code"]:
            return result(control["code"], "позитивний контроль — " + control["message"],
                          id=item["id"], status=control["status"], actual=actual, control=control)
        if not matches(control_numeric, control["actual"]):
            return result(1, "позитивний контроль не дав очікуваного результату.",
                          id=item["id"], status="failed", actual=actual, control=control)
        positive = control["actual"] == 0 if control["kind"] == "existence" else control["actual"] > 0
        if not positive:
            return result(2, "позитивний контроль не знайшов відомого збігу чи наявного файла.",
                          id=item["id"], status="unverified", actual=actual, control=control)
    return result(id=item["id"], status="verified", actual=actual, expected=item["expected"],
                  exit_code=measured["exit_code"], control=control)
