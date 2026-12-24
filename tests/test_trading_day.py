"""Daily loss limits reset at 6 AM US Eastern, not midnight UTC."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

import risk.circuit_breaker as circuit_breaker
from orchestration.portfolio_gate import booked_session_pnl_cents
from risk.trading_day import trading_day_start

ET = ZoneInfo("America/New_York")


def _et(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=ET)


def _utc(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc)


@pytest.mark.parametrize(
    ("now", "start"),
    [
        # Winter (UTC-5): 7 PM Eastern is midnight UTC and must not reset.
        ("2026-12-20T18:59:59", "2026-12-20T11:00:00"),
        ("2026-12-20T19:00:00", "2026-12-20T11:00:00"),
        ("2026-12-21T01:30:00", "2026-12-20T11:00:00"),
        ("2026-12-21T05:59:59", "2026-12-20T11:00:00"),
        ("2026-12-21T06:00:00", "2026-12-21T11:00:00"),
        # Summer (UTC-4): 8 PM Eastern is midnight UTC.
        ("2026-07-10T20:00:00", "2026-07-10T10:00:00"),
        ("2026-07-11T05:59:59", "2026-07-10T10:00:00"),
        ("2026-07-11T06:00:00", "2026-07-11T10:00:00"),
        # New Year's Eve.
        ("2027-01-01T00:30:00", "2026-12-31T11:00:00"),
    ],
)
def test_trading_day_start(now, start):
    assert trading_day_start(_et(now)) == _utc(start)


@pytest.mark.parametrize(
    ("before", "hours"),
    [
        ("2026-03-07T12:00:00", 23),  # clocks go forward on March 8
        ("2026-10-31T12:00:00", 25),  # clocks go back on November 1
    ],
)
def test_daylight_saving_keeps_the_6am_reset(before, hours):
    start = trading_day_start(_et(before))
    end = start + timedelta(hours=hours)
    assert trading_day_start(end - timedelta(seconds=1)) == start
    assert trading_day_start(end) == end
    assert end.astimezone(ET).hour == 6


def test_naive_time_is_rejected():
    with pytest.raises(ValueError):
        trading_day_start(datetime(2026, 12, 20, 19, 0))


@pytest.fixture
def worker_dbs(tmp_path):
    """Two blotters: -300 at 2 PM ET, -250 at 9 PM ET, -40 just before 6 AM."""
    dbs = {}
    for name, rows in {
        "gu": [("2026-12-20T14:00:00", -300)],
        "hp": [("2026-12-20T21:00:00", -250), ("2026-12-20T05:59:59", -40)],
    }.items():
        path = tmp_path / f"{name}.db"
        conn = sqlite3.connect(path)
        conn.execute(
            "CREATE TABLE trades (status TEXT, realised_pnl_cents INTEGER,"
            " settlement_pnl_cents INTEGER, exit_time TEXT)"
        )
        for closed, pnl in rows:
            stamp = _et(closed).astimezone(timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%S.%f+00:00"
            )
            conn.execute("INSERT INTO trades VALUES ('stopped', ?, NULL, ?)", (pnl, stamp))
        conn.commit()
        conn.close()
        dbs[name] = str(path)
    return dbs


@pytest.mark.parametrize(
    ("now", "pnl"),
    [
        ("2026-12-20T22:00:00", -550),  # afternoon loss still counts at night
        ("2026-12-21T05:59:59", -550),
        ("2026-12-21T06:00:00", 0),
    ],
)
def test_gate_counts_the_whole_trading_day(worker_dbs, now, pnl):
    assert booked_session_pnl_cents(worker_dbs, now=_et(now)) == pnl


def test_gate_includes_a_close_exactly_at_the_reset(tmp_path):
    path = tmp_path / "a.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE trades (status TEXT, realised_pnl_cents INTEGER,"
            " settlement_pnl_cents INTEGER, exit_time TEXT)"
    )
    conn.execute(
        "INSERT INTO trades VALUES ('settled', NULL, -10, '2026-12-20T11:00:00.000000+00:00')"
    )
    conn.commit()
    conn.close()
    assert booked_session_pnl_cents({"a": str(path)}, now=_et("2026-12-20T12:00:00")) == -10


@pytest.fixture
def breaker(monkeypatch):
    """A circuit breaker on a movable clock, with a 500 cent sleeve limit."""
    clock = SimpleNamespace(now=_et("2026-12-20T14:00:00"))
    monkeypatch.setattr(
        circuit_breaker, "trading_day_start", lambda: trading_day_start(clock.now)
    )
    monkeypatch.setattr(circuit_breaker.config, "DAILY_LOSS_LIMIT_CENTS", 500)
    monkeypatch.setattr(circuit_breaker.config, "RISK_SCOPE", "sleeve", raising=False)
    # Isolate the daily limit from the drawdown check.
    monkeypatch.setattr(circuit_breaker.config, "MAX_DRAWDOWN_PCT", 100.0)

    async def _kill_switch() -> None:
        return None

    return circuit_breaker.CircuitBreaker(_kill_switch), clock


def _lose(cb, cents: int) -> None:
    cb._positions["T"] = circuit_breaker.Position(
        ticker="T", sector="Sports", size_cents=cents * 50,
        entry_price=50, current_price=50, side="yes",
    )
    cb.record_close("T", exit_price=49)


def test_breaker_keeps_afternoon_losses_past_midnight_utc(breaker):
    cb, clock = breaker

    async def _run():
        _lose(cb, 300)
        clock.now = _et("2026-12-20T19:30:00")
        _lose(cb, 250)
        assert cb._daily_pnl == -550
        assert cb.is_tripped

    asyncio.run(_run())


def test_breaker_resets_at_6am_and_keeps_the_first_close(breaker):
    cb, clock = breaker

    async def _run():
        _lose(cb, 300)
        clock.now = _et("2026-12-21T06:00:00")
        _lose(cb, 250)
        assert cb._daily_pnl == -250
        assert not cb.is_tripped

    asyncio.run(_run())


def test_breaker_rolls_the_day_before_checking_sleeve_loss(breaker):
    cb, clock = breaker

    async def _run():
        cb._sleeve_start_unrl = 0
        _lose(cb, 400)
        cb._positions["U"] = circuit_breaker.Position(
            ticker="U", sector="Sports", size_cents=7_500,
            entry_price=50, current_price=50, side="yes",
        )
        clock.now = _et("2026-12-21T06:00:00")
        cb.mark_to_market("U", 49)  # -150 today, -550 with yesterday's close
        assert not cb.is_tripped

    asyncio.run(_run())


@pytest.fixture
def blotter(tmp_path):
    from metrics.blotter import Blotter

    return Blotter(db_path=str(tmp_path / "b.db"))


def _lose_in_blotter(blotter, cents: int) -> str:
    trade = blotter.open_trade(ticker="T")
    leg = blotter.record_fill(trade, "o", "yes", "entry", contracts=1, entry_price=50)
    blotter.close_leg(leg, exit_price=50 - cents, close_type="stop_loss")
    blotter.close_trade(trade)
    return trade


def _shift_entry_back_two_days(blotter) -> None:
    with blotter._conn() as conn:
        for table in ("trades", "parent_trades"):
            conn.execute(f"UPDATE {table} SET entry_time = '2020-01-01T00:00:00.000000+00:00'")


def test_a_loss_counts_on_the_day_it_closes_not_the_day_it_was_entered(blotter):
    _lose_in_blotter(blotter, 40)
    _shift_entry_back_two_days(blotter)
    assert booked_session_pnl_cents({"a": blotter._db_path}) < -40  # loss plus fees
    assert blotter.booked_pnl_since(trading_day_start()) < -40


def test_loss_limit_survives_a_restart(monkeypatch, blotter):
    monkeypatch.setattr(circuit_breaker.config, "DAILY_LOSS_LIMIT_CENTS", 40)
    _lose_in_blotter(blotter, 45)

    async def _kill_switch() -> None:
        return None

    async def _run():
        fresh = circuit_breaker.CircuitBreaker(_kill_switch, blotter.booked_pnl_since)
        fresh._check_drawdown()
        assert fresh.is_tripped

    asyncio.run(_run())


def test_a_sold_position_is_not_counted_twice(breaker):
    """Booked at once, but still marked until the next portfolio sync."""
    cb, _ = breaker
    booked = {"pnl": 0}
    cb._booked_pnl = lambda _since: booked["pnl"]

    async def _run():
        cb._sleeve_start_unrl = 0
        cb._positions["T"] = circuit_breaker.Position(
            ticker="T", sector="Sports", size_cents=15_000,
            entry_price=50, current_price=49, side="yes", unrealised_pnl=-300,
        )
        booked["pnl"] = -310          # the stop filled
        cb._check_drawdown()
        assert not cb.is_tripped      # -310, not -610
        cb.record_close("T", exit_price=49)
        cb._check_drawdown()
        assert not cb.is_tripped

    asyncio.run(_run())


def test_unreadable_blotter_blocks_entries(tmp_path, monkeypatch):
    from orchestration.portfolio_gate import GATE_ENV, check_portfolio_entry, init_gate

    bad = tmp_path / "bad.db"
    bad.write_bytes(b"not a database, and long enough to be read as one" * 40)
    gate = init_gate(
        tmp_path / "gate.db", portfolio_id="p", worker_dbs={"a": str(bad)},
        max_concurrent_positions=2, daily_loss_limit_cents=500,
    )
    monkeypatch.setenv(GATE_ENV, str(gate))
    ok, reason = check_portfolio_entry("T")
    assert not ok and "unreadable" in reason

    monkeypatch.setenv(GATE_ENV, str(tmp_path / "gone.db"))
    assert not check_portfolio_entry("T")[0]
