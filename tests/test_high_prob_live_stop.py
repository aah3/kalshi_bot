"""
tests/test_high_prob_live_stop.py

The high_prob stop-loss must reach the exchange. Drives ``main.on_tick`` with
the production sleeve's settings against a fake exchange: no network, no orders.
"""

from __future__ import annotations

import asyncio
import importlib
import sys
from types import SimpleNamespace

import pytest

import main
from strategy.factory import build_strategy

TICKER = "KXTEST-A"
_STACK = ("main", "strategy.", "risk.", "discovery.", "execution.", "trading.")


class FakeExchange:
    """Accepts orders; IOC orders priced through the bid fill, the rest expire."""

    jurisdiction_blocked = False

    def __init__(self) -> None:
        self.bid = 0
        self.sent: list[tuple[str, str, int, int]] = []  # phase, tif, limit, contracts
        self.cancels: list[str] = []
        self.live: set[str] = set()
        self.missing_orders: set[str] = set()
        self.stop_misses = 0         # next N stops find no buyer
        self.omit_fill_count = False
        self.cancel_down = False     # network / rate-limit failure
        self._open_orders: dict[str, dict] = {}

    @property
    def open_orders(self):
        return dict(self._open_orders)

    async def submit_order(self, sig):
        meta = sig.meta
        contracts = max(sig.size_cents // sig.limit_price, 1)
        self.sent.append((meta["phase"], meta["time_in_force"], sig.limit_price, contracts))
        oid = f"o{len(self.sent)}"
        if meta["time_in_force"] == "gtc":
            self.live.add(oid)
            return {"order_id": oid, "status": "resting", "fill_count": 0,
                    "remaining_count": contracts}
        filled = meta["action"] == "buy" or sig.limit_price <= self.bid
        if meta["phase"] == "stop_loss" and self.stop_misses > 0:
            self.stop_misses -= 1
            filled = False
        order = {"order_id": oid, "status": "executed" if filled else "canceled",
                 "fill_count": contracts if filled else 0, "remaining_count": 0}
        if self.omit_fill_count:
            del order["fill_count"]
        return order

    async def cancel_order(self, order_id, ticker=None):
        self.cancels.append(order_id)
        if self.cancel_down:
            return False
        if order_id not in self.live:
            self.missing_orders.add(order_id)
            return False
        self.live.discard(order_id)
        return True

    def phases(self):
        return [s[0] for s in self.sent]


class _Store:
    def record_signal(self, _):
        pass


@pytest.fixture
def exchange(monkeypatch):
    # Other test modules leave partial config stubs behind; use the real one.
    monkeypatch.delitem(sys.modules, "config", raising=False)
    cfg = importlib.import_module("config")
    monkeypatch.setitem(sys.modules, "config", cfg)
    for name, mod in list(sys.modules.items()):
        if name.startswith(_STACK) and hasattr(mod, "config"):
            monkeypatch.setattr(mod, "config", cfg)
    cfg.MAX_POSITION_CENTS = 100
    cfg.HP_USE_FEE_ADJUSTED_ROI = False

    from risk.circuit_breaker import CircuitBreaker

    async def noop():
        pass

    ex = FakeExchange()
    # config/instances/hp_sports_favorites.prod.yaml
    strat = build_strategy(
        "high_prob", [TICKER], hp_min_yes_ask=70, hp_entry_mode="cross_spread",
        hp_exit_mode="cross_spread", hp_post_fill="tp_and_stop", hp_stake_cents=100,
        hp_take_profit_pct=0.25, hp_stop_loss=0.10, hp_max_cycles=0,
    )
    for name, value in {
        "_strategy": strat, "_execution": ex, "_store": _Store(), "_blotter": None,
        "_circuit_breaker": CircuitBreaker(noop), "_alert_manager": None,
        "_live_rules": None, "_portfolio_snapshot": None,
        "_max_concurrent_positions": 0, "_pending_orders": {}, "_inflight_submits": {},
    }.items():
        monkeypatch.setattr(main, name, value)
    monkeypatch.setattr(main, "_exit_cancel_failures", {}, raising=False)
    return ex


@pytest.fixture
def clock(monkeypatch):
    """Controls the strategy's clock, so retry delays need no real waiting."""
    from strategy import high_prob_strategy

    now = SimpleNamespace(t=1000.0)
    monkeypatch.setattr(
        high_prob_strategy, "time", SimpleNamespace(monotonic=lambda: now.t),
    )
    return now


def _ticks(ex, *books):
    async def go():
        for bid, ask in books:
            ex.bid = bid
            await main.on_tick({
                "ticker": TICKER, "best_bid": bid, "best_ask": ask, "spread": ask - bid,
            })
    asyncio.run(go())


def _enter(ex):
    """Buy one contract at 75c and let the take-profit go out."""
    _ticks(ex, (74, 75))
    main._strategy.on_fill({
        "ticker": TICKER, "side": "yes", "price": 75, "contracts": 1,
        "size_cents": 75, "order_id": "o1",
    })
    _ticks(ex, (74, 75))


def test_take_profit_rests_and_the_stop_replaces_it(exchange):
    _enter(exchange)
    assert exchange.sent[1] == ("exit", "gtc", 94, 1)
    _ticks(exchange, (60, 62))
    assert exchange.cancels == ["o2"] and exchange.live == set()
    assert exchange.sent[2:] == [("stop_loss", "ioc", 60, 1)]


def test_stop_is_sent_when_the_take_profit_is_already_gone(exchange):
    """The loop: every stop tried to cancel a dead order, then gave up."""
    _enter(exchange)
    exchange.live.clear()
    _ticks(exchange, *[(60, 62)] * 6)
    assert exchange.phases() == ["entry", "exit", "stop_loss"]
    assert exchange.cancels == ["o2"] * 3


def test_stop_waits_while_the_take_profit_may_still_be_live(exchange):
    _enter(exchange)
    exchange.cancel_down = True
    _ticks(exchange, *[(60, 62)] * 6)
    # No stop beside a live take-profit, and no second take-profit either.
    assert exchange.phases() == ["entry", "exit"]
    exchange.cancel_down = False
    _ticks(exchange, (60, 62))
    assert exchange.phases() == ["entry", "exit", "stop_loss"]


def test_stop_never_sells_more_than_it_holds(exchange):
    """75c of stake at a 35c stop used to size as 2 contracts."""
    _enter(exchange)
    _ticks(exchange, (35, 37))
    assert exchange.sent[-1] == ("stop_loss", "ioc", 35, 1)


def test_unfilled_stop_is_resent_at_the_new_bid(exchange, clock):
    _enter(exchange)
    exchange.stop_misses = 1
    _ticks(exchange, (60, 62))
    assert main._pending_orders.keys() == {"o1", "o2"}  # the dead stop is not tracked
    clock.t += 0.5
    _ticks(exchange, (55, 57), (55, 57))
    assert exchange.sent[2:] == [("stop_loss", "ioc", 60, 1), ("stop_loss", "ioc", 55, 1)]


def test_stop_resends_back_off(exchange, clock):
    _enter(exchange)
    exchange.stop_misses = 100
    sent_at = []
    for _ in range(400):  # 40 seconds of ticks, 10 per second
        before = len(exchange.sent)
        _ticks(exchange, (60, 62))
        if len(exchange.sent) > before:
            sent_at.append(round(clock.t - 1000, 1))
        clock.t += 0.1
    gaps = [b - a for a, b in zip(sent_at, sent_at[1:])]
    assert gaps == pytest.approx([0.5, 1, 2, 4, 8, 8, 8, 8], abs=0.11)
    # The take-profit is not posted again below the stop.
    assert exchange.phases().count("exit") == 1


def test_take_profit_returns_if_the_price_recovers(exchange, clock):
    _enter(exchange)
    exchange.stop_misses = 1
    _ticks(exchange, (60, 62), (74, 76))
    assert exchange.sent[-1] == ("exit", "gtc", 94, 1)


@pytest.mark.parametrize("omit_fill_count", [False, True])
def test_stop_is_not_resent_unless_zero_fill_is_confirmed(exchange, clock, omit_fill_count):
    _enter(exchange)
    exchange.omit_fill_count = omit_fill_count
    exchange.stop_misses = 1 if omit_fill_count else 0
    _ticks(exchange, (60, 62))
    clock.t += 60
    _ticks(exchange, (55, 57))
    assert exchange.phases().count("stop_loss") == 1
