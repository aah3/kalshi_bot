"""
strategy/favorite_dips.py — buy a heavy favorite only if it dips

The rule and the money limits, with no connection to Kalshi: this file cannot send
an order. tools/favorite_dips.py runs it in practice mode.

The 70c rule is the one being tested in the weekly check. Do not change it here:
  1. Look once per game, before it starts.
  2. If a side of the game winner market is priced at 90c or more (the middle of bid
     and ask) and the spread is 10c or less, leave a buy order for it at 70c.
     A second account does the same at 80c, to compare.
  3. Leave the order in until the game ends, and hold a filled bet to the end.
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from metrics.fees import trading_fee_cents
from risk.trading_day import trading_day_start

ORDER_PRICES = (70, 80)      # cents, each with its own account


@dataclass(frozen=True)
class Settings:
    bankroll_dollars: float = 1000
    bet_pct: float = 0.5
    max_committed_pct: float = 25
    daily_loss_pct: float = 5
    high_start_cents: float = 95    # favorites starting here or higher get a bigger bet
    high_start_times: float = 2
    tennis_times: float = 0.5

    def __post_init__(self) -> None:
        for f in fields(self):
            value = getattr(self, f.name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not value > 0:
                raise ValueError(f"{f.name} must be a number above 0, not {value!r}")
            if f.name.endswith("_pct") and value > 100:
                raise ValueError(f"{f.name} cannot be over 100")
        if self.bet_pct * max(1, self.high_start_times) * max(1, self.tennis_times) > self.max_committed_pct:
            raise ValueError("the largest bet is over max_committed_pct, so it would never fit")

    def times(self, start: float, tennis: bool) -> float:
        """How many normal bets to put on this favorite. start is its price before the game, in dollars."""
        high = round(100 * start, 2) >= self.high_start_cents
        return (self.high_start_times if high else 1) * (self.tennis_times if tennis else 1)


def load_settings(path: str | Path) -> Settings:
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{path} must hold 'name: value' lines")
    unknown = set(data) - {f.name for f in fields(Settings)}
    if unknown:
        raise ValueError(f"Unknown setting in {path}: {', '.join(sorted(map(str, unknown)))}")
    return Settings(**data)


@dataclass
class Order:
    ticker: str
    event: str
    side: str               # "yes" or "no"
    start: float            # the favorite's price when we looked, in dollars
    contracts: int
    placed: float
    filled: float | None = None
    price: int = 70         # cents; lines saved before the 80c order existed have no price
    base: int = 0           # contracts in a normal bet at that moment; 0 on lines saved when all bets were normal

    @property
    def cost_cents(self) -> int:
        return order_cost(self.contracts, self.price)


def order_cost(contracts: int, price: int) -> int:
    """Price plus fee, the most this order can lose."""
    return contracts * price + trading_fee_cents(price, contracts, is_taker=False)


def choose(picks: list[dict[str, Any]]) -> dict[str, Any] | None:
    """One bet per game. With a draw possible, two sides can qualify: 'A wins' and 'B does
    not win'. Take the team to win if there is one, otherwise the higher price."""
    return max(picks, key=lambda p: (p["side"] == "yes", p["middle"]), default=None)


@dataclass
class Account:
    """Open orders, the bankroll, and whether the next order is allowed."""

    settings: Settings
    price: int = 70                                                 # of every order, in cents
    open: dict[str, Order] = field(default_factory=dict)            # by ticker
    booked: list[tuple[float, int]] = field(default_factory=list)   # (when the game ended, profit in cents)

    @property
    def bankroll_cents(self) -> int:
        return round(self.settings.bankroll_dollars * 100) + sum(profit for _, profit in self.booked)

    @property
    def committed_cents(self) -> int:
        # A waiting order counts in full: it can fill at any moment.
        return sum(order.cost_cents for order in self.open.values())

    def daily_loss_reached(self, now: float) -> bool:
        day = trading_day_start(datetime.fromtimestamp(now, timezone.utc)).timestamp()
        today = sum(profit for at, profit in self.booked if at >= day)
        return -today >= (self.bankroll_cents - today) * self.settings.daily_loss_pct / 100

    def contracts(self, times: float = 1) -> int:
        """What this many normal bets buy, fee included."""
        budget = self.bankroll_cents * self.settings.bet_pct * times / 100
        contracts = max(0, int(budget // self.price))
        while contracts and order_cost(contracts, self.price) > budget:
            contracts -= 1
        return contracts

    def size(self, now: float, times: float = 1) -> tuple[int, str]:
        """How many contracts to order now. If 0, the second value says why."""
        if self.daily_loss_reached(now):
            return 0, "daily loss limit"
        contracts = self.contracts(times)
        if not contracts:
            return 0, "bankroll too small"
        if self.committed_cents + order_cost(contracts, self.price) > self.bankroll_cents * self.settings.max_committed_pct / 100:
            return 0, "money cap"
        return contracts, ""

    def close(self, ticker: str, paid: float, at: float) -> int:
        """The game ended and our side paid this many dollars per contract. Returns the profit in cents."""
        order = self.open.pop(ticker)
        if order.filled is None:
            return 0
        profit = round(order.contracts * paid * 100) - order.cost_cents
        self.booked.append((at, profit))
        return profit
