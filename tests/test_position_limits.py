"""Max concurrent position counting."""

import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

cfg = types.ModuleType("config")
cfg.KELLY_DIVISOR = 4
cfg.MAX_POSITION_CENTS = 10_000
cfg.MIN_EDGE_TO_VIG = 0.02
cfg.FEE_TAKER_RATE = 0.0
cfg.FEE_MAKER_RATE = 0.0
sys.modules["config"] = cfg

log_mod = types.ModuleType("logging_.structured_logger")


class _StubLogger:
    def __getattr__(self, _):
        return lambda *a, **kw: None


log_mod.logger = _StubLogger()
sys.modules["logging_"] = types.ModuleType("logging_")
sys.modules["logging_.structured_logger"] = log_mod

from strategy.green_up_strategy import GreenUpStrategy, PositionState
from strategy.position_limits import count_open_positions


def test_count_green_up_open_states():
    strat = GreenUpStrategy(entry_max_price=25, hedge_trigger_price=68)
    strat.add_watch_ticker("A")
    strat.add_watch_ticker("B")
    assert count_open_positions(strat) == 0

    strat._positions["A"].state = PositionState.ENTERED
    strat._positions["B"].state = PositionState.WATCHING
    assert count_open_positions(strat) == 2

    strat._positions["A"].state = PositionState.HEDGED
    assert count_open_positions(strat) == 1


def test_count_includes_blotter_leftover_not_in_strategy():
    strat = GreenUpStrategy(entry_max_price=25, hedge_trigger_price=68)
    strat.add_watch_ticker("HOF")
    strat._positions["HOF"].state = PositionState.WATCHING
    leftover = {"KXNCAAFGAME-26DEC19BSUTEX-BSU"}
    # Candidate HOF is excluded (already WATCHING from evaluate); leftover still counts.
    assert count_open_positions(
        strat, exclude_ticker="HOF", extra_tickers=leftover
    ) == 1
    assert count_open_positions(strat, extra_tickers=leftover) == 2


def test_count_leftover_blocks_same_ticker_add():
    """A leftover BSU still occupies the slot when evaluate() excludes BSU."""
    leftover = "KXNCAAFGAME-26DEC19BSUTEX-BSU"
    strat = GreenUpStrategy(entry_max_price=25, hedge_trigger_price=68)
    strat.add_watch_ticker(leftover)
    strat._positions[leftover].state = PositionState.STOPPED
    assert count_open_positions(
        strat, exclude_ticker=leftover, extra_tickers={leftover}
    ) == 1


def test_restore_open_position_occupies_concurrent_slot():
    strat = GreenUpStrategy(entry_max_price=30, hedge_trigger_price=35, stop_loss_cents=10)
    leftover = "KXNCAAFGAME-26DEC19BSUTEX-BSU"
    pos = strat.restore_open_position(
        leftover,
        entry_price_cents=19,
        entry_stake_cents=19,
        entry_contracts=1,
    )
    assert pos.state == PositionState.ENTERED
    assert pos.hedge_trigger_price == 35
    assert pos.stop_loss_trigger_price == 9
    assert count_open_positions(strat) == 1
    assert count_open_positions(strat, exclude_ticker="HOF") == 1


def test_restore_hedged_does_not_occupy_working_slot():
    strat = GreenUpStrategy(entry_max_price=30, hedge_trigger_price=35)
    leftover = "HEDGED-1"
    pos = strat.restore_open_position(
        leftover,
        entry_price_cents=20,
        entry_stake_cents=20,
        entry_contracts=1,
        hedged=True,
        hedge_price_cents=40,
        hedge_stake_cents=13,
    )
    assert pos.state == PositionState.HEDGED
    assert count_open_positions(strat) == 0
