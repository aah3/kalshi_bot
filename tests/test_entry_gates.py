"""Pre-trade entry gate tests."""

import types
from datetime import datetime, timedelta, timezone

import pytest

from discovery.market_client import MarketSummary
import risk.entry_gates as entry_gates


def _gate_config(**overrides):
    base = types.SimpleNamespace(
        MIN_ACCOUNT_BALANCE_CENTS=5_000,
        MIN_MINUTES_TO_EXPIRY=10.0,
        BLOCK_ENTRIES_ON_LOW_BALANCE=True,
    )
    for k, v in overrides.items():
        setattr(base, k, v)
    return base


def _market(
    mins_to_close: float,
    *,
    ticker: str = "TEST-TICKER",
    series_ticker: str = "SER",
    minutes_since_update: float = 1.0,
    occurrence_datetime=None,
) -> MarketSummary:
    now = datetime.now(timezone.utc)
    close = now + timedelta(minutes=mins_to_close)
    return MarketSummary(
        ticker=ticker,
        event_ticker="EVT",
        title="Test",
        category="Sports",
        series_ticker=series_ticker,
        yes_bid=40,
        yes_ask=42,
        no_bid=58,
        no_ask=60,
        last_price=41,
        volume=1000,
        volume_24h=1000,
        open_interest=500,
        liquidity=10_000,
        status="open",
        close_time=close,
        updated_at=now - timedelta(minutes=minutes_since_update),
        result=None,
        occurrence_datetime=occurrence_datetime,
    )


@pytest.fixture
def gates(monkeypatch):
    cfg = _gate_config()
    monkeypatch.setattr(entry_gates, "config", cfg)
    return cfg


def test_allows_hedge_phase_with_low_balance(gates):
    ok, _ = entry_gates.check_entry_allowed(
        phase="hedge",
        ticker="T",
        cash_balance_cents=100,
    )
    assert ok


def test_blocks_entry_low_balance(gates):
    ok, reason = entry_gates.check_entry_allowed(
        phase="entry",
        ticker="T",
        cash_balance_cents=4_999,
    )
    assert not ok
    assert "balance" in reason.lower()


def test_blocks_entry_near_expiry(gates):
    ok, reason = entry_gates.check_entry_allowed(
        phase="entry",
        ticker="T",
        cash_balance_cents=10_000,
        market=_market(5.0),
    )
    assert not ok
    assert "closes" in reason.lower()


def test_allows_entry_with_room_to_close(gates):
    ok, _ = entry_gates.check_entry_allowed(
        phase="entry",
        ticker="T",
        cash_balance_cents=10_000,
        market=_market(60.0),
    )
    assert ok


def test_minutes_to_close_from_market(gates):
    m = _market(30.0)
    assert m.minutes_to_close is not None
    assert entry_gates.minutes_to_close("T", m) == m.minutes_to_close


# T-0014: GAME moneyline ~10h from Kalshi settlement, stale API updated_time,
# live book already in the stop zone. Settlement close_time must not suppress.
_T0014_GAME = "KXNFLGAME-26DEC06LACTB-LAC"
_SETTLEMENT_CLOSE_MINUTES = 604.1


def test_stop_loss_allowed_for_game_ticker_far_from_settlement():
    m = _market(
        _SETTLEMENT_CLOSE_MINUTES,
        ticker=_T0014_GAME,
        series_ticker="KXNFLGAME",
        minutes_since_update=5000.0,
    )
    ok, reason = entry_gates.check_stop_loss_allowed(m, 5.0)
    assert ok
    assert reason == ""


def test_stop_loss_suppressed_for_non_game_far_from_close():
    m = _market(
        _SETTLEMENT_CLOSE_MINUTES,
        ticker="KXGOVCA-26-SHIL",
        series_ticker="KXGOVCA",
        minutes_since_update=5000.0,
    )
    ok, reason = entry_gates.check_stop_loss_allowed(m, 5.0)
    assert not ok
    assert "time remaining" in reason
    assert "threshold 5m" in reason


