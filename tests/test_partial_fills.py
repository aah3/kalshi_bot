"""Orders that fill in pieces: the rest must stay tracked, managed and booked."""

from __future__ import annotations

import asyncio
import importlib
import sys
from types import SimpleNamespace

import pytest

import main
from execution.execution_manager import ExecutionManager
from execution.rate_limiter import RateLimiter
from metrics.blotter import Blotter
from strategy import green_up_strategy, high_prob_strategy
from strategy.base_strategy import Side, Signal
from strategy.green_up_strategy import GreenUpStrategy
from strategy.high_prob_strategy import EntryPriceMode, HighProbStrategy, PostFillMode

T = "KXTEST-A"


class Response:
    def __init__(self, status, body):
        self.status, self.body = status, body

    async def json(self):
        return self.body

    async def text(self):
        return str(self.body)


class Http:
    """Answers requests from a queue and keeps what was sent."""

    closed = False

    def __init__(self, *answers):
        self.answers, self.sent = list(answers), []

    async def _next(self, _url, **kw):
        import json

        self.sent.append(json.loads(kw["data"]) if kw.get("data") else kw)
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    post = delete = get = _next


def make_execution(*answers) -> ExecutionManager:
    ex = ExecutionManager(
        SimpleNamespace(sign_request=lambda *a, **k: {}), RateLimiter()
    )
    ex._session = Http(*answers)
    return ex


@pytest.fixture(autouse=True)
def real_config(monkeypatch):
    """Other test modules leave partial config stubs behind; use the real one."""
    monkeypatch.delitem(sys.modules, "config", raising=False)
    cfg = importlib.import_module("config")
    monkeypatch.setitem(sys.modules, "config", cfg)
    for name, mod in list(sys.modules.items()):
        if name.startswith(("main", "strategy.", "execution.")) and hasattr(mod, "config"):
            monkeypatch.setattr(mod, "config", cfg)
    cfg.STOP_LOSS_ESCALATE_SECONDS = 5.0
    return cfg


@pytest.fixture
def bot(monkeypatch, real_config):
    clock = SimpleNamespace(now=1000.0)
    for module in (green_up_strategy, high_prob_strategy):
        monkeypatch.setattr(
            module, "time", SimpleNamespace(monotonic=lambda: clock.now)
        )
    for name, value in {
        "_blotter": Blotter(":memory:"), "_store": None,
        "_execution": make_execution(),
        "_circuit_breaker": None, "_alert_manager": None, "_active_trades": {},
        "_pending_orders": {}, "_inflight_submits": {}, "_processed_fill_ids": set(),
        "_order_fills": {},
    }.items():
        monkeypatch.setattr(main, name, value)

    seq = iter(range(1000))

    def fill(order_id, contracts, price, side="yes", **extra):
        main.on_fill_received({
            "ticker": T, "order_id": order_id, "trade_id": f"f{next(seq)}",
            "side": side, "price": price,
            "yes_price": price if side == "yes" else 100 - price,
            "contracts": contracts, "size_cents": contracts * price, **extra,
        })

    def submitted(order_id, phase, sig, filled, resting=0):
        """The exchange accepted ``sig``."""
        meta = sig.meta if sig else {}
        main._track_submitted_order(
            {"order_id": order_id, "ticker": T, "fill_count": filled,
             "remaining_count": resting,
             "status": "resting" if resting else "executed" if filled else "canceled"},
            ticker=T, phase=phase, meta=meta,
            signal_obj=sig or SimpleNamespace(limit_price=0),
            submit_ctx={"ticker": T, "trade_type": phase, "meta": {}, "strategy": "",
                        "side": "yes", "trade_id": main._active_trades.get(T)},
        )

    return SimpleNamespace(clock=clock, fill=fill, submitted=submitted)


def high_prob(bot, contracts=5, price=80) -> HighProbStrategy:
    s = main._strategy = HighProbStrategy(
        min_yes_ask=70, max_yes_ask=84, min_roi_pct=0.0, stop_loss_pct=0.10,
        take_profit_pct=0.10, exit_price_mode=EntryPriceMode.CROSS_SPREAD,
        post_fill_mode=PostFillMode.TAKE_PROFIT_AND_STOP,
    )
    enter(bot, s, contracts, price)
    return s


