"""Read the times in Kalshi's answers."""

from __future__ import annotations

import re
from datetime import datetime

_FRACTION = re.compile(r"\.(\d+)")


def parse_time(text: str) -> datetime:
    """'2026-12-29T21:12:38.46444Z' -> datetime with its time zone.

    Kalshi drops zeros at the end of the fraction, and Python 3.10 only reads 3 or 6 digits.
    """
    text = _FRACTION.sub(lambda m: "." + m[1][:6].ljust(6, "0"), text, count=1)
    return datetime.fromisoformat(text.replace("Z", "+00:00"))