def test_stop_loss_allowed_for_non_game_inside_close_window():
    m = _market(4.0, ticker="KXGOVCA-26-SHIL", series_ticker="KXGOVCA")
    ok, reason = entry_gates.check_stop_loss_allowed(m, 5.0)
    assert ok
    assert reason == ""


def test_stop_loss_fail_open_when_market_missing():
    ok, reason = entry_gates.check_stop_loss_allowed(None, 5.0)
    assert ok
    assert reason == ""


# Option B: GAME remaining from occurrence_datetime + league duration, not
# Kalshi settlement close_time. Skip entry/leg_1 when remaining < 30m.
_T0015_GAME = "KXNBAGAME-26DEC06MILUTA-MIL"


def test_blocks_game_entry_when_scheduled_remaining_under_30(gates):
    now = datetime.now(timezone.utc)
    # NBA duration 150m; occurrence 130m ago → ~20m remaining.
    m = _market(
        _SETTLEMENT_CLOSE_MINUTES,
        ticker=_T0015_GAME,
        series_ticker="KXNBAGAME",
        occurrence_datetime=now - timedelta(minutes=130),
    )
    ok, reason = entry_gates.check_entry_allowed(
        phase="entry",
        ticker=_T0015_GAME,
        cash_balance_cents=10_000,
        market=m,
    )
    assert not ok
    assert "remaining" in reason.lower()
    assert "30" in reason


def test_blocks_game_leg_1_when_scheduled_remaining_under_30(gates):
    now = datetime.now(timezone.utc)
    m = _market(
        _SETTLEMENT_CLOSE_MINUTES,
        ticker=_T0015_GAME,
        series_ticker="KXNBAGAME",
        occurrence_datetime=now - timedelta(minutes=130),
    )
    ok, reason = entry_gates.check_entry_allowed(
        phase="leg_1",
        ticker=_T0015_GAME,
        cash_balance_cents=10_000,
        market=m,
    )
    assert not ok
    assert "remaining" in reason.lower()


def test_allows_game_entry_when_scheduled_remaining_over_30(gates):
    now = datetime.now(timezone.utc)
    # NBA duration 150m; occurrence 90m ago → ~60m remaining.
    m = _market(
        _SETTLEMENT_CLOSE_MINUTES,
        ticker=_T0015_GAME,
        series_ticker="KXNBAGAME",
        occurrence_datetime=now - timedelta(minutes=90),
    )
    ok, reason = entry_gates.check_entry_allowed(
        phase="entry",
        ticker=_T0015_GAME,
        cash_balance_cents=10_000,
        market=m,
    )
    assert ok
    assert reason == ""


def test_game_remaining_gate_fail_open_when_occurrence_missing(gates):
    m = _market(
        _SETTLEMENT_CLOSE_MINUTES,
        ticker=_T0015_GAME,
        series_ticker="KXNBAGAME",
        occurrence_datetime=None,
    )
    ok, reason = entry_gates.check_entry_allowed(
        phase="entry",
        ticker=_T0015_GAME,
        cash_balance_cents=10_000,
        market=m,
    )
    assert ok
    assert reason == ""


def test_game_remaining_gate_does_not_block_hedge_or_stop(gates):
    now = datetime.now(timezone.utc)
    m = _market(
        _SETTLEMENT_CLOSE_MINUTES,
        ticker=_T0015_GAME,
        series_ticker="KXNBAGAME",
        occurrence_datetime=now - timedelta(minutes=140),
    )
    for phase in ("hedge", "stop_loss"):
        ok, reason = entry_gates.check_entry_allowed(
            phase=phase,
            ticker=_T0015_GAME,
            cash_balance_cents=10_000,
            market=m,
        )
        assert ok
        assert reason == ""


def test_non_game_ignores_occurrence_datetime(gates):
    now = datetime.now(timezone.utc)
    m = _market(
        60.0,
        ticker="KXGOVCA-26-SHIL",
        series_ticker="KXGOVCA",
        occurrence_datetime=now - timedelta(hours=10),
    )
    ok, reason = entry_gates.check_entry_allowed(
        phase="entry",
        ticker="KXGOVCA-26-SHIL",
        cash_balance_cents=10_000,
        market=m,
    )
    assert ok
    assert reason == ""
