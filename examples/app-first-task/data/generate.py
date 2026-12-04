"""Regenerate the fictional support exports beside this script."""

import csv
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from random import Random
from typing import Optional


SEED = 20261201
HEADER = (
    "id", "створено", "канал", "тема", "урок", "платформа", "статус",
    "відповідь_хв", "родина",
)
CHANNELS = ("чат на сайті", "телефон", "месенджер")
LESSONS = ("англійська", "математика", "програмування")
CHROME = "Chrome"
SAFARI = "Safari"
IOS = "Застосунок iOS"
ANDROID = "Застосунок Android"
PLATFORMS = (CHROME, SAFARI, IOS, ANDROID)
SOUND = "Немає звуку"
ROUTINE_TOPICS = (
    "Не бачу вчителя", "Не можу увійти", "Оплата", "Перенесення уроку", "Інше",
)
OPEN = "відкрите"
RESOLVED = "вирішене"

WEEK_START = date(2026, 11, 24)
WEEK_PLAN = (
    (31, (("11:24", CHROME),)),
    (35, (("10:17", SAFARI), ("17:48", IOS))),
    (33, (("09:32", ANDROID), ("15:14", CHROME), ("20:53", SAFARI))),
    (38, (("16:25", IOS), ("18:02", ANDROID))),
    (43, (("14:08", SAFARI),)),
    (30, (("11:53", ANDROID), ("19:27", CHROME))),
    (28, (("10:42", CHROME), ("14:52", IOS), ("20:18", ANDROID))),
)
YESTERDAY = date(2026, 12, 1)
PARTIAL_EXPORT_END = datetime.combine(YESTERDAY, time(18, 5))


@dataclass(frozen=True)
class Request:
    created: datetime
    topic: str
    platform: str
    status: str = RESOLVED
    family: Optional[int] = None


def request_at(
    day: date, clock: str, topic: str, platform: str, *,
    status: str = RESOLVED, family: Optional[int] = None,
) -> Request:
    return Request(
        datetime.combine(day, time.fromisoformat(clock)), topic, platform, status, family,
    )


def routine_request(created: datetime, rng: Random) -> Request:
    return Request(created, rng.choice(ROUTINE_TOPICS), rng.choice(PLATFORMS))


def sample_routine_requests(
    day: date, count: int, until: time, scheduled: list[Request], rng: Random,
) -> list[Request]:
    reserved_minutes = {item.created.hour * 60 + item.created.minute for item in scheduled}
    available_minutes = [
        minute for minute in range(8 * 60, until.hour * 60 + until.minute)
        if minute not in reserved_minutes
    ]
    midnight = datetime.combine(day, time())
    return [
        routine_request(midnight + timedelta(minutes=minute), rng)
        for minute in rng.sample(available_minutes, count)
    ]


def requests_for_week(rng: Random) -> list[Request]:
    sunday = date(2026, 11, 29)
    monday = date(2026, 11, 30)
    still_open = {
        sunday: [request_at(sunday, "17:46", "Не бачу вчителя", CHROME, status=OPEN)],
        monday: [
            request_at(monday, "13:18", "Перенесення уроку", IOS, status=OPEN),
            request_at(monday, "21:10", "Не можу увійти", SAFARI, status=OPEN),
        ],
    }
    requests = []
    for offset, (total, sound_reports) in enumerate(WEEK_PLAN):
        day = WEEK_START + timedelta(days=offset)
        scheduled = [request_at(day, clock, SOUND, platform) for clock, platform in sound_reports]
        scheduled.extend(still_open.get(day, []))
        requests.extend(scheduled)
        requests.extend(
            sample_routine_requests(day, total - len(scheduled), time(23), scheduled, rng),
        )
    return requests


def requests_for_yesterday(rng: Random) -> list[Request]:
    daytime = [
        request_at(YESTERDAY, "13:17", SOUND, CHROME),
        request_at(YESTERDAY, "16:37", SOUND, IOS),
    ]
    daytime.extend(sample_routine_requests(YESTERDAY, 27, PARTIAL_EXPORT_END.time(), daytime, rng))
    daytime.append(routine_request(PARTIAL_EXPORT_END, rng))

    evening_sound_reports = (
        ("19:03", None), ("19:26", 1042), ("19:34", 1042), ("19:58", None),
        ("20:25", None), ("20:56", 1176), ("21:04", 1176), ("21:28", None), ("21:54", None),
    )
    late_requests = [
        routine_request(datetime.combine(YESTERDAY, time(18, 37)), rng),
        request_at(YESTERDAY, "20:39", "Не можу увійти", SAFARI, status=OPEN),
        routine_request(datetime.combine(YESTERDAY, time(23, 43)), rng),
    ]
    late_requests.extend(
        request_at(YESTERDAY, clock, SOUND, ANDROID, family=family)
        for clock, family in evening_sound_reports
    )
    return daytime + late_requests


def format_rows(requests: list[Request], rng: Random) -> list[dict[str, str]]:
    repeating_families = {item.family for item in requests if item.family is not None}
    available_families = [number for number in range(1000, 2000) if number not in repeating_families]
    rng.shuffle(available_families)

    rows = []
    for number, item in enumerate(sorted(requests, key=lambda request: request.created), start=1):
        family = item.family if item.family is not None else available_families.pop()
        rows.append({
            "id": f"R-{number:04d}",
            "створено": item.created.isoformat(sep=" ", timespec="minutes"),
            "канал": rng.choice(CHANNELS),
            "тема": item.topic,
            "урок": LESSONS[family % len(LESSONS)],
            "платформа": item.platform,
            "статус": item.status,
            "відповідь_хв": str(rng.randint(1, 32)),
            "родина": f"F-{family:04d}",
        })
    return rows


def write_csv(path: Path, rows: list[dict[str, str]]) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as output:
        writer = csv.DictWriter(output, fieldnames=HEADER, delimiter=",", lineterminator="\r\n")
        writer.writeheader()
        writer.writerows(rows)


def main() -> None:
    rng = Random(SEED)
    week = requests_for_week(rng)
    yesterday = requests_for_yesterday(rng)
    rows = format_rows(week + yesterday, rng)
    full_day = rows[len(week):]
    cutoff = PARTIAL_EXPORT_END.isoformat(sep=" ", timespec="minutes")
    partial_day = [row for row in full_day if row["створено"] <= cutoff]

    directory = Path(__file__).resolve().parent
    write_csv(directory / "requests-week.csv", rows[:len(week)])
    write_csv(directory / "requests-yesterday.csv", partial_day)
    write_csv(directory / "requests-yesterday-full.csv", full_day)


if __name__ == "__main__":
    main()
