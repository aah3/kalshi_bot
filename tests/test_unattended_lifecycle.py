"""Stopping, restarting and reconnecting without anyone watching."""

from __future__ import annotations

import asyncio
import signal
import sqlite3
import subprocess
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest

import main
from ingestion import market_ingestor
from ingestion.market_ingestor import MarketIngestor
from orchestration.instance_lock import acquire_instance_lock

ROOT = Path(__file__).resolve().parents[1]


async def _noop(_tick):
    return None


def test_windows_ctrl_break_is_handled(monkeypatch):
    """The supervisor stops Windows workers with CTRL_BREAK (SIGBREAK)."""
    installed = {}
    monkeypatch.setattr(signal, "SIGBREAK", 21, raising=False)
    monkeypatch.setattr(signal, "signal", lambda sig, fn: installed.update({sig: fn}))
    main._install_signal_handlers()
    assert installed[21] is main._handle_signal
    assert installed[signal.SIGINT] is main._handle_signal


def test_crashed_background_task_restarts(monkeypatch):
    monkeypatch.setattr(main, "TASK_RESTART_BASE_SECONDS", 0.0)
    runs = []

    async def loop():
        runs.append(1)
        if len(runs) < 3:
            raise RuntimeError("boom")

    asyncio.run(main._keep_running("t", loop))
    assert len(runs) == 3


def test_refused_websocket_handshake_reconnects(monkeypatch):
    """An HTTP 503 on connect is not an OSError and used to end the feed."""
    from websockets.exceptions import InvalidStatus

    attempts = []
    ing = MarketIngestor(tickers=["A"], on_tick=_noop)
    ing._reconnect_delay = 0.0

    def connect(*_a, **_k):
        attempts.append(1)
        if len(attempts) == 3:
            ing._running = False
        raise InvalidStatus(SimpleNamespace(status_code=503))

    monkeypatch.setattr(market_ingestor.websockets, "connect", connect)
    asyncio.run(asyncio.wait_for(ing.run(), 5))
    assert len(attempts) == 3


def test_bad_message_does_not_end_the_stream():
    ing = MarketIngestor(tickers=["A"], on_tick=_noop)
    ing._running = True
    ing._reconnect_delay = 60.0
    seen = []

    class WS:
        async def recv(self):
            seen.append(1)
            if len(seen) == 3:
                ing._running = False
            # A delta whose fields cannot be parsed.
            return ('{"type":"orderbook_delta","msg":{"market_ticker":"A",'
                    '"price_dollars":"x","delta_fp":"1","side":"yes"}}')

    asyncio.run(ing._stream_until_silent(WS()))
    assert len(seen) == 3
    assert ing._reconnect_delay == ing._RECONNECT_BASE_DELAY


def test_empty_watchlist_waits_for_discovery(monkeypatch):
    connected = []
    ing = MarketIngestor(tickers=[], on_tick=_noop)

    async def stream():
        connected.append(ing.tickers)
        ing._running = False

    async def tick(_s):
        ing.add_tickers(["B"])

    monkeypatch.setattr(ing, "_connect_and_stream", stream)
    monkeypatch.setattr(market_ingestor.asyncio, "sleep", tick)
    asyncio.run(ing.run())
    assert connected == [["B"]]


@pytest.mark.parametrize("scan", ["empty", "error"])
def test_startup_survives_a_scan_without_markets(monkeypatch, scan):
    """Exiting here abandoned leftover positions whenever no game matched."""
    async def discover(*_a):
        if scan == "error":
            raise RuntimeError("503")
        return [], []

    import orchestration.instance_adapter as adapter

    monkeypatch.setattr(main, "discover_with_details", discover)
    monkeypatch.setattr(main, "CredentialManager", lambda: None)
    monkeypatch.setattr(main, "_log_discovery_empty", lambda *a, **k: None)
    monkeypatch.setattr(adapter, "criteria_from_instance", lambda _i: object())
    args = SimpleNamespace(tickers=None, discover=True, discover_only=False)

    def instance(refresh):
        return SimpleNamespace(
            universe=SimpleNamespace(mode="discover", refresh_seconds=refresh)
        )

    assert asyncio.run(main._resolve_tickers(args, instance(900))) == []
    with pytest.raises((SystemExit, RuntimeError)):
        asyncio.run(main._resolve_tickers(args, instance(None)))


