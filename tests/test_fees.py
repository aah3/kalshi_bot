"""Fee formula and how the blotter books it."""

import pytest

from metrics.blotter import Blotter
from metrics.fees import trading_fee_cents


# Rows from the General Trading Fees Table in Kalshi's fee schedule PDF.
@pytest.mark.parametrize("price, one, hundred", [
    (1, 1, 7),
    (10, 1, 63),
    (30, 2, 147),
    (50, 2, 175),
    (70, 2, 147),
    (85, 1, 90),
    (90, 1, 63),
    (95, 1, 34),
    (99, 1, 7),
])
def test_taker_fee_matches_published_table(price, one, hundred):
    assert trading_fee_cents(price, 1) == one
    assert trading_fee_cents(price, 100) == hundred


def test_maker_fee_is_a_quarter_of_taker_before_rounding():
    assert trading_fee_cents(50, 100, is_taker=False) == 44   # 43.75
    assert trading_fee_cents(90, 100, is_taker=False) == 16   # 15.75


def test_fee_is_symmetric_and_zero_when_nothing_trades():
    assert trading_fee_cents(20, 37) == trading_fee_cents(80, 37)
    assert trading_fee_cents(0, 5) == 0
    assert trading_fee_cents(100, 5) == 0
    assert trading_fee_cents(50, 0) == 0


@pytest.fixture
def blotter(tmp_path):
    return Blotter(db_path=str(tmp_path / "fees.db"))


def _open(blotter, **kwargs):
    tid = blotter.open_trade(ticker="KXNFLGAME-T", strategy="high_prob")
    leg = blotter.record_fill(
        parent_trade_id=tid, order_id="e", side="yes",
        trade_type="entry", contracts=100, entry_price=90, **kwargs,
    )
    return tid, leg


def test_early_exit_books_entry_and_exit_fees(blotter):
    tid, leg_id = _open(blotter)
    assert blotter.get_leg(leg_id).fees_cents == 63
    pnl = blotter.close_leg(leg_id, exit_price=95, close_type="exit")
    blotter.close_trade(tid)

    assert pnl == 500 - 63 - 34
    leg = blotter.get_leg(leg_id)
    assert leg.fees_cents == 97
    assert leg.net_pnl == pnl          # fees are deducted once, not twice
    parent = blotter.get_trade(tid)
    assert parent.total_fees_cents == 97
    assert parent.net_pnl_cents == pnl


def test_settlement_books_no_exit_fee(blotter):
    tid, leg_id = _open(blotter)
    pnl = blotter.close_leg(
        leg_id, exit_price=100, close_type="settlement", resolution="yes",
    )
    assert pnl == 1000 - 63
    assert blotter.get_trade(tid).total_fees_cents == 63


def test_maker_fills_book_the_maker_fee(blotter):
    _, leg_id = _open(blotter, is_taker=False)
    blotter.close_leg(leg_id, exit_price=95, is_taker=False)
    assert blotter.get_leg(leg_id).fees_cents == 16 + 9


def test_session_report_reconciles_booked_fees(blotter):
    from metrics.performance import PerformanceAnalytics
    from tools.session_report import build_report

    tid, leg_id = _open(blotter)
    blotter.close_leg(leg_id, exit_price=95, close_type="exit")
    blotter.close_trade(tid)

    fees = build_report(blotter, PerformanceAnalytics(blotter), days=1, date=None)["fees"]
    assert fees["recorded_fees_usd"] == fees["expected_fees_usd"] == 0.97
    assert fees["discrepancy_cents"] == 0