def green_up(bot, contracts=5, price=25) -> GreenUpStrategy:
    s = main._strategy = GreenUpStrategy(
        entry_max_price=30, hedge_trigger_price=35, stop_loss_cents=10,
        exit_price_mode=EntryPriceMode.CROSS_SPREAD,
    )
    s._stop_loss_time_allowed = lambda _t: (True, "")
    enter(bot, s, contracts, price)
    return s


def enter(bot, strategy, contracts, price):
    strategy.add_watch_ticker(T)
    pos = strategy.get_position(T)
    pos.state = type(pos.state)("watching")
    main._pending_orders["entry"] = {
        "ticker": T, "trade_type": "entry", "meta": {}, "strategy": "", "side": "yes",
        "expected_fills": contracts,
    }
    bot.fill("entry", contracts, price)


def tick(bid, ask):
    return {"ticker": T, "best_bid": bid, "best_ask": ask, "spread": ask - bid}


def held_in_blotter() -> int:
    return sum(leg.contracts for leg in main._blotter.query_legs(ticker=T, status="open"))


def contracts_of(sig) -> int:
    return sig.size_cents // sig.limit_price


def test_high_prob_stop_sells_the_rest_after_a_partial_fill(bot):
    s = high_prob(bot)
    stop = s.evaluate(tick(70, 72))
    assert stop.meta["phase"] == "stop_loss" and contracts_of(stop) == 5
    assert stop.meta["reduce_only"]
    bot.submitted("s1", "stop_loss", stop, filled=3)
    bot.fill("s1", 1, 70)
    bot.fill("s1", 2, 70)       # second piece of the same order
    assert held_in_blotter() == 2
    assert T in main._active_trades

    assert s.evaluate(tick(70, 72)) is None      # wait for late pieces
    bot.clock.now += 5
    again = s.evaluate(tick(69, 72))
    assert contracts_of(again) == 2
    bot.submitted("s2", "stop_loss", again, filled=2)
    bot.fill("s2", 2, 69)
    assert s.get_position(T).state.value == "closed"
    assert held_in_blotter() == 0
    assert main._active_trades == {} and main._pending_orders == {}
    trade = main._blotter.query_trades(ticker=T)[0]
    gross = 3 * (70 - 80) + 2 * (69 - 80)
    assert trade.status == "stopped"
    assert trade.net_pnl_cents == gross - trade.total_fees_cents


def test_high_prob_take_profit_keeps_resting_after_a_partial_fill(bot):
    s = high_prob(bot)
    tp = s.evaluate(tick(80, 82))
    ex = main._execution
    order = {"order_id": "tp", "ticker": T, "fill_count": 0, "remaining_count": 5}
    ex._open_orders["tp"] = order
    bot.submitted("tp", "exit", tp, filled=0, resting=5)
    bot.fill("tp", 2, 88)
    assert "tp" in ex.open_orders and "tp" in main._pending_orders
    assert s.evaluate(tick(80, 82)) is None      # no second take-profit
    stop = s.evaluate(tick(70, 72))
    assert stop.meta["cancel_order_id"] == "tp"
    assert contracts_of(stop) == 3
    bot.fill("tp", 3, 88)
    assert "tp" not in ex.open_orders
    assert held_in_blotter() == 0


def test_green_up_stop_keeps_the_rest_after_a_partial_fill(bot):
    s = green_up(bot)
    stop = s.evaluate(tick(14, 16))
    assert contracts_of(stop) == 5
    bot.submitted("s1", "stop_loss", stop, filled=0, resting=5)
    bot.fill("s1", 2, 86, side="no")             # sell YES at 14 reported as buy NO
    pos = s.get_position(T)
    assert pos.state.value == "stopping" and pos.stop_order_id == "s1"
    assert held_in_blotter() == 3

    replace = s.evaluate(tick(12, 14))
    assert replace.meta["cancel_order_id"] == "s1"
    assert contracts_of(replace) == 3
    bot.fill("s1", 3, 86, side="no")
    assert s.get_position(T).state.value == "stopped"
    assert held_in_blotter() == 0 and T not in main._active_trades


