"""
metrics/fees.py

Kalshi trading fee estimate for event contracts.

Source: https://kalshi.com/docs/kalshi-fee-schedule.pdf (effective 2026-07-07)

    taker = round up(M × 0.07   × C × P × (1 - P))
    maker = round up(M × 0.0175 × C × P × (1 - P))

C is contracts, P the price in dollars, M a per-series multiplier. There is no
settlement fee. The result is symmetric in YES/NO because P × (1 - P) is.

Two deliberate simplifications, both of which can only overstate the fee on the
series this bot trades:
  - Rounds up to a whole cent, as the schedule's fee table does. The exchange
    can round to a hundredth of a cent, but the blotter stores integer cents.
  - Uses M = 1 for makers. The schedule's default maker multiplier is 0, with a
    list of series (KXNFLGAME, KXMLBGAME, ...) at 1.
"""

from __future__ import annotations

import math

import config


def trading_fee_cents(
    price_cents: int,
    contracts: int = 1,
    *,
    is_taker: bool = True,
) -> int:
    """Fee in whole cents for one fill of ``contracts`` at ``price_cents``."""
    if contracts <= 0 or price_cents <= 0 or price_cents >= 100:
        return 0
    rate = config.FEE_TAKER_RATE if is_taker else config.FEE_MAKER_RATE
    raw = rate * contracts * price_cents * (100 - price_cents) / 100
    # Drop float noise first so an exact 175.00000000000003 does not become 176.
    return math.ceil(round(raw, 6))
