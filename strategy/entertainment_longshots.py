"""
strategy/entertainment_longshots.py — offer NO on entertainment long shots

The rule, with no connection to Kalshi: this file cannot send an order.
tools/entertainment_longshots.py runs it in practice mode.

It was fixed on 2026-12-31, before any practice result. Do not change it while recording:
  1. Entertainment markets that opened 45 days or less before their expected end.
  2. Look every hour, on the hour. Act the first time the YES middle price is 4c or more and
     under 12c, with a spread of 10c or less. One order per market, ever.
  3. Buy NO with a waiting order at the best NO bid, so nothing is paid for the spread.
  4. Take the order back after 24 hours. Hold a filled bet to the end.
"""

from __future__ import annotations

MAX_LIFE_DAYS = 45
MIN_MIDDLE, MAX_MIDDLE = 4, 12      # cents, YES side
MAX_SPREAD = 10                     # cents
WAIT_HOURS = 24

Quote = tuple[float, float]         # YES bid and ask, in cents


def is_long_shot(quote: Quote) -> bool:
    bid, ask = quote
    return (0 < bid < ask < 100 and round(ask - bid, 1) <= MAX_SPREAD
            and MIN_MIDDLE <= round((bid + ask) / 2, 2) < MAX_MIDDLE)


def order_price(quote: Quote) -> float:
    """What to pay for NO, in cents. A YES offer at 8c is a NO bid at 92c, and we join it."""
    return round(100 - quote[1], 1)
