"""
discovery/parlay_shadow.py

Pricing and scoring for the practice-only parlay (Kalshi "combo") pricer.
Pure functions, no network and no orders. ``tools/parlay_shadow.py`` records live
requests and reports on them.

All prices are in dollars, 0 to 1, because combo prices use tenths of a cent.
"""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Iterable, Sequence

MIN_LEGS = 2
MAX_LEGS = 8
MARGINS = (0.0, 0.02, 0.04, 0.06, 0.10)

# Kalshi's fee schedule charges combo makers half the 7% taker rate.
COMBO_MAKER_FEE_RATE = 0.035

# A request is normally bought within seconds. Later trades on the same combo
# reflect news from the games, so they say nothing about the price we competed with.
SALE_WINDOW_SECONDS = 60.0

_TICK = 0.001


def parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def game_key(market_ticker: str) -> str:
    """The part of a ticker that names the game, shared by all of its markets.

    KXNBAGAME-26DEC01LALBOS-LAL and KXNBATOTAL-26DEC01LALBOS-220 -> 26DEC01LALBOS
    """
    parts = market_ticker.split("-")
    return parts[1] if len(parts) > 1 else market_ticker


def skip_reason(legs: Sequence[dict[str, Any]]) -> str | None:
    """Why we would not price this request, or None if we would.

    Multiplying leg prices is only right when the legs are independent, so two
    legs from one game are out.
    """
    if not MIN_LEGS <= len(legs) <= MAX_LEGS:
        return "leg_count"
    if any(leg.get("side") not in ("yes", "no") or not leg.get("market_ticker") for leg in legs):
        return "bad_leg"
    if len({game_key(leg["market_ticker"]) for leg in legs}) < len(legs):
        return "same_game"
    return None


def side_prices(yes_bid: float, yes_ask: float, side: str) -> tuple[float, float] | None:
    """(bid, ask) for the chosen side, or None when there is no two-sided market."""
    if not 0 < yes_bid < yes_ask < 1:
        return None
    if side == "yes":
        return yes_bid, yes_ask
    return 1 - yes_ask, 1 - yes_bid


def fair_value(legs: Iterable[tuple[float, float]]) -> float:
    """Chance that every leg wins: the product of the leg mid prices."""
    return math.prod((bid + ask) / 2 for bid, ask in legs)


def quote_price(fair: float, margin: float) -> float:
    """What we would charge for the parlay, rounded up to a tenth of a cent."""
    return math.ceil(round(fair * (1 + margin) / _TICK, 6)) * _TICK


def maker_fee(price: float) -> float:
    return COMBO_MAKER_FEE_RATE * price * (1 - price)


def first_sale(trades: Iterable[dict[str, Any]], requested_at: datetime) -> float | None:
    """Price of the first purchase of the parlay right after the request.

    Skips trades where the taker sold: those are bettors cashing out.
    """
    sales = []
    for trade in trades:
        if trade.get("taker_outcome_side") != "yes":
            continue
        at = parse_time(trade["created_time"])
        if 0 <= (at - requested_at).total_seconds() <= SALE_WINDOW_SECONDS:
            sales.append((at, float(trade["yes_price_dollars"])))
    return min(sales)[1] if sales else None


@dataclass(frozen=True)
class Sale:
    """One recorded request that somebody sold, and how it ended."""

    day: str
    fair: float               # our fair value when the request arrived
    recheck_fair: float | None  # the same a few seconds later
    paid: float               # what the bettor paid the winning seller
    payout: float             # 0 or 1 (or between, if a leg was voided)


@dataclass(frozen=True)
class MarginResult:
    margin: float
    sales: int
    wins: int
    avg_quote: float
    avg_payout: float
    net_per_contract: float
    error: float | None       # 95% range, None with fewer than 5 days of wins
    return_on_capital: float


def _day_clustered_error(values: Sequence[tuple[str, float]]) -> float | None:
    """95% range that treats a day's parlays as moving together, since they share games."""
    days: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0])
    for day, value in values:
        days[day][0] += value
        days[day][1] += 1
    k = len(days)
    if k < 5:
        return None
    mean = sum(v for _, v in values) / len(values)
    squares = sum((total - mean * count) ** 2 for total, count in days.values())
    return 1.96 * math.sqrt(squares * k / (k - 1)) / len(values)


def score(sales: Sequence[Sale], margin: float, *, last_look: bool = False) -> MarginResult:
    """What we would have made at ``margin``, winning only when strictly cheapest.

    ``last_look`` drops wins where the legs had moved past our quote by the
    recheck, as a seller could by not confirming. Kalshi penalises doing that often.
    """
    won: list[tuple[Sale, float]] = []
    for sale in sales:
        quote = quote_price(sale.fair, margin)
        if not quote < sale.paid - _TICK / 2:
            continue
        if last_look and sale.recheck_fair is not None and sale.recheck_fair > quote:
            continue
        won.append((sale, quote))
    if not won:
        return MarginResult(margin, len(sales), 0, 0.0, 0.0, 0.0, None, 0.0)
    nets = [(s.day, q - s.payout - maker_fee(q)) for s, q in won]
    n = len(won)
    total = sum(net for _, net in nets)
    return MarginResult(
        margin=margin,
        sales=len(sales),
        wins=n,
        avg_quote=sum(q for _, q in won) / n,
        avg_payout=sum(s.payout for s, _ in won) / n,
        net_per_contract=total / n,
        error=_day_clustered_error(nets),
        return_on_capital=total / sum(1 - q for _, q in won),
    )
