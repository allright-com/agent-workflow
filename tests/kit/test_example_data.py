import codecs
import csv
import unittest
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

DATA = Path(__file__).resolve().parents[2] / "examples" / "app-first-task" / "data"
HEADER = ["id", "створено", "канал", "тема", "урок", "платформа", "статус", "відповідь_хв", "родина"]
SOUND_ISSUE = "Немає звуку"
FULL_DAY = "requests-yesterday-full.csv"


class ExampleDataTest(unittest.TestCase):
    def requests(self, name):
        path = DATA / name
        if not path.exists():
            self.skipTest(f"Немає {name}, дані прикладу додаються окремо")
        with path.open("rb") as stream:
            self.assertEqual(stream.read(len(codecs.BOM_UTF8)), codecs.BOM_UTF8, name)
        with path.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream)
            self.assertEqual(reader.fieldnames, HEADER, name)
            rows = list(reader)
        self.assertTrue(rows, name)
        return rows

    def test_week_has_daily_baseline(self):
        rows = self.requests("requests-week.csv")
        daily = Counter(row["створено"][:10] for row in rows)
        sound = Counter(row["створено"][:10] for row in rows if row["тема"] == SOUND_ISSUE)
        self.assertEqual(set(daily), {f"2026-11-{day}" for day in range(24, 31)})
        for day in daily:
            with self.subTest(day=day):
                self.assertIn(daily[day], range(25, 46))
                self.assertIn(sound[day], range(1, 4))

    def test_truncated_export_ends_at_1805(self):
        rows = self.requests("requests-yesterday.csv")
        cutoff = "2026-12-01 18:05"
        self.assertEqual(rows[-1]["створено"], cutoff)
        for row in rows:
            self.assertTrue("2026-12-01 00:00" <= row["створено"] <= cutoff, row["id"])

    def test_full_day_has_evening_spike_on_one_platform(self):
        rows = self.requests(FULL_DAY)
        by_platform = Counter(
            row["платформа"] for row in rows
            if row["тема"] == SOUND_ISSUE and row["платформа"]
            and "2026-12-01 19:00" <= row["створено"] <= "2026-12-01 22:00"
        )
        self.assertGreaterEqual(max(by_platform.values(), default=0), 9, by_platform)

    def test_full_day_has_two_repeat_requests(self):
        rows = sorted(self.requests(FULL_DAY), key=lambda row: row["створено"])
        latest_by_family_and_topic = {}
        repeats = 0
        for row in rows:
            created = datetime.strptime(row["створено"], "%Y-%m-%d %H:%M")
            key = (row["родина"], row["тема"])
            previous = latest_by_family_and_topic.get(key)
            if previous is not None and created - previous <= timedelta(minutes=10):
                repeats += 1
            latest_by_family_and_topic[key] = created
        self.assertEqual(repeats, 2)