def test_replacement_stop_never_exceeds_what_the_cancelled_one_had_left(monkeypatch):
    ex = SimpleNamespace(cancel_reduced_by={"s1": 2.0, "s2": 0.0})
    monkeypatch.setattr(main, "_execution", ex)
    sig = SimpleNamespace(size_cents=5 * 12, limit_price=12)
    assert main._cap_at_unsold(sig, "s1")
    assert sig.size_cents == 2 * 12
    assert not main._cap_at_unsold(sig, "s2")
    assert main._cap_at_unsold(sig, "unknown")


@pytest.mark.parametrize("make", [high_prob, green_up])
def test_entry_filled_in_pieces_is_held_in_full(bot, make):
    s = make(bot, contracts=2)
    price = s.get_position(T).entry_price_cents
    main._pending_orders["entry"] = {
        "ticker": T, "trade_type": "entry", "meta": {}, "strategy": "", "side": "yes",
        "expected_fills": 5,
    }
    bot.fill("entry", 3, price)
    assert s.get_position(T).entry_contracts == 5
    assert s.get_position(T).entry_stake_cents == 5 * price
    assert held_in_blotter() == 5
    assert main._pending_orders == {}


def test_hedge_that_found_no_seller_is_resent_and_the_stop_still_works(bot):
    s = green_up(bot)
    hedge = s.evaluate(tick(36, 38))
    assert hedge.meta["phase"] == "hedge"
    bot.submitted("h1", "hedge", hedge, filled=0)
    assert main._pending_orders == {}
    assert s.evaluate(tick(36, 38)) is None      # short wait, no order storm
    assert s.evaluate(tick(14, 16)).meta["phase"] == "stop_loss"

    s = green_up(bot)
    bot.submitted("h2", "hedge", s.evaluate(tick(36, 38)), filled=0)
    bot.clock.now += 2
    assert s.evaluate(tick(36, 38)).meta["phase"] == "hedge"


def test_fills_that_beat_the_order_response_leave_nothing_pending(bot):
    s = high_prob(bot)
    stop = s.evaluate(tick(70, 72))
    main._inflight_submits[T] = {
        "ticker": T, "trade_type": "stop_loss", "meta": {}, "strategy": "", "side": "yes",
        "trade_id": main._active_trades[T],
    }
    bot.fill("s1", 2, 70)
    bot.fill("s1", 3, 70)
    bot.submitted("s1", "stop_loss", stop, filled=5)
    assert held_in_blotter() == 0
    assert main._reservation_tickers() == set()


def _signal(**meta):
    return Signal(
        ticker=T, side=Side.YES, size_cents=350, limit_price=70, edge=0.0,
        edge_to_vig=0.0, confidence=0.7, strategy="s", meta={"action": "sell", **meta},
    )


def test_partly_filled_resting_order_stays_cancellable():
    async def run():
        ex = make_execution(
            Response(201, {"order_id": "o", "fill_count": "1.00", "remaining_count": "4.00"}),
            Response(200, {"order_id": "o", "reduced_by": "2.00"}),
        )
        await ex.submit_order(_signal())
        ex.record_fill({"order_id": "o", "contracts": 1})
        ex.record_fill({"order_id": "o", "contracts": 2})
        assert "o" in ex.open_orders
        await ex.cancel_all_orders()
        assert ex.open_orders == {}
        assert ex.cancel_reduced_by == {"o": 2.0}

    asyncio.run(run())


def test_reduce_only_is_sent_on_ioc_only():
    async def run():
        ok = {"order_id": "o", "fill_count": "0", "remaining_count": "0"}
        ex = make_execution(Response(201, ok), Response(201, dict(ok)))
        await ex.submit_order(_signal(time_in_force="ioc", reduce_only=True))
        await ex.submit_order(_signal(time_in_force="gtc", reduce_only=True))
        return ex._session.sent

    ioc, gtc = asyncio.run(run())
    assert ioc["reduce_only"] is True
    assert "reduce_only" not in gtc