def test_second_worker_on_the_same_database_is_refused(tmp_path):
    db = tmp_path / "gu.db"
    held = acquire_instance_lock(db)
    assert held is not None
    code = textwrap.dedent(f"""
        import sys
        from orchestration.instance_lock import acquire_instance_lock
        sys.exit(0 if acquire_instance_lock({str(db)!r}) else 7)
    """)
    run = lambda: subprocess.run([sys.executable, "-c", code], cwd=ROOT).returncode  # noqa: E731
    assert run() == 7
    held.close()
    assert run() == 0


# ── Supervisor ───────────────────────────────────────────────────────────────

class _Proc:
    def __init__(self, code=None, obey=True):
        self.code, self.obey, self.signals = code, obey, 0

    def poll(self):
        return self.code

    def send_signal(self, _sig):
        self.signals += 1
        if self.obey:
            self.code = 0


@pytest.fixture
def supervise(tmp_path, monkeypatch):
    from orchestration import supervisor
    from tests.test_portfolio_supervisor import _minimal_instance
    from orchestration.portfolio import parse_portfolio

    portfolio = parse_portfolio({
        "id": "p", "env": "demo",
        "workers": [
            {"instance": str(_minimal_instance(tmp_path, "a", "a.db"))},
            {"instance": str(_minimal_instance(tmp_path, "b", "b.db"))},
        ],
        "risk": {"max_concurrent_positions": 2, "daily_loss_limit_cents": 500},
        "persistence": {"gate_path": str(tmp_path / "gate.db")},
    })
    procs = [_Proc(), _Proc()]
    monkeypatch.setattr(supervisor, "REPO_ROOT", tmp_path)

    def run(**kw):
        it = iter(procs)
        return supervisor.run_supervisor(
            portfolio,
            spawn=lambda planned, *_: supervisor.WorkerProc(planned, next(it)),
            sleep_fn=lambda _s: None,
            **kw,
        )

    return supervisor, procs, run


def test_risk_check_errors_retry_then_stop_buying(supervise, monkeypatch, capsys):
    supervisor, procs, run = supervise
    calls = []

    def locked(**_):
        calls.append(1)
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(supervisor, "evaluate_limits", locked)
    polls = []
    result = run(should_stop=lambda: polls.append(1) or len(polls) > 8)
    assert len(calls) == supervisor.MAX_CHECK_FAILURES
    assert "risk checks keep failing" in result.reason
    assert "supervisor stop" in result.reason


def test_supervisor_crash_stops_workers(supervise, monkeypatch):
    supervisor, procs, run = supervise
    monkeypatch.setattr(supervisor, "evaluate_limits", lambda **_: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        run()
    assert [p.signals for p in procs] == [1, 1]


def test_dead_worker_is_reported_once(supervise, capsys):
    _, procs, run = supervise
    procs[0].code = 1
    polls = []
    run(should_stop=lambda: polls.append(1) or len(polls) > 3)
    assert capsys.readouterr().err.count("worker a exited with code 1") == 1


def test_worker_that_ignores_the_stop_is_reported(supervise, monkeypatch):
    supervisor, procs, run = supervise
    procs[1].obey = False
    ticks = iter(range(0, 10_000, 30))
    monkeypatch.setattr(supervisor.time, "monotonic", lambda: next(ticks))
    result = run(should_stop=lambda: True)
    assert result.exit_code == 1
    assert "still running after the stop signal: b" in result.reason
