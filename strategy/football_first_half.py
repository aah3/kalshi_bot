"""
strategy/football_first_half.py — NO on a football underdog's first-half lead

The rule, with no connection to Kalshi: this file cannot send an order.
tools/football_first_half.py runs it in practice mode.

Fixed on 2026-12-31, before any game it will be judged on. Do not change it while recording:
  1. NFL and college football. Look once per game, 30 minutes before the start.
  2. The underdog's middle price to win the game is under 20c, with a spread of 10c or less.
  3. Take every market "underdog leads the first half by more than X" with a YES bid of 1c or
     more and a spread of 10c or less.
  4. Main bet: buy NO at the ask, pay the fee, hold to the end.
  5. Second bet, counted apart: where the best NO bid is 85c or more, a NO order that waits at
     85c until the first half is over.
"""

from __future__ import annotations

MAX_UNDERDOG = 20       # cents
MAX_SPREAD = 10         # cents
WAIT_PRICE = 85         # cents, for the waiting NO order

Quote = tuple[float, float]     # YES bid and ask, in cents


def underdog(first: Quote, second: Quote) -> int | None:
    """0 or 1: which of the two teams is an underdog that fits the rule."""
    side = 0 if sum(first) <= sum(second) else 1
    bid, ask = (first, second)[side]
    fits = 0 < ask < 100 and round(ask - bid, 1) <= MAX_SPREAD and (bid + ask) / 2 < MAX_UNDERDOG
    return side if fits else None


def no_price(quote: Quote) -> float | None:
    """What NO costs now, in cents, if the market fits the rule."""
    bid, ask = quote
    if not 1 <= bid < ask < 100 or round(ask - bid, 1) > MAX_SPREAD:
        return None
    return round(100 - bid, 1)


def order_waits(quote: Quote) -> bool:
    """Whether the second bet is placed: NO is still bid at our price or higher."""
    return no_price(quote) is not None and round(100 - quote[1], 1) >= WAIT_PRICE
