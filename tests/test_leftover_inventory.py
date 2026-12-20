"""Stopped parents with leftover open legs still occupy the working slot."""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import main
from strategy.green_up_strategy import GreenUpStrategy, PositionState


def _save():
    return (
        main._strategy,
        main._blotter,
        dict(main._active_trades),
        dict(main._pending_orders),
        dict(main._inflight_submits),
    )


def _restore(saved):
    (
        main._strategy,
        main._blotter,
        active,
        pending,
        inflight,
    ) = saved
    main._active_trades.clear()
    main._active_trades.update(active)
    main._pending_orders.clear()
    main._pending_orders.update(pending)
    main._inflight_submits.clear()
    main._inflight_submits.update(inflight)


def _stopped_leftover(blotter, ticker="KXNCAAFGAME-26DEC19BSUTEX-BSU"):
    tid = blotter.open_trade(ticker=ticker, strategy="green_up_full_green_market")
    blotter.record_fill(
        parent_trade_id=tid,
        order_id="leftover",
        side="yes",
        entry_price=12,
        contracts=1,
        trade_type="entry",
    )
    with blotter._conn() as conn:
        conn.execute(
            "UPDATE parent_trades SET status = ? WHERE trade_id = ?",
            ("stopped", tid),
        )
    return tid, ticker


def test_reservation_counts_stopped_parent_leftover(tmp_path):
    from metrics.blotter import Blotter

    saved = _save()
    try:
        blotter = Blotter(db_path=str(tmp_path / "left.db"))
        tid, ticker = _stopped_leftover(blotter)
        main._blotter = blotter
        main._strategy = GreenUpStrategy(entry_max_price=25, hedge_trigger_price=68)
        main._pending_orders.clear()
        main._inflight_submits.clear()

        assert blotter.open_positions_summary() == []
        assert ticker in main._reservation_tickers()
        main._restore_active_trades_from_blotter()
        assert main._active_trades[ticker] == tid
    finally:
        _restore(saved)


def test_restore_stopped_leftover_occupies_concurrent(tmp_path):
    from metrics.blotter import Blotter
    from strategy.position_limits import count_open_positions

    saved = _save()
    try:
        blotter = Blotter(db_path=str(tmp_path / "left.db"))
        _stopped_leftover(blotter)
        ticker = "KXNCAAFGAME-26DEC19BSUTEX-BSU"
        main._blotter = blotter
        main._strategy = GreenUpStrategy(
            entry_max_price=30, hedge_trigger_price=35, stop_loss_cents=10
        )
        seeded = main._restore_strategy_positions_from_blotter()
        assert ticker in seeded
        pos = main._strategy.get_position(ticker)
        assert pos is not None
        assert pos.state == PositionState.ENTERED
        assert pos.entry_price_cents == 12
        assert count_open_positions(main._strategy) == 1
        assert count_open_positions(
            main._strategy, exclude_ticker="HOF", extra_tickers=main._reservation_tickers()
        ) == 1
    finally:
        _restore(saved)
