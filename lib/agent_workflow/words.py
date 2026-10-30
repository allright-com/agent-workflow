"""Ukrainian number agreement for messages people read."""
from __future__ import annotations


def plural(count: int, one: str, few: str, many: str) -> str:
    """`1 підагент`, `2 підагенти`, `5 підагентів`, `21 підагент`, `11 підагентів`."""
    tail, tens = count % 10, count % 100
    if tail == 1 and tens != 11:
        word = one
    elif 2 <= tail <= 4 and not 12 <= tens <= 14:
        word = few
    else:
        word = many
    return f"{count} {word}"
