"""A turn must not end on a promise of action when nothing will wake the session to keep it.

Reads only the last paragraph of the final message, without code, quotes, tables and quoted lines.
A question, a condition or an explicit wait in the same sentence is not a promise. A background task
or a scheduled wake-up means something will resume the session, so the turn may end.
"""
from __future__ import annotations

import json
import re
import unicodedata
from typing import Optional

from agent_workflow import transcript

EVENTS = ("Stop",)
ORDER = 30
KIND = "advisory"

_FIRST_PERSON = """
беруся берусь візьмуся візьмусь почну починаю займуся займусь займаюся займаюсь приступаю приступлю
перевірю перевіряю прочитаю дочитаю читаю подивлюся подивлюсь дивлюся дивлюсь гляну погляну
зроблю роблю запущу запускаю напишу пишу допишу перепишу шукаю знайду виправлю виправляю
полагоджу лагоджу продовжу продовжую піду йду перейду переходжу спробую пробую підготую готую
оновлю оновлюю додам додаю приберу прибираю видалю закрию відкрию створю створюю налаштую
встановлю перезапущу прожену зберу збираю звірю порівняю закомічу запушу опишу підсумую
розберуся розберусь розберу повернуся повернусь відпишу повідомлю надішлю сповіщу дам
беремося беремось почнемо займемося займемось перевіримо прочитаємо подивимося подивимось
зробимо запустимо напишемо виправимо продовжимо спробуємо підготуємо оновимо додамо приберемо
""".split()
VERB = re.compile(r"^(?:%s)$" % "|".join(sorted(set(_FIRST_PERSON), key=len, reverse=True)))
FILLER = set("""зараз тепер далі отже тож і й а так гаразд добре окей ок я ми тоді спершу спочатку одразу ще вже
потім ну""".split())
ENGLISH = re.compile(r"^(?:(?:now|next|ok|okay|so|then|first)[,\s]+)*(?:i'll|i will|let me|let's|i'm going to|"
                     r"i am going to|going to|i'm about to|i'm now going|starting (?:on|with))\b", re.I)
FUTURE = re.compile(r"^буд(?:у|емо)\s+\w+ти(?:ся|сь)?\b")
NEXT_STEP = re.compile(r"^наступн(?:ий|им)\s+крок(?:ом)?\b")
NOW = re.compile(r"\b(?:зараз|одразу|негайно|right now|immediately)\b", re.I)
CONDITION = re.compile(
    r"\bякщо\b|\bколи\b|\bяк тільки\b|\bпісля того як\b|\bскажи\b|\bскажеш\b|\bпідтверди\b|\bдай знати\b|"
    r"\bчекаю\b|\bчекатиму\b|\bочікую\b|\bпропоную\b|\bза твоїм\b|\bза вашим\b|"
    r"\bif you\b|\bonce (?:you|it|its|the)\b|\bwhen (?:you|it|its|the)\b|\bonly after\b|\bas soon as\b|"
    r"\blet me know\b|\bshould i\b|\bwaiting for\b", re.I)


def handle(event: dict, ctx) -> Optional[dict]:
    if ctx.role is None or event.get("stop_hook_active"):
        return None
    text = event.get("last_assistant_message")
    if not isinstance(text, str):
        text = transcript.last_assistant_text(transcript.records(event.get("transcript_path") or ""))
    phrase = promise(text)
    if not phrase or will_wake(event):
        return None
    return {"decision": "block", "reason": (
        f"Хід закінчується обіцянкою дії («{phrase}»), а нічого, що поверне керування, немає — ні фонової задачі, ні "
        "запланованого запуску, ні сповіщення в черзі: між ходами агент не працює. Зроби це зараз; якщо чекаєш на людину чи іншу роботу — прямо назви, на що "
        "саме й від кого.")}


def will_wake(event: dict) -> bool:
    """A live background task, a scheduled wake-up, or a finished task whose notification is still queued."""
    if event.get("session_crons"):
        return True
    # A task that finished just before Stop has left background_tasks, but its notification still wakes the session.
    return bool(transcript.wakeup_tasks(event))


def plain(text: str) -> str:
    """The model's own words: without code, quotes, tables, block quotes, markup and pictographs."""
    text = re.sub(r"```.*?(?:```|\Z)", "\n\n", text, flags=re.S)
    text = re.sub(r"`[^`\n]*`", " ", text)
    text = re.sub(r"«[^»]*»|“[^”]*”|„[^“”]*[“”]|\"[^\"]*\"", " ", text)
    lines = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith((">", "|")):
            continue
        stripped = re.sub(r"^#{1,6}\s*", "", stripped)
        stripped = re.sub(r"^(?:[-*•+]|\d+[.)])\s+", "", stripped)
        lines.append(stripped)
    text = "\n".join(lines)
    text = re.sub(r"\*\*|__|~~", "", text)
    return "".join(" " if unicodedata.category(char) in ("So", "Sk", "Cs") else char for char in text)


def promise(text: Optional[str]) -> Optional[str]:
    """The promised action from the end of the message, or None."""
    if not text:
        return None
    try:
        json.loads(text)
    except ValueError:
        pass
    else:
        return None
    paragraphs = [part.strip() for part in re.split(r"\n\s*\n", plain(text)) if part.strip()]
    if not paragraphs or "?" in paragraphs[-1]:
        return None
    sentences = [part.strip() for part in re.split(r"(?<=[.!…])\s+|\n+|(?<=[;])\s+", paragraphs[-1]) if part.strip()]
    for index, sentence in enumerate(sentences):
        if CONDITION.search(sentence):
            continue
        if sentence.endswith(":") and index < len(sentences) - 1:
            continue
        # «Перевіряю: тести зелені» introduces what was done; only the part after the colon counts.
        head_and_body = re.split(r":\s+", sentence, maxsplit=1)
        if len(head_and_body) == 2 and head_and_body[1].strip():
            sentence = head_and_body[1]
        for clause in re.split(r",\s+|\s+—\s+|\s+–\s+", sentence):
            words = clause.strip().split()
            while words and words[0].lower().strip(",.:;—–!…") in FILLER:
                words = words[1:]
            if not words:
                continue
            rest = " ".join(words)
            head = words[0].lower().strip(",.:;—–!…")
            anywhere = NOW.search(rest) and any(VERB.match(word.lower().strip(",.:;—–!…")) for word in words)
            if VERB.match(head) or FUTURE.match(rest.lower()) or NEXT_STEP.match(rest.lower()) \
                    or ENGLISH.match(rest) or anywhere:
                cut = re.search(r"[.!…]", rest)
                return (rest[:cut.start()] if cut else rest)[:80]
    return None
