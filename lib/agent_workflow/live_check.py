"""Live-check document structure and conservative readiness claim matching.

A passing document records declarations; it does not prove live measurements or consent.
Unrecognized claim grammar remains undecided and never blocks a turn.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Optional

HEADER = ("що", "живе", "у нас", "збіг")
FILE_NAME = re.compile(r"(?:~|/)?[\w./-]*LIVE_CHECK_[\w.-]+\.md")
HUMAN_ACCEPTED = re.compile(
    r"(?m)^Розбіжність прийня(?:в власник|ла людина):[^\S\n]*«[^»\n]{3,}»[^\S\n]*"
    r"\(\d{1,2}\.\d{2}(?:\.\d{4})? \d{1,2}:\d{2}\)[^\S\n]*$"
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


def normalized(value):
    return " ".join(value.casefold().strip(" `\"«».,:").split())


def subject_kind(word):
    word = word.casefold()
    for stem, kind in (("сторін", "сторінка"), ("середовищ", "середовище"),
                       ("пісочниц", "пісочниця"), ("стенд", "стенд"),
                       ("звіт", "звіт"), ("доступ", "доступ"), ("дев", "дев"), ("прод", "прод")):
        if word.startswith(stem):
            return kind
    return None


def environment(value):
    return next((key for key, pattern in ENV_WORDS.items() if re.fullmatch(pattern, value, re.I)), None)


def scope_header(text):
    """Return the declared subject and environment, or a format error."""
    lines = re.findall(r"(?im)^Предмет:[^\n]*", text)
    error = ["Subject and environment are required once, with fields separated by semicolons."]
    if len(lines) != 1:
        return None, error
    fields = {}
    for part in lines[0].split(";"):
        key, separator, value = part.partition(":")
        key, value = normalized(key), normalized(value)
        if not separator or key not in SCOPE_KEYS or not value or key in fields:
            return None, error
        fields[key] = value
    subject = fields.get("предмет", "")
    head = SUBJECT.match(subject)
    env = environment(fields.get("середовище", ""))
    if not head or not env:
        return None, error
    subject = subject_kind(head.group()) + subject[head.end():]
    return Scope(subject, env, fields.get("версія"), fields.get("зріз")), []


def rows_of(text):
    rows = []
    for line in text.splitlines():
        line = line.strip()
        if not (line.startswith("|") and line.endswith("|")):
            continue
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        if all(re.fullmatch(r":?-{3,}:?", cell) for cell in cells):
            continue
        rows.append(cells)
    return rows


def validate(path):
    """Check file structure, never measurements, the live system, or human consent."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        return False, [f"Cannot read file: {type(error).__name__}"]
    _, problems = scope_header(text)
    if not re.match(r"#\s*Звірка з живим\b", text.lstrip()):
        problems.append("The first line must start with # Звірка з живим: <subject>.")
    if not re.search(r"(?m)^Живе джерело:[^\S\n]*\S", text):
        problems.append("A nonempty Живе джерело: line is required.")
    if not re.search(r"(?m)^Знято:[^\S\n]*\d{1,2}\.\d{2}(?:\.\d{4})?[^\S\n]+\d{1,2}:\d{2}", text):
        problems.append("A Знято: DD.MM HH:MM timestamp is required.")
    rows = rows_of(text)
    header = tuple(cell.lower() for cell in rows[0]) if rows else ()
    if header != HEADER:
        problems.append("The table must start with | що | живе | у нас | збіг |.")
        return False, problems
    body = rows[1:]
    if not body:
        problems.append("The table must contain at least one measurement.")
    mismatched = []
    for cells in body:
        verdict = cells[-1].lower() if len(cells) == 4 else ""
        if verdict not in ("так", "ні"):
            problems.append(f"Row «{' | '.join(cells)[:80]}»: збіг must be так or ні.")
        elif verdict == "ні":
            mismatched.append(cells[0])
    if mismatched and not HUMAN_ACCEPTED.search(text):
        problems.append("Mismatched rows: " + "; ".join(mismatched)[:300]
                        + " — human acceptance requires quoted words and a DD.MM HH:MM timestamp.")
    return not problems, problems


def prose_from_fences(text):
    """Plain fences can contain messages for people, so retain their bodies."""
    lines = []
    fence = None
    keep = True
    for line in (text or "").splitlines(keepends=True):
        marker = re.match(r"^[ \t]*(`{3,}|~{3,})([^\r\n]*)", line)
        if fence is None and marker:
            fence = marker.group(1)
            keep = marker.group(2).strip().casefold() in ("", "text")
            lines.append("\n")
        elif (fence and marker and marker.group(1)[0] == fence[0]
              and len(marker.group(1)) >= len(fence) and not marker.group(2).strip()):
            fence = None
            lines.append("\n")
        elif fence is None or keep:
            lines.append(line)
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


def scope_of(clause):
    """Recognize one nominal subject; leave ambiguous attachments undecided."""
    heads = []
    for match in SUBJECT.finditer(clause):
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
    tail = clause[head.end():].strip()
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
    version = VERSION.search(clause)
    snapshot = SNAPSHOT.search(clause)
    return Scope(subject, next(iter(environments), None),
                 normalized(version.group(1) or version.group(2)) if version else None,
                 normalized(snapshot.group(1)) if snapshot else None)


def claims_of(text):
    """Keep exclusions and elliptical disclaimers inside their own statement."""
    found = []
    disclaimed = set()
    for sentence in sentences(own_assertions(text)):
        if sentence.endswith("?"):
            continue
        prior = None
        reported = False
        conditional = False
        parts = re.split(r"(,|\s+(?:але|проте|однак|натомість|а)\s+|\s+(?:і|й|та)\s+(?="
                         + SUBJECT_WORDS + r"|план\b|бриф\b|дослідження\b))", sentence, flags=re.I)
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
            ready = READY.search(clause)
            non_product = NON_PRODUCT.search(clause)
            excluded_subject = non_product and (not SUBJECT.search(clause)
                                                or non_product.start() < SUBJECT.search(clause).start())
            excluded_context = bool(FUTURE.search(clause) or reported or conditional)
            if UNCHECKED.search(clause) and not excluded_context:
                if scope:
                    disclaimed.add(scope)
                elif (prior is not None and UNCHECKED.match(clause) and not SUBJECT.search(clause)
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
    for path in cited_checks(text, cwd):
        ok, problems = validate(path)
        if not ok:
            failing.append(f"{path.name}: {problems[0]}")
            continue
        try:
            scope, _ = scope_header(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            scope = None
        if scope:
            scopes.append(scope)
    return scopes, failing


def covered(claim, scopes):
    candidates = {scope for scope in scopes if scope.subject == claim.subject and all(
        getattr(claim, key) is None or getattr(scope, key) == getattr(claim, key)
        for key in ("environment", "version", "snapshot"))}
    # Missing coordinates may be supplied by one consistent evidence scope.
    return len(candidates) == 1


def assess_claims(reply, live_cwd):
    assertions = claims_of(reply)
    scopes, failing = check_scopes(reply, live_cwd) if assertions else ([], [])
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
