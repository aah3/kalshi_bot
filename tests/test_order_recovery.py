"""Lost answers and restarts: never send twice, never forget a live order."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import aiohttp
import pytest

import main
from execution import execution_manager
from metrics.blotter import Blotter
from strategy.high_prob_strategy import HighProbStrategy, PostFillMode
from tests.test_partial_fills import (  # noqa: F401
    T,
    Response,
    _signal,
    make_execution,
    real_config,
)
from trading.order_journal import OrderJournal

MISSING = Response(200, {"orders": [], "cursor": ""})


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr(execution_manager, "LOOKUP_BASE_SECONDS", 0.0)
    monkeypatch.setattr(execution_manager, "LOOKUP_MAX_SECONDS", 0.0)


def listed(client_order_id, order_id="o1", filled="0.00", remaining="1.00"):
    return {
        "client_order_id": client_order_id, "order_id": order_id, "ticker": T,
        "status": "resting" if float(remaining) else "executed",
        "fill_count_fp": filled, "remaining_count_fp": remaining,
    }


def submit(ex, **meta):
    return asyncio.run(ex.submit_order(_signal(client_order_id="c1", **meta)))


def posts(ex):
    return [r for r in ex._session.sent if "client_order_id" in r]


@pytest.mark.parametrize("failure", [
    asyncio.TimeoutError(),
    aiohttp.ServerDisconnectedError(),
    Response(409, "order_already_exists"),
    Response(503, "unavailable"),
])
def test_unclear_answer_is_looked_up_not_resent(failure):
    ex = make_execution(failure, Response(200, {"orders": [listed("other"), listed("c1")]}))
    order = submit(ex)
    assert order["order_id"] == "o1"
    assert "o1" in ex.open_orders
    assert len(posts(ex)) == 1
    assert ex.unresolved == set()


def test_lookup_keeps_asking_while_kalshi_is_down():
    ex = make_execution(
        asyncio.TimeoutError(), Response(503, ""), asyncio.TimeoutError(),
        Response(200, {"orders": [listed("c1")]}),
    )
    assert submit(ex)["order_id"] == "o1"


def test_order_that_was_never_placed_frees_the_strategy():
    ex = make_execution(asyncio.TimeoutError(), MISSING, MISSING, MISSING)
    assert submit(ex) is None
    assert ex.unresolved == set()


def test_shutdown_during_a_lookup_leaves_the_order_unresolved():
    ex = make_execution(asyncio.TimeoutError())
    ex._session.closed = False

    async def run():
        task = asyncio.create_task(ex.submit_order(_signal(client_order_id="c1")))
        while not ex.unresolved:
            await asyncio.sleep(0)
        ex._session.closed = True
        return await task

    ex._session.answers += [asyncio.TimeoutError()] * 5
    assert asyncio.run(run()) is None
    assert ex.unresolved == {"c1"}


def test_cancel_timeout_is_a_failed_cancel():
    ex = make_execution(asyncio.TimeoutError())
    assert asyncio.run(ex.cancel_order("o1")) is False


def test_shutdown_retries_failed_cancels(monkeypatch):
    async def no_sleep(_s):
        return None

    monkeypatch.setattr(execution_manager.asyncio, "sleep", no_sleep)
    ex = make_execution(asyncio.TimeoutError(), Response(200, {"reduced_by": "1.00"}))
    ex._open_orders["o1"] = {"ticker": T}
    asyncio.run(ex.cancel_all_orders())
    assert ex.open_orders == {}


# ── Restart ──────────────────────────────────────────────────────────────────

class Exchange:
    """Remembers orders and fills across bot restarts."""

    def __init__(self):
        self.orders: dict[str, dict] = {}
        self.fills: list[dict] = []
        self.cancelled: list[str] = []
        self._open_orders: dict = {}
        self.down = 0

    @property
    def open_orders(self):
        return dict(self._open_orders)

    def rest(self, order_id, client_order_id, contracts=1):
        self.orders[order_id] = listed(client_order_id, order_id, "0", str(contracts))

    def fill(self, order_id, contracts, price, action):
        o = self.orders[order_id]
        o["fill_count_fp"] = str(float(o["fill_count_fp"]) + contracts)
        o["remaining_count_fp"] = str(float(o["remaining_count_fp"]) - contracts)
        if float(o["remaining_count_fp"]) == 0:
            o["status"] = "executed"
        self.fills.append({
            "trade_id": f"x{len(self.fills)}", "order_id": order_id, "ticker": T,
            "side": "yes", "action": action, "count_fp": str(contracts),
            "yes_price_dollars": f"{price / 100:.2f}",
        })
        return self.fills[-1]

    async def fetch_order(self, order_id):
        if self.down:
            self.down -= 1
            raise RuntimeError("503")
        raw = self.orders.get(order_id)
        return execution_manager._parse_order(raw) if raw else None

    async def find_order(self, ticker, client_order_id, since=None):
        return next(
            (execution_manager._parse_order(o) for o in self.orders.values()
             if o["client_order_id"] == client_order_id), None,
        )

    async def fetch_order_fills(self, order_id):
        return [f for f in self.fills if f["order_id"] == order_id]

    async def cancel_order(self, order_id, ticker=None):
        self.cancelled.append(order_id)
        self.orders[order_id].update(status="canceled", remaining_count_fp="0")
        return True

    def record_fill(self, _fill):
        pass


@pytest.fixture
def restart(monkeypatch, tmp_path):
    """Returns a function that starts a fresh bot on the same database."""
    exchange = Exchange()

    def start(recover=True):
        journal = OrderJournal(tmp_path / "hp.db")
        strategy = HighProbStrategy(post_fill_mode=PostFillMode.TAKE_PROFIT_AND_STOP)
        for name, value in {
            "_blotter": Blotter(str(tmp_path / "hp.db")), "_store": None,
            "_execution": exchange, "_circuit_breaker": None, "_alert_manager": None,
            "_strategy": strategy, "_order_journal": journal, "_active_trades": {},
            "_pending_orders": {}, "_inflight_submits": {}, "_order_fills": {},
            "_processed_fill_ids": set(), "_shutdown_event": asyncio.Event(),
        }.items():
            monkeypatch.setattr(main, name, value)
        if recover:
            main._restore_active_trades_from_blotter()
            asyncio.run(main._recover_orders())
            main._restore_strategy_positions_from_blotter()
            main._restore_active_trades_from_blotter()
        return strategy

    return SimpleNamespace(start=start, exchange=exchange)


def sent(order_id, client_order_id, trade_type):
    main._order_journal.sending(client_order_id, {
        "ticker": T, "trade_type": trade_type, "side": "yes", "strategy": "high_prob",
        "trade_id": main._active_trades.get(T),
    })
    if order_id:
        main._order_journal.accepted(client_order_id, order_id)


def held(restart):
    """A run that bought one contract at 80 and rested a take-profit."""
    ex = restart.exchange
    restart.start()
    ex.rest("e1", "ce")
    sent("e1", "ce", "entry")
    main._pending_orders["e1"] = {"ticker": T, "trade_type": "entry", "side": "yes"}
    main.on_fill_received(main.normalize_fill_message(ex.fill("e1", 1, 80, "buy")))
    ex.rest("tp1", "ct")
    sent("tp1", "ct", "exit")
    return ex


def open_contracts():
    return sum(x.contracts for x in main._blotter.query_legs(ticker=T, status="open"))


def test_restart_cancels_only_our_own_resting_order(restart):
    ex = held(restart)
    ex.rest("operator", "typed-by-hand")
    strategy = restart.start()
    assert ex.cancelled == ["tp1"]
    assert strategy.get_position(T).state.value == "entered"
    assert open_contracts() == 1                    # the entry is not booked twice
    assert main._order_journal.open_orders() == []


def test_take_profit_filled_while_down_is_booked_and_not_sold_again(restart):
    ex = held(restart)
    ex.fill("tp1", 1, 95, "sell")
    strategy = restart.start()
    assert strategy.get_position(T) is None
    trade = main._blotter.query_trades(ticker=T)[0]
    assert trade.status == "closed"
    assert trade.net_pnl_cents == 15 - trade.total_fees_cents
    assert main._active_trades == {} and main._pending_orders == {}
    restart.start()
    assert len(main._blotter.query_trades(ticker=T)) == 1


def test_entry_sent_just_before_a_crash_is_adopted(restart):
    ex = restart.exchange
    restart.start()
    sent(None, "ce", "entry")                       # crashed before the answer
    ex.rest("e1", "ce")
    ex.fill("e1", 1, 80, "buy")
    strategy = restart.start()
    assert strategy.get_position(T).entry_price_cents == 80
    assert open_contracts() == 1


def test_recovery_waits_for_kalshi(restart, monkeypatch):
    ex = held(restart)
    ex.down = 3
    real_sleep = asyncio.sleep
    monkeypatch.setattr(main.asyncio, "sleep", lambda _s: real_sleep(0))
    restart.start()
    assert ex.cancelled == ["tp1"]


def test_position_kalshi_does_not_hold_is_not_managed(restart):
    held(restart)
    strategy = restart.start()
    pos = SimpleNamespace(ticker=T, side="yes", contracts=1.0)
    assert main._drop_unheld_positions(SimpleNamespace(positions=[pos])) == []
    assert strategy.get_position(T) is not None
    assert main._drop_unheld_positions(SimpleNamespace(positions=[])) == [T]
    assert strategy.get_position(T) is None
    assert T in main._reservation_tickers()         # still blocks new entries


def test_settlement_frees_the_position_slot(restart):
    from strategy.position_limits import count_open_positions

    held(restart)
    strategy = restart.start()
    main._pending_orders["tp2"] = {"ticker": T, "trade_type": "exit"}
    assert count_open_positions(strategy) == 1
    trade_id = main._active_trades[T]
    for leg in main._blotter.get_legs_for_trade(trade_id):
        main._blotter.close_leg(leg.leg_id, 100, "settlement", resolution="yes")
    main._blotter.close_trade(trade_id, resolution="yes")
    main._on_market_settled(T)
    assert count_open_positions(strategy, extra_tickers=main._reservation_tickers()) == 0


def test_cancelled_order_stops_holding_the_slot(restart):
    restart.start()
    ex = restart.exchange
    ex.cancel_reduced_by = {"a": 1.0, "b": 0.0}
    main._pending_orders["a"] = {"ticker": T, "size": 1.0}
    main._pending_orders["b"] = {"ticker": T, "size": 1.0}
    asyncio.run(main._order_left_the_book("a"))
    asyncio.run(main._order_left_the_book("b"))
    assert set(main._pending_orders) == {"b"}       # filled, and the fill is still due
