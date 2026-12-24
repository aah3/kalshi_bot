"""
risk/trading_day.py

The one definition of "today" for daily loss limits, shared by the portfolio
gate and each worker's circuit breaker.

A trading day runs from 6 AM to 6 AM US Eastern, so an evening slate and the
late West Coast games that finish after midnight count as the same day. The
wall-clock hour is fixed; daylight saving moves the UTC instant.
"""

from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

TRADING_DAY_TZ = ZoneInfo("America/New_York")

# ASSUMPTION: 6 AM is after the last US game settles and before the first one
# starts. Keep it at 3 or later: clocks change at 2 AM.
TRADING_DAY_RESET_HOUR = 6


def trading_day_start(now: datetime | None = None) -> datetime:
    """Return when the trading day containing ``now`` began, in UTC."""
    if now is None:
        now = datetime.now(timezone.utc)
    elif now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    local = now.astimezone(TRADING_DAY_TZ)
    day = local.date()
    if local.hour < TRADING_DAY_RESET_HOUR:
        day -= timedelta(days=1)
    start = datetime.combine(day, time(TRADING_DAY_RESET_HOUR), tzinfo=TRADING_DAY_TZ)
    return start.astimezone(timezone.utc)
