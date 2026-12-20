"""IOC 0-fill must release the concurrent slot; skip logs must throttle."""

from __future__ import annotations

import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import main
from strategy.base_strategy import Side, Signal
from strategy.green_up_strategy import GreenUpStrategy, PositionState


def _signal(ticker: str) -> Signal:
    return Signal(
        ticker=ticker,
        side=Side.YES,
        size_cents=12,
        limit_price=12,
        edge=0.0,
        edge_to_vig=0.0,
        confidence=1.0,
        strategy="green_up",
        meta={"phase": "entry", "order_type": "market", "time_in_force": "ioc"},
    )


def _save_main():
    return (
        main._strategy,
        main._execution,
        main._alert_manager,
        dict(main._pending_orders),
        dict(main._inflight_submits),
        dict(main._concurrent_skip_log_at),
        main._max_concurrent_positions,
        main._CONCURRENT_SKIP_LOG_INTERVAL_S,
    )


def _restore_main(saved):
    (
        main._strategy,
        main._execution,
        main._alert_manager,
        pending,
        inflight,
        skip_at,
        main._max_concurrent_positions,
        main._CONCURRENT_SKIP_LOG_INTERVAL_S,
    ) = saved
    main._pending_orders.clear()
    main._pending_orders.update(pending)
    main._inflight_submits.clear()
    main._inflight_submits.update(inflight)
    main._concurrent_skip_log_at.clear()
    main._concurrent_skip_log_at.update(skip_at)


def test_is_unfilled_ioc_entry_canceled_zero_fill():
    order = {
        "order_id": "o1",
        "fill_count": 0,
        "remaining_count": 0,
        "status": "canceled",
    }
    meta = {"order_type": "market", "time_in_force": "ioc"}
    assert main._is_unfilled_ioc_entry(order, "entry", meta) is True
    assert main._is_unfilled_ioc_entry(order, "hedge", meta) is False
    gtc = {"order_type": "limit", "time_in_force": "gtc"}
    assert main._is_unfilled_ioc_entry(order, "entry", gtc) is False


def test_is_unfilled_ioc_entry_false_when_filled():
    order = {
        "order_id": "o2",
        "fill_count": "1.00",
        "remaining_count": "0.00",
        "status": "executed",
    }
    meta = {"order_type": "market", "time_in_force": "immediate_or_cancel"}
    assert main._is_unfilled_ioc_entry(order, "entry", meta) is False


def test_is_unfilled_ioc_entry_false_when_resting():
    order = {
        "order_id": "o3",
        "fill_count": 0,
        "remaining_count": 1,
        "status": "resting",
    }
    meta = {"order_type": "limit", "time_in_force": "gtc"}
    assert main._is_unfilled_ioc_entry(order, "entry", meta) is False


def test_track_unfilled_ioc_rolls_back_watching_and_pending():
    saved = _save_main()
    ticker = "KXTEST-IOC-MISS"
    try:
        strat = GreenUpStrategy(entry_max_price=25, hedge_trigger_price=68)
        strat.add_watch_ticker(ticker)
        strat.get_position(ticker).state = PositionState.WATCHING

        class _Exec:
            _open_orders = {"ioc-miss-1": {"order_id": "ioc-miss-1"}}

        main._strategy = strat
        main._execution = _Exec()
        main._alert_manager = None
        main._pending_orders.clear()
        main._inflight_submits.clear()
        main._inflight_submits[ticker] = {"ticker": ticker, "trade_type": "entry"}

        order = {
            "order_id": "ioc-miss-1",
            "fill_count": 0,
            "remaining_count": 0,
            "status": "canceled",
            "ticker": ticker,
        }
        main._track_submitted_order(
            order,
            ticker=ticker,
            phase="entry",
            meta={"order_type": "market", "time_in_force": "ioc"},
            signal_obj=_signal(ticker),
            submit_ctx={"ticker": ticker, "trade_type": "entry"},
        )

        assert strat.get_position(ticker).state == PositionState.SCANNING
        assert "ioc-miss-1" not in main._pending_orders
        assert ticker not in main._inflight_submits
        assert "ioc-miss-1" not in main._execution._open_orders
        assert ticker not in main._reservation_tickers()
    finally:
        _restore_main(saved)


def test_track_filled_ioc_keeps_pending_until_ws_fill():
    saved = _save_main()
    ticker = "KXTEST-IOC-FILL"
    try:
        strat = GreenUpStrategy(entry_max_price=25, hedge_trigger_price=68)
        strat.add_watch_ticker(ticker)
        strat.get_position(ticker).state = PositionState.WATCHING
        main._strategy = strat
        main._execution = SimpleNamespace(_open_orders={})
        main._alert_manager = None
        main._pending_orders.clear()
        main._inflight_submits.clear()

        order = {
            "order_id": "ioc-fill-1",
            "fill_count": 1,
            "remaining_count": 0,
            "status": "executed",
            "ticker": ticker,
        }
        main._track_submitted_order(
            order,
            ticker=ticker,
            phase="entry",
            meta={"order_type": "market", "time_in_force": "ioc"},
            signal_obj=_signal(ticker),
            submit_ctx={"ticker": ticker, "trade_type": "entry"},
        )

        assert strat.get_position(ticker).state == PositionState.WATCHING
        assert "ioc-fill-1" in main._pending_orders
        assert ticker in main._reservation_tickers()
    finally:
        _restore_main(saved)


def test_concurrent_skip_log_throttled_per_ticker(monkeypatch):
    saved = _save_main()
    logs: list[str] = []

    class _Cap:
        def info(self, msg, **fields):
            logs.append(msg)

        def __getattr__(self, _name):
            return lambda *a, **k: None

    try:
        monkeypatch.setattr(main, "logger", _Cap())
        monkeypatch.setattr(main.time, "monotonic", lambda: 5.0)
        main._concurrent_skip_log_at.clear()
        main._max_concurrent_positions = 1
        main._CONCURRENT_SKIP_LOG_INTERVAL_S = 60.0

        main._log_concurrent_skip("HOF", 1)
        main._log_concurrent_skip("HOF", 1)
        main._log_concurrent_skip("TIE", 1)
        assert logs == [
            "Skipping entry — max concurrent positions reached",
            "Skipping entry — max concurrent positions reached",
        ]

        main._concurrent_skip_log_at["HOF"] -= 61.0
        main._log_concurrent_skip("HOF", 1)
        assert len(logs) == 3
    finally:
        _restore_main(saved)
