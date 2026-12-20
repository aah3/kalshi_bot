"""
orchestration/schedule.py

Evaluate StrategyInstance / portfolio schedule windows.

A null or empty schedule is always on. ``stop_new_entries_at`` pauses new
entries but does not shut workers down (hedges/stops still run until the
window ``stop`` or supervisor SIGINT). Shutdown never flattens.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, time
from typing import Any
from zoneinfo import ZoneInfo

_DAY_ALIASES = {
    "mon": 0, "monday": 0,
    "tue": 1, "tues": 1, "tuesday": 1,
    "wed": 2, "wednesday": 2,
    "thu": 3, "thur": 3, "thurs": 3, "thursday": 3,
    "fri": 4, "friday": 4,
    "sat": 5, "saturday": 5,
    "sun": 6, "sunday": 6,
}


class ScheduleError(ValueError):
    """Invalid schedule window."""


@dataclass(frozen=True)
class ScheduleWindow:
    days: tuple[int, ...]  # datetime.weekday(); empty = every day
    start: time
    stop: time


@dataclass(frozen=True)
class Schedule:
    timezone: str = "America/New_York"
    windows: tuple[ScheduleWindow, ...] = ()
    stop_new_entries_at: time | None = None

    @property
    def always_on(self) -> bool:
        return not self.windows


def parse_schedule(raw: Any) -> Schedule | None:
    """Parse a YAML/JSON schedule mapping. ``None`` / empty → always on."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ScheduleError("schedule must be a mapping or null")

    tz_name = str(raw.get("timezone") or "America/New_York").strip()
    _zoneinfo(tz_name)

    windows_raw = raw.get("windows")
    if windows_raw is None:
        windows: tuple[ScheduleWindow, ...] = ()
    else:
        if not isinstance(windows_raw, list):
            raise ScheduleError("schedule.windows must be a list or null")
        windows = tuple(_parse_window(item, i) for i, item in enumerate(windows_raw))

    cutoff_raw = raw.get("stop_new_entries_at")
    cutoff = _parse_hhmm(cutoff_raw, "schedule.stop_new_entries_at") if cutoff_raw else None
    return Schedule(timezone=tz_name, windows=windows, stop_new_entries_at=cutoff)


def local_now(schedule: Schedule | None, now: datetime | None = None) -> datetime:
    """``now`` as timezone-aware local time for this schedule."""
    tz = _zoneinfo(schedule.timezone if schedule else "America/New_York")
    if now is None:
        return datetime.now(tz)
    if now.tzinfo is None:
        return now.replace(tzinfo=tz)
    return now.astimezone(tz)


def in_window(schedule: Schedule | None, now: datetime | None = None) -> bool:
    """True when workers may run. Empty schedule is always on."""
    if schedule is None or schedule.always_on:
        return True
    current = local_now(schedule, now)
    return any(_window_contains(window, current) for window in schedule.windows)


def should_pause_entries(schedule: Schedule | None, now: datetime | None = None) -> bool:
    """True when new entries must stop but workers keep managing positions."""
    if schedule is None or schedule.stop_new_entries_at is None:
        return False
    if not in_window(schedule, now):
        return True
    current = local_now(schedule, now)
    t = current.time().replace(tzinfo=None)
    cutoff = schedule.stop_new_entries_at
    for window in schedule.windows:
        if not _window_contains(window, current):
            continue
        if _past_cutoff_in_window(window, t, cutoff):
            return True
    return False


def seconds_until_window(schedule: Schedule | None, now: datetime | None = None) -> float | None:
    """Seconds until the next window opens, or None if always on / already open."""
    if schedule is None or schedule.always_on or in_window(schedule, now):
        return None
    current = local_now(schedule, now)
    best: float | None = None
    for window in schedule.windows:
        eta = _seconds_until_open(window, current)
        if eta is None:
            continue
        if best is None or eta < best:
            best = eta
    return best


def _parse_window(item: Any, index: int) -> ScheduleWindow:
    if not isinstance(item, dict):
        raise ScheduleError(f"schedule.windows[{index}] must be a mapping")
    days = _parse_days(item.get("days"), index)
    start = _parse_hhmm(item.get("start"), f"schedule.windows[{index}].start")
    stop = _parse_hhmm(item.get("stop"), f"schedule.windows[{index}].stop")
    if start == stop:
        raise ScheduleError(
            f"schedule.windows[{index}] start and stop must differ"
        )
    return ScheduleWindow(days=days, start=start, stop=stop)


def _parse_days(raw: Any, index: int) -> tuple[int, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ScheduleError(f"schedule.windows[{index}].days must be a list")
    days: list[int] = []
    for item in raw:
        if isinstance(item, int):
            if item < 0 or item > 6:
                raise ScheduleError(f"weekday {item} out of range 0-6")
            days.append(item)
            continue
        key = str(item).strip().lower()
        if key not in _DAY_ALIASES:
            raise ScheduleError(f"unknown weekday {item!r}")
        days.append(_DAY_ALIASES[key])
    return tuple(dict.fromkeys(days))


def _parse_hhmm(raw: Any, field: str) -> time:
    if not isinstance(raw, str) or not raw.strip():
        raise ScheduleError(f"{field} must be HH:MM")
    parts = raw.strip().split(":")
    if len(parts) != 2:
        raise ScheduleError(f"{field} must be HH:MM")
    try:
        hour, minute = int(parts[0]), int(parts[1])
    except ValueError as exc:
        raise ScheduleError(f"{field} must be HH:MM") from exc
    if hour < 0 or hour > 23 or minute < 0 or minute > 59:
        raise ScheduleError(f"{field} must be HH:MM")
    return time(hour, minute)


def _zoneinfo(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except Exception as exc:
        raise ScheduleError(f"unknown timezone {name!r}") from exc


def _window_contains(window: ScheduleWindow, now: datetime) -> bool:
    t = now.time().replace(tzinfo=None)
    wd = now.weekday()
    allowed = set(window.days) if window.days else set(range(7))
    start, stop = window.start, window.stop
    if start < stop:
        return wd in allowed and start <= t < stop
    # Wraps midnight: rest of start-day plus morning of the next day.
    if t >= start and wd in allowed:
        return True
    prev_day = (wd - 1) % 7
    return t < stop and prev_day in allowed


def _past_cutoff_in_window(window: ScheduleWindow, t: time, cutoff: time) -> bool:
    start, stop = window.start, window.stop
    if start < stop:
        return cutoff <= t < stop
    # Wrapped window. Cutoff may sit on the evening or the morning half.
    if cutoff >= start:
        return t >= cutoff or t < stop
    return t >= cutoff and t < stop


def _seconds_until_open(window: ScheduleWindow, now: datetime) -> float | None:
    allowed = set(window.days) if window.days else set(range(7))
    start = window.start
    for ahead in range(0, 8):
        candidate = (now + timedelta(days=ahead)).replace(
            hour=start.hour, minute=start.minute, second=0, microsecond=0,
        )
        if candidate.weekday() not in allowed:
            continue
        delta = (candidate - now).total_seconds()
        if delta > 0:
            return delta
    return None
