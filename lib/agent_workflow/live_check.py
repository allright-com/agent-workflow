"""Live-check document structure and conservative readiness claim matching.

A passing document records declarations; it does not prove live measurements or consent.
Unrecognized claim grammar remains undecided and never blocks a turn.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Optional

from .records.documents import meaningful_human_reply, without_unicode_formatting

HEADER = ("що", "живе", "у нас", "збіг")
HEADER_EXAMPLE = "| " + " | ".join(HEADER) + " |"
LABEL_MARKS = str.maketrans("", "", "*_`?:")
MATCH_LABEL = re.compile(r"збіг(?:\s*\(?так\s*/\s*ні\)?)?")
VERDICTS = {"так", "ні"}
DIVIDER_CELL = re.compile(r":?-{3,}:?")
TABLE_TOKEN = re.compile(r"(?<!`)(`+)(?!`).*?(?<!`)\1(?!`)|\\[\\|`]|\|")
FILE_NAME = re.compile(r"(?:~|/)?[\w./-]*LIVE_CHECK_[\w.-]+\.md")
TIMESTAMP = r"[0-9]{1,2}\.[0-9]{2}(?:\.[0-9]{4})?[^\S\n]+[0-9]{1,2}:[0-9]{2}"
SNAPSHOT_TIME = re.compile(rf"[^\S\n]*({TIMESTAMP})(?=[\s,.]|$)")
HUMAN_ACCEPTED = re.compile(
    rf"^Розбіжність прийня(?:в власник|ла людина):[^\S\n]*«(.*)»[^\S\n]*\(({TIMESTAMP})\)[^\S\n]*$"
)
UNCHECKED = re.compile(r"(?i)на\s+живому\s+не\s+звірен|не\s+звірен\w*\s+з\s+живим|звірки\s+з\s+живим\s+(?:ще\s+)?немає")
READY = re.compile(
    r"(?i)(?<![\w-])(?:готов(?:ий|а|е|і|о)|"
    r"запрацю(?:вав|вала|вало|вали)|можна\s+(?:давати|відкривати|користуватися|"
    r"користуватись|заходити|починати\s+працювати|працювати|надсилати)|"
    r"працює\s+на\s+(?:проді|деві))(?![\w-])"
)
SUBJECT_WORDS = (
    r"дев(?:і|у|ом|а)?|прод(?:і|у|ом|а)?|стенд(?:а|у|ом|і|и|ів)?|"
    r"сторін(?:ка|ки|ку|кою|ці|ок)|звіт(?:у|ом|і|а|и|ів)?|доступ(?:у|ом|і)?|"
    r"середовищ(?:е|а|і|у|ем)|пісочниц(?:я|і|ю|ею)"
)
SUBJECT = re.compile(r"(?i)(?<![\w/-])(?:" + SUBJECT_WORDS + r")(?![\w/-])")
NON_PRODUCT = re.compile(
    r"(?i)(?<![\w-])(?:план|бриф|дослідження|перевірка|тест|код|патч|"
    r"документ|чернетка|макет|дизайн|рішення)(?![\w-])"
)
NEGATED = re.compile(r"(?i)(?<![\w-])(?:не|ані|ніхто\s+не)\s+(?:[\w'’-]+\s+){0,2}$")
FUTURE = re.compile(
    r"(?i)(?<![\w-])(?:буде|будуть|стане|стануть|коли|якщо|щойно|"
    r"як\s+тільки|після\s+того\s+як|має\s+бути|планую|для\s+мене)(?![\w-])"
)
CONDITION = re.compile(r"(?i)^(?:коли|якщо|щойно|як\s+тільки|після\s+того\s+як)\b")
CONTRAST = re.compile(r"(?i)^\s+(?:але|проте|однак|натомість)\s+$")
REPORTED = re.compile(r"(?i)помилково|стара\s+помилка|цитата|приклад\s*(?:фрази|:)|раніше\s+(?:писав|казав|заявляв)")
INTERMEDIATE = re.compile(
    r"(?i)готов(?:ий|а|е|і|о)\s+до\s+(?:[\w'’ʼ-]+\s+){0,2}"
    r"(?:PR\b|рев[’'ʼ]?ю\b|перевірки\b|тестів\b|злиття\b|пушу\b|коміту\b|розгортання\b|релізу\b)"
)
ENV_WORDS = {
    "dev": r"dev|development|дев(?:і|у|ом|а)?",
    "prod": r"prod|production|прод(?:і|у|ом|а)?",
    "stage": r"stage|staging|стейдж(?:і|у)?",
    "test": r"test|тест(?:і|у)?",
    "local": r"local|локально|локальн(?:е|ому|ій)",
}
ENV = re.compile(r"(?i)(?<![\w/-])(?:" + "|".join(ENV_WORDS.values()) + r")(?![\w/-])")
VERSION = re.compile(r"(?i)(?<![\w-])(?:верс(?:ія|ії|ію|ією)|version)\s*[:=]?\s*([\w.-]+)|(?<!\w)v(\d[\w.-]*)")
SNAPSHOT = re.compile(r"(?i)(?<![\w-])зріз(?:у|ом|і)?\s*[:=]?\s*([\w./–—-]+)")
AUDIENCE = re.compile(r"(?i)\bдля\s+(.+?)(?=\s+(?:на|версії|зріз)\b|$)")
NAME_STOP = re.compile(
    r"(?i)^(?:для|на|у|в|із|з|до|за|після|щодо|версія|версії|версію|зріз|зрізу|"
    r"ще|вже|уже|тепер|також|теж|не|повністю|лише|щойно|але|проте|і|й|та|"
    r"без|можна|звірка|звірки|звірено|готов\w*|запрацю\w*|працює)$"
)
SCOPE_KEYS = {"предмет", "середовище", "версія", "зріз"}


@dataclass(frozen=True)
class Scope:
    subject: str
    environment: Optional[str] = None
    version: Optional[str] = None
    snapshot: Optional[str] = None


@dataclass(frozen=True)
class Claim:
    text: str
    scope: Optional[Scope]
    audience: Optional[str] = None
    unchecked: bool = False


@dataclass(frozen=True)
class LiveCheck:
    scope: Optional[Scope]
    errors: list[str]
    mismatched: list[str]
    decisions: int = 0
    findings: list[str] = field(default_factory=list)

    def decision_problem(self, *, diagnostic_file=None):
        count = len(self.mismatched)
        if self.decisions == count:
            return None
        detail = f"Рядків рішення — {self.decisions}, розбіжностей — {count}."
        names = ", ".join(self.mismatched)
        if diagnostic_file is not None and len(names) > 300:
            return detail + f" Назви всіх {count} вимірів — у файлі `{diagnostic_file}`."
        if names:
            detail += f' Виміри зі збігом "ні" — {names}.'
        return detail

    def readiness_errors(self, *, diagnostic_file=None):
        if self.errors:
            return self.errors + self.findings
        problem = self.decision_problem(diagnostic_file=diagnostic_file)
        if problem is None:
            return self.findings
        return self.findings + [problem + ' Для кожного "ні" потрібен окремий рядок рішення людини.']


def normalized(value):
    return " ".join(value.casefold().strip(" `\"«».,:").split())


def subject_kind(word):
    word = word.casefold()
    if SUBJECT.fullmatch(word):
        for stem, kind in (("сторін", "сторінка"), ("середовищ", "середовище"),
                           ("пісочниц", "пісочниця"), ("стенд", "стенд"),
                           ("звіт", "звіт"), ("доступ", "доступ"), ("дев", "дев"), ("прод", "прод")):
            if word.startswith(stem):
                return kind
    return word


def environment(value):
    return next((key for key, pattern in ENV_WORDS.items() if re.fullmatch(pattern, value, re.I)), None)


def scope_header(text):
    """Return the declared subject and environment, or a format error."""
    lines = re.findall(r"(?im)^Предмет:[^\n]*", text)
    if not lines:
        return None, []
    error = ['Рядок "Предмет:" має один раз називати вид і назву предмета та середовище. '
             'Поля відокремлюй крапкою з комою.']
    if len(lines) != 1:
        return None, error
    fields = {}
    for part in lines[0].split(";"):
        key, separator, value = part.partition(":")
        key, value = normalized(key), value.strip()
        if not separator or key not in SCOPE_KEYS or not value or key in fields:
            return None, error
        fields[key] = value
    kind, _, name = normalized(fields.get("предмет", "")).partition(" ")
    env = environment(normalized(fields.get("середовище", "")))
    if not env or not (kind and (name or SUBJECT.fullmatch(kind))):
        return None, error
    subject = " ".join(part for part in (subject_kind(kind), name) if part)
    return Scope(subject, env, fields.get("версія"), fields.get("зріз")), []


def table_cells(line):
    cells, parts = [], []
    offset = 0
    last_separator = -1
    for token in TABLE_TOKEN.finditer(line):
        if token[0] not in ("|", r"\|"):
            continue
        parts.append(line[offset:token.start()])
        offset = token.end()
        if token[0] == r"\|":
            parts.append("|")
            continue
        cells.append("".join(parts).strip())
        parts.clear()
        last_separator = token.start()
    if last_separator < 0:
        return []
    cells.append(("".join(parts) + line[offset:]).strip())
    start = 1 if line.startswith("|") else 0
    end = -1 if last_separator == len(line) - 1 else None
    return cells[start:end]


def table_label(value):
    return " ".join(value.translate(LABEL_MARKS).split())


def measurements_of(text):
    lines = [line.strip() for line in text.splitlines()]
    rows = [[] if HUMAN_ACCEPTED.fullmatch(line) else table_cells(line) for line in lines]
    dividers = {number for number, cells in enumerate(rows, 1)
                if cells and all(DIVIDER_CELL.fullmatch(cell) for cell in cells)}
    mismatched, problems, findings = [], [], []
    in_measurements = has_header = has_rows = False
    unrecognized_header = False
    other_header = ()
    interrupted_at = None
    for number, (line, cells) in enumerate(zip(lines, rows), 1):
        names = tuple(without_unicode_formatting(cell).strip().casefold() for cell in cells)
        if tuple(cells) == HEADER and not has_header:
            has_header = in_measurements = True
            other_header = ()
            interrupted_at = None
            continue

        verdict = names[-1] if names else ""
        labels = tuple(table_label(name) for name in names)
        match_positions = {len(labels) - 1, len(HEADER) - 1}
        match_positions.update(index for index, name in enumerate(other_header) if MATCH_LABEL.fullmatch(name))
        match_values = {labels[index] for index in match_positions if 0 <= index < len(labels)}
        has_verdict = bool(VERDICTS & match_values)
        divider = number in dividers
        starts_table = number + 1 in dividers and len(rows[number]) == len(cells)
        has_match_label = any(MATCH_LABEL.fullmatch(label) for label in labels)
        dash_header = starts_table and any(labels) and all(not label.strip("—–- ") for label in labels)
        looks_like_header = starts_table or (not has_verdict and (len(labels) >= len(HEADER) or line.startswith("|")))
        if labels == HEADER or dash_header or (has_match_label and looks_like_header):
            findings.append(f"Не розпізнано шапку таблиці в рядку {number}. Залиши одну шапку `{HEADER_EXAMPLE}`.")
            unrecognized_header = True
            in_measurements = False
            other_header = labels
            continue
        # A separate table needs named columns. A verdict cannot serve as its header.
        if all(labels) and not divider and not has_verdict and starts_table:
            in_measurements = False
            other_header = labels
        if other_header and len(cells) == len(other_header):
            if has_verdict:
                findings.append(f"Не розпізнано рядок зі збігом у рядку {number}. "
                                f"Перенеси вимір у таблицю `{HEADER_EXAMPLE}`.")
                if "ні" in match_values:
                    mismatched.append(cells[0])
            continue
        other_header = ()
        if not in_measurements:
            if has_verdict:
                if "ні" in match_values:
                    mismatched.append(cells[0])
                problems.append(f"Не розпізнано збіг поза таблицею вимірів у рядку {number}. "
                                f"Перенеси вимір у таблицю `{HEADER_EXAMPLE}`.")
            continue

        looks_like_row = cells and (line.startswith("|") or line.endswith("|") or has_verdict
                                    or len(cells) >= len(HEADER))
        if not looks_like_row:
            if interrupted_at is None:
                interrupted_at = number
            continue
        if interrupted_at is not None:
            problems.append(f"Таблицю вимірів розірвано в рядку {interrupted_at}.")
            interrupted_at = None
        if divider and len(cells) == len(HEADER):
            continue
        has_rows = True
        if len(cells) != len(HEADER) or verdict not in VERDICTS:
            problems.append(f'Вкажи чотири клітинки зі збігом "так" або "ні" в рядку {number}.')
        elif verdict == "ні":
            mismatched.append(cells[0])
    if not has_header and not unrecognized_header:
        problems.append(f"Додай таблицю із заголовком {HEADER_EXAMPLE}.")
    elif has_header and not has_rows:
        problems.append("Додай до таблиці принаймні один рядок виміру.")
    return mismatched, problems, findings


def valid_timestamp(value):
    date, clock = value.split()
    if date.count(".") == 1:
        date += ".2000"  # A yearless date may fall on February 29.
    try:
        datetime.strptime(f"{date} {clock}", "%d.%m.%Y %H:%M")
    except ValueError:
        return False
    return True


def inspect(path):
    """Read one version of the document for both form and readiness checks."""
    try:
        text = prose_from_fences(Path(path).read_text(encoding="utf-8"), retain_plain=False)
    except (OSError, UnicodeDecodeError) as error:
        return LiveCheck(None, [f"Не вдалося прочитати файл ({type(error).__name__})."], [])
    scope, problems = scope_header(text)
    if not re.match(r"#\s*Звірка з живим\b", text.lstrip()):
        problems.append('Почни файл із заголовка "# Звірка з живим: <предмет>".')
    if not re.search(r"(?m)^Живе джерело:[^\S\n]*\S", text):
        problems.append('Заповни рядок "Живе джерело:".')
    snapshots = re.findall(r"(?m)^Знято:([^\n]*)", text)
    if not snapshots or not all((stamp := SNAPSHOT_TIME.match(value)) and valid_timestamp(stamp[1])
                                for value in snapshots):
        problems.append('Заповни рядок "Знято:" календарною датою й часом у форматі ДД.ММ ГГ:ХХ.')
    mismatched, table_problems, findings = measurements_of(text)
    problems.extend(table_problems)
    decisions = 0
    for number, line in enumerate(text.splitlines(), 1):
        if match := HUMAN_ACCEPTED.fullmatch(line):
            if meaningful_human_reply(match[1]) and valid_timestamp(match[2]):
                decisions += 1
            else:
                findings.append(f"Не розпізнано рішення людини в рядку {number}. "
                                "Запиши дослівну відповідь і час, наприклад "
                                "`Розбіжність прийняла людина: «ОК» (30.10 10:20)`.")
    return LiveCheck(scope, problems, mismatched, decisions, findings)


def validate(path):
    """Check document form and its decision lines for readiness callers."""
    problems = inspect(path).readiness_errors()
    return not problems, problems


def prose_from_fences(text, retain_plain=True):
    """Plain fences can contain messages for people, so retain their bodies."""
    lines = []
    fence = None
    keep = True
    for line in (text or "").splitlines(keepends=True):
        marker = re.match(r"^[ \t]*(`{3,}|~{3,})([^\r\n]*)", line)
        if fence is None and marker and (marker[1][0] == "~" or "`" not in marker[2]):
            fence = marker.group(1)
            keep = retain_plain and marker.group(2).strip().casefold() in ("", "text")
            lines.append("\n")
        elif (fence and marker and marker.group(1)[0] == fence[0]
              and len(marker.group(1)) >= len(fence) and not marker.group(2).strip()):
            fence = None
            lines.append("\n")
        elif fence is None or keep:
            lines.append(line)
        elif not retain_plain:
            lines.append("\n")
    return "".join(lines)


def own_assertions(text):
    """Remove examples while retaining human drafts, quoted names, and paths."""
    text = prose_from_fences(text)
    text = re.sub(r"(?m)^\s*>[^\n]*", " ", text)

    def unquote(match):
        value = match.group()[1:-1]
        return " " if READY.search(value) or UNCHECKED.search(value) else value

    return re.sub(r'«[^»]*»|“[^”]*”|"[^"\n]*"|`[^`\n]*`', unquote, text)


def sentences(text):
    return [part.strip() for part in re.split(r"(?<=[.!?…])\s+|\n+|;", text or "") if part.strip()]


def scope_of(clause, subjects=SUBJECT):
    """Recognize one nominal subject; leave ambiguous attachments undecided."""
    heads = []
    for match in subjects.finditer(clause):
        prefix = clause[:match.start()]
        if environment(match.group()) and re.search(r"(?i)\b(?:на|у|в|з|із)\s+$", prefix):
            continue
        if normalized(match.group()) != subject_kind(match.group()):
            continue
        heads.append(match)
    if len(heads) != 1:
        return None
    head = heads[0]
    non_product = NON_PRODUCT.search(clause)
    if non_product and non_product.start() < head.start():
        return None
    kind = subject_kind(head.group())
    coordinates = clause.rstrip(".!?…")
    version = VERSION.search(coordinates)
    snapshot = SNAPSHOT.search(coordinates)
    name_end = min((field.start() for field in (version, snapshot) if field and field.start() >= head.end()),
                   default=len(clause))
    tail = clause[head.end():name_end].strip()
    names = []
    for token in re.findall(r"[\w./:@-]+", tail):
        token = token.strip(".:")
        if not token:
            break
        if NAME_STOP.fullmatch(token) or ENV.fullmatch(token) or NON_PRODUCT.fullmatch(token):
            break
        names.append(token)
        if len(names) > 3:
            return None
    subject = " ".join([kind] + names).casefold()
    environments = {environment(match.group()) for match in ENV.finditer(clause)}
    if len(environments) > 1:
        return None
    return Scope(subject, next(iter(environments), None),
                 (version.group(1) or version.group(2)) if version else None,
                 snapshot.group(1) if snapshot else None)


def claims_of(text, other_kinds=()):
    """Keep exclusions and elliptical disclaimers inside their own statement."""
    subject_words = SUBJECT_WORDS
    subjects = SUBJECT
    if other_kinds:
        subject_words += "|" + "|".join(map(re.escape, sorted(other_kinds)))
        subjects = re.compile(r"(?i)(?<![\w/-])(?:" + subject_words + r")(?![\w/-])")
    found = []
    disclaimed = set()
    for sentence in sentences(own_assertions(text)):
        if sentence.endswith("?"):
            continue
        prior = None
        reported = False
        conditional = False
        parts = re.split(r"(,|\s+(?:але|проте|однак|натомість|а)\s+|\s+(?:і|й|та)\s+(?="
                         + subject_words + r"|план\b|бриф\b|дослідження\b))", sentence, flags=re.I)
        for clause in parts:
            if CONTRAST.fullmatch(clause):
                reported = conditional = False
                continue
            if clause.strip() in (",", "а", "і", "й", "та"):
                continue
            clause = clause.strip(" :—–-*")
            if not clause:
                continue
            reported = reported or bool(REPORTED.search(clause))
            conditional = conditional or bool(CONDITION.search(clause))
            scope = scope_of(clause)
            if scope is None and other_kinds:
                scope = scope_of(clause, subjects)
            ready = READY.search(clause)
            non_product = NON_PRODUCT.search(clause)
            subject = subjects.search(clause)
            excluded_subject = non_product and (not subject or non_product.start() < subject.start())
            excluded_context = bool(FUTURE.search(clause) or reported or conditional)
            if UNCHECKED.search(clause) and not excluded_context:
                if scope:
                    disclaimed.add(scope)
                elif (prior is not None and UNCHECKED.match(clause) and not subject
                      and not non_product and not reported):
                    found[prior] = replace(found[prior], unchecked=True)
            if scope and prior is not None and scope != found[prior].scope:
                prior = None
            if not ready or excluded_subject:
                if non_product or not UNCHECKED.search(clause):
                    prior = None
                continue
            if NEGATED.search(clause[:ready.start()]) or excluded_context or INTERMEDIATE.search(clause):
                continue
            audience = AUDIENCE.search(clause)
            found.append(Claim(clause, scope, audience.group(1).strip(" .") if audience else None,
                               bool(UNCHECKED.search(clause))))
            prior = len(found) - 1
    return [replace(claim, unchecked=True) if claim.scope in disclaimed else claim for claim in found]


def readiness_claims(text):
    """Compatibility view containing only statements with a recognized subject."""
    return [claim.text for claim in claims_of(text) if claim.scope is not None]


def cited_checks(text, cwd):
    """Resolve only explicitly cited files, relative to the session directory."""
    paths = []
    for raw in FILE_NAME.findall(own_assertions(text)):
        path = Path(os.path.expanduser(raw)) if raw.startswith(("~", "/")) else Path(cwd or ".") / raw
        if path not in paths:
            paths.append(path)
    return paths


def check_scopes(text, cwd):
    scopes, failing = [], []
    other_kinds = set()
    for path in cited_checks(text, cwd):
        check = inspect(path)
        if check.scope:
            kind = check.scope.subject.split()[0]
            if not SUBJECT.fullmatch(kind):
                other_kinds.add(kind)
        problems = check.readiness_errors(diagnostic_file=path)
        if problems:
            failing.append(f"{path.name}: {problems[0]}")
        elif check.scope:
            scopes.append(check.scope)
    return scopes, failing, other_kinds


def covered(claim, scopes):
    candidates = {scope for scope in scopes if scope.subject == claim.subject and all(
        getattr(claim, key) is None or getattr(scope, key) == getattr(claim, key)
        for key in ("environment", "version", "snapshot"))}
    # Missing coordinates may be supplied by one consistent evidence scope.
    return len(candidates) == 1


def assess_claims(reply, live_cwd):
    assertions = claims_of(reply)
    if not assertions:
        return [], []
    scopes, failing, other_kinds = check_scopes(reply, live_cwd)
    if other_kinds:
        assertions = claims_of(reply, other_kinds)
    result = []
    for claim in assertions:
        if claim.scope is None:
            status = "undefined"
        elif claim.unchecked:
            status = "caveat"
        elif covered(claim.scope, scopes):
            status = "covered"
        else:
            status = "unsupported"
        result.append((claim, status))
    return result, failing


def claim_status(reply, live_cwd):
    """Expose uncertainty to measurement without turning it into a Stop failure."""
    results, _ = assess_claims(reply, live_cwd)
    for status in ("unsupported", "undefined", "caveat", "covered"):
        if any(value == status for _, value in results):
            return status
    return "absent"
