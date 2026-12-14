"""Synthetic live-check documents for tests; these are not live measurements."""

GOOD = """# Звірка з живим: навчальний стенд
Предмет: стенд atlas; середовище: dev
Живе джерело: https://example.invalid/api/report, count entries
Знято: 30.10 10:15
| що | живе | у нас | збіг |
|---|---|---|---|
| кількість записів до й після | 12 | 12 | так |
"""

ACCEPTANCE = "Розбіжність прийняла людина: «Цю розбіжність приймаю» (30.10 10:20)\n"


def ambiguous_table_headers():
    columns = ("що", "живе", "у нас", "збіг")
    yield "| " + " | ".join(columns) + " |\n"
    for pattern in ("**{}**", "*{}*", "_{}_", "`{}`", "{}?", "{}:"):
        for index, name in enumerate(columns):
            changed = list(columns)
            changed[index] = pattern.format(name)
            yield "| " + " | ".join(changed) + " |\n"
    yield from ("| — | — | — | — |\n", "| що | живе | у нас | збіг (так/ні) |\n",
                "| джерело | час | збіг | статус |\n", "| хто | коли | канал | відповідь |\n")
