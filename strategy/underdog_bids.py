"""
strategy/underdog_bids.py — bid for the underdog against a popular favorite

The rule, with no connection to Kalshi: this file cannot send an order.
tools/underdog_bids.py runs it in practice mode.

It is the rule being tested in the Sunday check, fixed on 2026-12-27. Do not change it here:
  1. Look once per game, 30 minutes before the start.
  2. The favorite's middle price is above 50c and under 70c, with a spread of 10c or less.
  3. Both teams have 5 or more earlier games this season, and the favorite won 80% or more
     of the 5 or more games in which it was the favorite.
  4. Bid for the underdog at its middle price, rounded down, and never below the best bid.
  5. Take the bid back at the start. Hold a filled bet to the end.
"""

from __future__ import annotations

import math
from typing import Any, Mapping

MAX_FAVORITE = 70       # cents
MAX_SPREAD = 10         # cents
MIN_GAMES = 5
MIN_WIN_RATE = 0.80

Quote = tuple[float, float]     # YES bid and ask, in cents


def usable(quote: Quote) -> bool:
    bid, ask = quote
    return 0 < bid < ask < 100 and round(ask - bid, 1) <= MAX_SPREAD


def choose(home: str, away: str, home_quote: Quote, records: Mapping[str, Any]) -> tuple[str, str] | None:
    """(favorite, underdog) if the game fits the rule. Records are tools.team_records.Record by team."""
    if not usable(home_quote):
        return None
    middle = sum(home_quote) / 2
    if middle == 50 or max(middle, 100 - middle) >= MAX_FAVORITE:
        return None
    favorite, underdog = (home, away) if middle > 50 else (away, home)
    ours, theirs = records.get(favorite), records.get(underdog)
    if not ours or not theirs or min(len(ours.results), len(theirs.results), len(ours.as_favorite)) < MIN_GAMES:
        return None
    if sum(ours.as_favorite) / len(ours.as_favorite) < MIN_WIN_RATE:
        return None
    return favorite, underdog


def bid_price(underdog_quote: Quote) -> float | None:
    """What to bid, in cents."""
    if not usable(underdog_quote):
        return None
    return max(underdog_quote[0], math.floor(sum(underdog_quote) / 2))
