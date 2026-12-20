"""
discovery/game_close.py

Effective close-time estimates for in-play *game* markets, plus a scheduled
remaining-time estimate for GAME entries.

Kalshi game tickers (e.g. KXNBAGAME-26JUN05NYKSAS-NYK) often carry a far-future
``close_time`` (settlement) while the sporting event itself ends hours earlier.
Risk gates such as ``check_stop_loss_allowed`` use ``minutes_to_close`` from the
market registry — without adjustment, stops are wrongly suppressed for hours.

GAME *entry* remaining time is **not** ``close_time``, ``minutes_to_close``,
``expected_expiration_time``, or ``effective_minutes_to_close``. It is
``(occurrence_datetime + league duration) − now``.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from discovery.market_client import MarketSummary

# Tickers like KXNBAGAME-26JUN05NYKSAS-NYK, KXWCGAME-26JUN13QATSUI-SUI,
# KXATPCHALLENGERMATCH-26JUL20WATILA-ILA (tennis uses MATCH, not GAME).
_GAME_DATE_RE = re.compile(
    r"(?:GAME|MATCH)-(\d{2})(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)(\d{2})",
    re.IGNORECASE,
)

_MONTHS = {
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
    "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
}

# When API close is this far out, prefer the game-window estimate.
_API_CLOSE_OVERRIDE_MINUTES = 24 * 60

# Recent trade activity → treat as in-play for stop-loss gating.
_IN_PLAY_MAX_UPDATE_MINUTES = 180.0

# In-play markets report this many minutes-to-close so the 5-minute stop gate
# allows protective exits during the event.
_IN_PLAY_STOP_GATE_MINUTES = 5.0

# Latest plausible game end: start of game day + this offset (covers late US games).
_GAME_END_OFFSET = timedelta(hours=30)

# GAME entry remaining-time gate (Option B). Scheduled window, not a scoreboard.
# Skip entry/leg_1 when estimated remaining < this many minutes.
GAME_MIN_REMAINING_MINUTES = 30.0
_LEAGUE_DURATION_NBA_MINUTES = 150.0
_LEAGUE_DURATION_NHL_MINUTES = 150.0
_LEAGUE_DURATION_NFL_MINUTES = 210.0
_LEAGUE_DURATION_DEFAULT_MINUTES = 180.0


def is_game_ticker(ticker: str) -> bool:
    """True when ``ticker`` embeds a GAME or MATCH event date."""
    return bool(ticker and _GAME_DATE_RE.search(ticker.upper()))


def league_duration_minutes(ticker: str) -> float:
    """Nominal game length used for the scheduled remaining-time estimate."""
    t = (ticker or "").upper()
    if "NBAGAME" in t:
        return _LEAGUE_DURATION_NBA_MINUTES
    if "NHLGAME" in t:
        return _LEAGUE_DURATION_NHL_MINUTES
    if "NFLGAME" in t:
        return _LEAGUE_DURATION_NFL_MINUTES
    return _LEAGUE_DURATION_DEFAULT_MINUTES


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def estimated_game_remaining_minutes(
    market: MarketSummary,
    now: datetime | None = None,
) -> float | None:
    """
    Estimated minutes left in a GAME from ``occurrence_datetime`` + league duration.

    Returns None when the ticker is not a GAME moneyline or occurrence is
    missing — callers fail-open. Does not read ``close_time``,
    ``minutes_to_close``, ``expected_expiration_time``, or
    ``effective_minutes_to_close``.
    """
    ticker = market.ticker or ""
    if not is_game_ticker(ticker):
        return None
    occ = market.occurrence_datetime
    if occ is None:
        return None
    now = _as_utc(now) if now is not None else datetime.now(timezone.utc)
    end = _as_utc(occ) + timedelta(minutes=league_duration_minutes(ticker))
    return (end - now).total_seconds() / 60.0


def parse_game_day_start(ticker: str) -> datetime | None:
    """Parse the calendar game day (UTC midnight) from a GAME ticker."""
    m = _GAME_DATE_RE.search((ticker or "").upper())
    if not m:
        return None
    yy, mon, dd = m.group(1), m.group(2).upper(), m.group(3)
    month = _MONTHS.get(mon)
    if month is None:
        return None
    try:
        return datetime(2000 + int(yy), month, int(dd), tzinfo=timezone.utc)
    except ValueError:
        return None


def estimated_game_end(ticker: str) -> datetime | None:
    """Upper bound for when the sporting event is likely finished."""
    start = parse_game_day_start(ticker)
    if start is None:
        return None
    return start + _GAME_END_OFFSET


def is_within_game_window(ticker: str, now: datetime | None = None) -> bool:
    """True when ``now`` falls between game-day start and estimated game end."""
    start = parse_game_day_start(ticker)
    end = estimated_game_end(ticker)
    if start is None or end is None:
        return False
    now = now or datetime.now(timezone.utc)
    return start <= now <= end


def game_day_volume_overrides_stale_update(market: MarketSummary) -> bool:
    """
    True when a game-day moneyline should stay eligible despite a stale API
    ``updated_time``.

    Kalshi often leaves ``updated_time`` days old on GAME contracts while
    ``volume_24h`` shows they are trading. The activity filter then drops the
    live underdog and the sleeve buys a prop instead.
    """
    if market.volume_24h <= 0 or not is_game_ticker(market.ticker):
        return False
    return is_within_game_window(market.ticker)


def effective_minutes_to_close(market: MarketSummary) -> float | None:
    """
    Return minutes-to-close for risk gates, adjusted for in-play game markets.

    Non-game markets pass through unchanged. Game markets use a synthetic window
    when API settlement is far in the future but the event is active.
    """
    status = (market.status or "").strip().lower()
    if status in ("closed", "settled", "finalized"):
        return _IN_PLAY_STOP_GATE_MINUTES

    # Dead or resolved book — allow protective exits even when API close is far out.
    yes_bid = market.yes_bid
    if yes_bid is not None and yes_bid <= 1:
        stale = (
            market.minutes_since_update is None
            or market.minutes_since_update > 30.0
        )
        if stale or status in ("closed", "settled", "finalized"):
            return _IN_PLAY_STOP_GATE_MINUTES

    api_mins = market.minutes_to_close
    if not is_game_ticker(market.ticker):
        return api_mins

    game_end = estimated_game_end(market.ticker)
    if game_end is None:
        return api_mins

    now = datetime.now(timezone.utc)
    game_mins = max(0.0, (game_end - now).total_seconds() / 60.0)

    in_play = (
        is_within_game_window(market.ticker, now)
        and market.volume_24h > 0
        and market.minutes_since_update is not None
        and market.minutes_since_update <= _IN_PLAY_MAX_UPDATE_MINUTES
    )
    if in_play:
        return min(game_mins, _IN_PLAY_STOP_GATE_MINUTES)

    if api_mins is None or api_mins > _API_CLOSE_OVERRIDE_MINUTES:
        return game_mins

    return min(api_mins, game_mins)


def apply_effective_close(market: MarketSummary) -> MarketSummary:
    """Mutate ``market.minutes_to_close`` in place and return it."""
    market.minutes_to_close = effective_minutes_to_close(market)
    return market
