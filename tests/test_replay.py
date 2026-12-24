"""
tests/test_replay.py

P&L and fill-simulation tests for the offline replayer (tools/replay.py).

Every test writes a small recording to disk and runs it through the real
strategy, so the numbers cover signal → fill → strategy state → P&L.
No network and no orders.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import sys

import pytest

import tools.replay as replay
from metrics.fees import trading_fee_cents as fee
from strategy.base_strategy import Side, Signal

TICKER = "KXTEST-A"
_STACK = ("tools.replay", "strategy.", "risk.", "discovery.", "ingestion.", "metrics.")


@pytest.fixture(autouse=True)
def _config(monkeypatch):
    """
    Run against the real config with fixed risk and fee values.

    Other test modules leave partial ``config`` stubs in ``sys.modules``, so load
    a fresh copy and point every module that holds a ``config`` at it.
    """
    monkeypatch.delitem(sys.modules, "config")
    cfg = importlib.import_module("config")
    monkeypatch.setitem(sys.modules, "config", cfg)
    for name, mod in list(sys.modules.items()):
        if name.startswith(_STACK) and hasattr(mod, "config"):
            monkeypatch.setattr(mod, "config", cfg)

    cfg.FEE_TAKER_RATE = 0.07
    cfg.FEE_MAKER_RATE = 0.0175
    cfg.MAX_POSITION_CENTS = 10_000
    cfg.MAX_OPEN_POSITIONS = 20
    cfg.MAX_SECTOR_CONCENTRATION = 1.0
    cfg.RISK_SCOPE = "account"
    cfg.KELLY_DIVISOR = 4
    cfg.STOP_LOSS_ESCALATE_SECONDS = 120.0
    cfg.STOP_LOSS_CLOSE_WINDOW_MINUTES = 5.0


# ── Helpers ───────────────────────────────────────────────────────────────────

def _legacy(bid, ask, ticker=TICKER):
    return {"type": "orderbook_snapshot", "msg": {
        "market_ticker": ticker,
        "yes": {
            "bids": [{"price": bid, "quantity": 500}] if bid else [],
            "asks": [{"price": ask, "quantity": 500}] if ask else [],
        },
    }}


def _run(tmp_path, books, strategy, **kwargs):
    """Replay ``books`` ((bid, ask) pairs or raw messages) and return (engine, summary)."""
    path = tmp_path / "rec.jsonl"
    with open(path, "w", encoding="utf-8") as f:
        for i, b in enumerate(books):
            msg = b if isinstance(b, dict) else _legacy(*b)
            f.write(json.dumps({"ts_us": 1_700_000_000_000_000 + i, "raw": json.dumps(msg)}) + "\n")
    engine = replay.ReplayEngine(str(path), 0, strategy, kwargs)
    return engine, asyncio.run(engine.run())


def _fills(summary):
    return [s for s in summary["signal_log"] if s["filled"]]


GREEN_UP = dict(
    entry_max=30, hedge_trigger=68, stop_loss=10, hedge_mode="full_green",
    gu_entry_mode="cross_spread", gu_exit_mode="cross_spread", gu_max_cycles=1,
)
HIGH_PROB = dict(
    hp_min_yes_ask=85, hp_max_yes_ask=97, hp_entry_mode="cross_spread",
    hp_exit_mode="passive", hp_stake_cents=900, hp_take_profit_offset=5,
    hp_stop_loss_cents=10, hp_max_cycles=1,
)


@pytest.fixture
def no_fee_gate(monkeypatch):
    """Let high_prob enter at 90c; fees could otherwise fail its ROI gate."""
    monkeypatch.setattr(replay.config, "HP_USE_FEE_ADJUSTED_ROI", False)


# ── 1. Hedge P&L ──────────────────────────────────────────────────────────────

def test_full_green_hedge_locks_100_minus_both_legs(tmp_path):
    engine, s = _run(tmp_path, [(23, 25), (70, 72)], "green_up", **GREEN_UP)
    entry, hedge = _fills(s)
    n = entry["contracts"]
    assert (entry["fill_price"], hedge["fill_price"]) == (25, 30)
    assert n > 1 and hedge["contracts"] == n
    # YES at 25 plus NO at 30 always pays 100: 45c a pair, less fees on both legs.
    assert s["total_pnl_cents"] == n * (100 - 25 - 30) - fee(25, n) - fee(30, n)
    assert s["open_positions"] == []


def test_hedge_above_cost_is_a_loss(tmp_path):
    """Selling out below entry through the NO leg must not show a profit."""
    engine = replay.ReplayEngine("unused", 0, "green_up", {})
    engine._book_buy(TICKER, "yes", 60, 10)
    assert engine._book_buy(TICKER, "no", 55, 10) == (
        10 * (100 - 60 - 55) - fee(60, 10) - fee(55, 10)
    )


def test_stake_back_hedge_books_pairs_and_leaves_the_rest_open(tmp_path):
    kw = {**GREEN_UP, "hedge_mode": "stake_back"}
    engine, s = _run(tmp_path, [(23, 25), (70, 72)], "green_up", **kw)
    entry, hedge = _fills(s)
    n, h = entry["contracts"], hedge["contracts"]
    assert 0 < h < n
    entry_cost = n * 25 + fee(25, n)
    pair_cost = entry_cost * h // n
    assert s["total_pnl_cents"] == h * (100 - 30) - fee(30, h) - pair_cost
    [left] = s["open_positions"]
    assert (left["side"], left["contracts"], left["mark_price"]) == ("yes", n - h, 70)
    assert s["open_pnl_cents"] == (n - h) * 70 - (entry_cost - pair_cost)


# ── 2. Stop sells ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("exit_mode", ["cross_spread", "passive", "market"])
def test_green_up_stop_sells_at_the_bid(tmp_path, exit_mode):
    kw = {**GREEN_UP, "gu_exit_mode": exit_mode}
    engine, s = _run(tmp_path, [(23, 25), (14, 17)], "green_up", **kw)
    entry, stop = _fills(s)
    n = entry["contracts"]
    assert (stop["phase"], stop["action"], stop["fill_price"]) == ("stop_loss", "sell", 14)
    assert s["total_pnl_cents"] == n * (14 - 25) - fee(25, n) - fee(14, n)
    assert s["open_positions"] == []
    assert engine._strategy.get_position(TICKER).state.value in ("stopped", "closed")


def test_high_prob_stop_sells_at_the_bid(tmp_path, no_fee_gate):
    kw = {**HIGH_PROB, "hp_post_fill": "tp_and_stop"}
    engine, s = _run(tmp_path, [(88, 90), (88, 90), (78, 81), (96, 97)], "high_prob", **kw)
    entry, stop = _fills(s)
    assert (stop["phase"], stop["fill_price"], stop["contracts"]) == ("stop_loss", 78, 10)
    assert s["total_pnl_cents"] == 10 * (78 - 90) - fee(90, 10) - fee(78, 10)
    # The stop cancelled the resting take-profit, so the bounce to 96 sells nothing.
    assert s["open_positions"] == [] and engine._resting == {}


def test_stop_does_not_sell_into_an_empty_bid(tmp_path):
    engine, s = _run(tmp_path, [(23, 25), (None, 3)], "green_up", **GREEN_UP)
    assert [f["phase"] for f in _fills(s)] == ["entry"]
    [left] = s["open_positions"]
    assert left["mark_price"] == 0


def test_sell_no_closes_at_the_no_bid(tmp_path):
    """A NO position is priced in NO cents: bought at 30, sold at 40 is a gain."""
    engine = replay.ReplayEngine("unused", 0, "mean_reversion", {})
    engine._book_buy(TICKER, "no", 30, 5)
    engine._apply_message(json.dumps(_legacy(58, 60)))
    assert engine._touch(TICKER, "no", "sell") == 40
    assert engine._book_sell(TICKER, "no", 40, 5) == 5 * (40 - 30) - fee(30, 5) - fee(40, 5)


# ── 3. Take-profits ───────────────────────────────────────────────────────────

def test_high_prob_take_profit_rests_then_books(tmp_path, no_fee_gate):
    kw = {**HIGH_PROB, "hp_post_fill": "resting_take_profit"}
    books = [(88, 90), (88, 90), (93, 96), (95, 97)]
    engine, s = _run(tmp_path, books, "high_prob", **kw)
    entry, tp = _fills(s)
    n = tp["contracts"]  # set by the strategy; can be below the 10 held
    assert (tp["phase"], tp["fill_price"]) == ("exit", 95) and 0 < n <= 10
    assert tp["filled_at"] > tp["ts_readable"]
    # The target rested, so its exit pays the maker rate.
    assert s["total_pnl_cents"] == (
        n * 95 - fee(95, n, is_taker=False) - (900 + fee(90, 10)) * n // 10
    )
    assert engine._strategy.get_position(TICKER).cycles_completed == 1
    assert sum(p["contracts"] for p in s["open_positions"]) == 10 - n


def test_high_prob_take_profit_does_not_fill_below_its_limit(tmp_path, no_fee_gate):
    kw = {**HIGH_PROB, "hp_post_fill": "resting_take_profit"}
    engine, s = _run(tmp_path, [(88, 90), (88, 90), (94, 96)], "high_prob", **kw)
    assert [f["phase"] for f in _fills(s)] == ["entry"]
    assert s["total_pnl_cents"] == 0
    assert len(engine._resting) == 1


def test_ioc_sell_above_the_bid_never_rests():
    engine = replay.ReplayEngine("unused", 0, "high_prob", {})
    engine._book_buy(TICKER, "yes", 90, 10)
    engine._apply_message(json.dumps(_legacy(88, 90)))
    sig = Signal(
        ticker=TICKER, side=Side.YES, size_cents=950, limit_price=95,
        edge=0, edge_to_vig=0, confidence=0, strategy="t",
        meta={"action": "sell", "phase": "exit", "time_in_force": "ioc"},
    )
    assert engine._submit(sig, 0)["filled"] is False
    assert engine._resting == {}
    assert engine._positions[TICKER].contracts == 10


# ── Fill simulation and bookkeeping ───────────────────────────────────────────

def test_passive_entry_fills_only_when_the_ask_reaches_it(tmp_path):
    kw = {**GREEN_UP, "gu_entry_mode": "passive"}
    _, s = _run(tmp_path, [(23, 25), (22, 24)], "green_up", **kw)
    assert _fills(s) == []
    _, s = _run(tmp_path, [(23, 25), (21, 23)], "green_up", **kw)
    assert [f["fill_price"] for f in _fills(s)] == [23]


def test_reads_the_current_kalshi_book_format(tmp_path):
    books = [
        {"type": "orderbook_snapshot", "msg": {
            "market_ticker": TICKER,
            "yes_dollars_fp": [["0.2300", "500.00"]],
            "no_dollars_fp": [["0.7500", "500.00"]],
        }},
        {"type": "orderbook_delta", "msg": {
            "market_ticker": TICKER, "side": "yes",
            "price_dollars": "0.2300", "delta_fp": "-500.00",
        }},
        {"type": "orderbook_delta", "msg": {
            "market_ticker": TICKER, "side": "yes",
            "price_dollars": "0.1400", "delta_fp": "500.00",
        }},
    ]
    _, s = _run(tmp_path, books, "green_up", **GREEN_UP)
    assert [(f["phase"], f["fill_price"]) for f in _fills(s)] == [("entry", 25), ("stop_loss", 14)]


def test_closed_positions_free_their_circuit_breaker_slot(tmp_path, monkeypatch):
    monkeypatch.setattr(replay.config, "MAX_OPEN_POSITIONS", 2)
    books = []
    for i in range(4):
        t = f"KXTEST-{i}"
        books += [_legacy(23, 25, t), _legacy(14, 17, t)]
    _, s = _run(tmp_path, books, "green_up", **GREEN_UP)
    assert s["signals_blocked"] == 0
    assert len(_fills(s)) == 8


def test_partial_closes_conserve_cost_and_fees():
    engine = replay.ReplayEngine("unused", 0, "green_up", {})
    engine._book_buy(TICKER, "yes", 25, 2)
    engine._book_buy(TICKER, "yes", 26, 1)
    total = sum(engine._book_sell(TICKER, "yes", 40, 1) for _ in range(3))
    assert total == 3 * 40 - (2 * 25 + 26) - fee(25, 2) - fee(26, 1) - 3 * fee(40, 1)
    assert TICKER not in engine._positions


def test_sell_is_capped_at_the_contracts_held():
    engine = replay.ReplayEngine("unused", 0, "high_prob", {})
    engine._book_buy(TICKER, "yes", 90, 10)
    sig = Signal(
        ticker=TICKER, side=Side.YES, size_cents=900, limit_price=45,
        edge=0, edge_to_vig=0, confidence=0, strategy="t", meta={"action": "sell"},
    )
    assert engine._order_contracts(sig) == 10  # 900 // 45 would be 20
