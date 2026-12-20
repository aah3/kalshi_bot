"""
risk/entry_gates.py

Hard pre-trade gates applied before new entry orders (all strategies).

Uses exchange-backed cash balance and market close time from discovery metadata.
"""

from __future__ import annotations

import config
from discovery.game_close import (
    GAME_MIN_REMAINING_MINUTES,
    estimated_game_remaining_minutes,
    is_game_ticker,
)
from discovery.market_client import MarketSummary


def minutes_to_close(
    ticker: str,
    market: MarketSummary | None = None,
) -> float | None:
    """Minutes until market close, or None if unknown."""
    if market is not None and market.minutes_to_close is not None:
        return float(market.minutes_to_close)
    return None


def check_stop_loss_allowed(
    market: MarketSummary | None,
    threshold_minutes: float,
) -> tuple[bool, str]:
    """
    Return (True, "") when a stop-loss order may be submitted, else (False, reason).

    Suppresses the stop when more than ``threshold_minutes`` remain before the
    market closes, giving the position time to rebound mid-event.  The check is
    a no-op when:
      - threshold_minutes <= 0  (feature disabled)
      - market is None or minutes_to_close is unknown  (fail-open — allow stop)
      - ticker is a sports ``*GAME-*`` moneyline: Kalshi ``close_time`` is
        settlement, often hours or days after the live match, so the 5-minute
        settlement window would hold a dying in-play position until it expires
        (T-0014: 604m remaining, parent settled, never stopped)
    """
    if threshold_minutes <= 0:
        return True, ""
    if market is None or market.minutes_to_close is None:
        return True, ""
    if is_game_ticker(market.ticker):
        return True, ""
    if market.minutes_to_close > threshold_minutes:
        return (
            False,
            f"time remaining {market.minutes_to_close:.1f}m "
            f"> threshold {threshold_minutes:.0f}m — hold position",
        )
    return True, ""


def check_entry_allowed(
    *,
    phase: str,
    ticker: str,
    cash_balance_cents: int | None,
    market: MarketSummary | None = None,
) -> tuple[bool, str]:
    """
    Return (True, "") if a new entry may proceed, else (False, reason).

    Only blocks ``entry`` and ``leg_1`` phases; hedges/exits/stops always pass.

    GAME moneylines also require ≥ ``GAME_MIN_REMAINING_MINUTES`` estimated
    remaining from ``occurrence_datetime`` + league duration. Missing
    occurrence fails open. This is not Kalshi ``close_time`` /
    ``minutes_to_close`` / ``effective_minutes_to_close``.
    """
    if phase not in ("entry", "leg_1"):
        return True, ""

    from orchestration.portfolio_gate import check_portfolio_entry

    ok, reason = check_portfolio_entry(ticker)
    if not ok:
        return False, reason

    if config.BLOCK_ENTRIES_ON_LOW_BALANCE and cash_balance_cents is not None:
        if cash_balance_cents < config.MIN_ACCOUNT_BALANCE_CENTS:
            return False, (
                f"cash balance ${cash_balance_cents / 100:.2f} below minimum "
                f"${config.MIN_ACCOUNT_BALANCE_CENTS / 100:.2f}"
            )

    mins = minutes_to_close(ticker, market)
    if mins is not None and mins < config.MIN_MINUTES_TO_EXPIRY:
        return False, (
            f"market closes in {mins:.0f}m "
            f"(minimum {config.MIN_MINUTES_TO_EXPIRY:.0f}m before entry)"
        )

    gate_ticker = market.ticker if market is not None else ticker
    if is_game_ticker(gate_ticker) and market is not None:
        remaining = estimated_game_remaining_minutes(market)
        if remaining is not None and remaining < GAME_MIN_REMAINING_MINUTES:
            return False, (
                f"GAME remaining {remaining:.0f}m "
                f"(minimum {GAME_MIN_REMAINING_MINUTES:.0f}m before entry)"
            )

    return True, ""
