"""Estimate the next usage-limit reset from the CLI's error text."""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

RESET = re.compile(
    r"\b(?:resets(?:\s+at)?|(?:continuing|set to continue) automatically at)\s+"
    r"(?:(?P<month>[a-z]{3})\s+(?P<day>\d{1,2}),?\s+)?"
    r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<half>am|pm)\b"
    r"(?:\s+\((?P<zone>[^\s()]+)\))?", re.IGNORECASE,
)
MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()


def reset_at(details: str, now: float) -> Optional[float]:
    """Forecast within one day, using the named time zone or the CLI's local clock."""
    match = RESET.search(details)
    if match is None:
        return None
    hour = int(match["hour"])
    if not 1 <= hour <= 12:
        return None
    hour = hour % 12 + (12 if match["half"].lower() == "pm" else 0)
    try:
        zone = ZoneInfo(match["zone"]) if match["zone"] else None
        local = datetime.fromtimestamp(now, zone)
        target = local.replace(hour=hour, minute=int(match["minute"] or 0), second=0, microsecond=0)
        if match["month"]:
            month = MONTHS.index(match["month"].lower()) + 1
            year = local.year + (local.month == 12 and month == 1)
            target = target.replace(year=year, month=month, day=int(match["day"]))
        elif target.timestamp() < now:
            target += timedelta(days=1)
        at = target.timestamp()
    except (ValueError, ZoneInfoNotFoundError):
        return None
    return at if 0 < at - now <= 24 * 3600 else None
