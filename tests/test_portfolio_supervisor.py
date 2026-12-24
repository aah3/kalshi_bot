"""Phase 2 portfolio supervisor, schedule windows, and shared risk gate."""

from __future__ import annotations

import os
import signal
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import yaml

from orchestration.portfolio import PortfolioError, load_portfolio, parse_portfolio
from orchestration.portfolio_gate import (
    GATE_ENV,
    booked_session_pnl_cents,
    check_portfolio_entry,
    evaluate_limits,
    init_gate,
    set_pause,
)
from orchestration.schedule import (
    in_window,
    parse_schedule,
    should_pause_entries,
)
from orchestration.supervisor import (
    build_plan,
    interrupt_process,
    parse_args,
    run_supervisor,
)
from orchestration.strategy_instance import parse_strategy_instance
import risk.entry_gates as entry_gates

ROOT = Path(__file__).resolve().parents[1]
ET = ZoneInfo("America/New_York")


def _dt(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=ET)


def _minimal_instance(tmp: Path, instance_id: str, db_name: str) -> Path:
    data = {
        "id": instance_id,
        "strategy": "green_up",
        "universe": {
            "mode": "discover",
            "refresh_seconds": 60,
            "max_watchlist": 3,
            "discover": {"category": "Sports", "preset": "green_up", "top_n": 3},
        },
        "strategy_params": {"entry_max": 30, "hedge_mode": "stake_back"},
        "risk": {"max_concurrent_positions": 1, "scope": "sleeve"},
        "persistence": {"db_path": str(tmp / db_name), "log_file": f"{instance_id}.jsonl"},
        "schedule": None,
    }
    path = tmp / f"{instance_id}.yaml"
    path.write_text(yaml.dump(data), encoding="utf-8")
    return path


def _blotter(path: Path, *, live=None, booked=None) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE parent_trades (
            trade_id TEXT PRIMARY KEY,
            ticker TEXT,
            status TEXT,
            net_pnl_cents INTEGER,
            entry_time TEXT
        );
        CREATE TABLE trades (
            leg_id TEXT PRIMARY KEY,
            parent_trade_id TEXT,
            status TEXT,
            contracts INTEGER,
            realised_pnl_cents INTEGER,
            settlement_pnl_cents INTEGER,
            exit_time TEXT
        );
        """
    )
    today = datetime.now(timezone.utc).date().isoformat() + "T12:00:00+00:00"
    if live:
        for i, ticker in enumerate(live, 1):
            conn.execute(
                "INSERT INTO parent_trades VALUES (?,?,?,?,?)",
                (f"T-{i}", ticker, "open", None, today),
            )
            conn.execute(
                "INSERT INTO trades VALUES (?,?,?,?,NULL,NULL,NULL)",
                (f"L-{i}", f"T-{i}", "open", 1),
            )
    if booked:
        for i, (ticker, pnl) in enumerate(booked, 1):
            conn.execute(
                "INSERT INTO parent_trades VALUES (?,?,?,?,?)",
                (f"C-{i}", ticker, "stopped", pnl, today),
            )
            conn.execute(
                "INSERT INTO trades VALUES (?,?,?,?,?,NULL,?)",
                (f"CL-{i}", f"C-{i}", "stopped", 1, pnl, today),
            )
    conn.commit()
    conn.close()


class FakeProc:
    def __init__(self):
        self.code = None
        self.signals = []

    def poll(self):
        return self.code

    def send_signal(self, sig):
        self.signals.append(sig)
        self.code = 0


def test_schedule_always_on_when_empty():
    sched = parse_schedule(None)
    assert in_window(sched, _dt("2026-12-20T03:00:00"))
    assert not should_pause_entries(sched, _dt("2026-12-20T03:00:00"))


def test_schedule_same_day_window():
    sched = parse_schedule({
        "timezone": "America/New_York",
        "windows": [{"days": ["sun"], "start": "09:00", "stop": "18:00"}],
    })
    assert in_window(sched, _dt("2026-12-20T12:00:00"))  # Sunday
    assert not in_window(sched, _dt("2026-12-20T08:59:00"))
    assert not in_window(sched, _dt("2026-12-21T12:00:00"))  # Monday


def test_schedule_wraps_midnight():
    sched = parse_schedule({
        "timezone": "America/New_York",
        "windows": [{"days": ["sun"], "start": "09:00", "stop": "02:30"}],
        "stop_new_entries_at": "01:45",
    })
    assert in_window(sched, _dt("2026-12-20T22:00:00"))
    assert in_window(sched, _dt("2026-12-21T01:00:00"))  # Monday morning wrap
    assert not in_window(sched, _dt("2026-12-21T03:00:00"))
    assert not should_pause_entries(sched, _dt("2026-12-20T22:00:00"))
    assert should_pause_entries(sched, _dt("2026-12-21T01:50:00"))


def test_instance_schedule_parses_windows():
    inst = parse_strategy_instance({
        "id": "gu_test",
        "strategy": "green_up",
        "universe": {"mode": "static", "static_tickers": ["AAA"]},
        "schedule": {
            "timezone": "America/New_York",
            "windows": [{"days": ["fri"], "start": "18:00", "stop": "23:00"}],
        },
    })
    assert inst.schedule is not None
    assert inst.schedule.windows[0].days == (4,)


def test_load_example_prod_portfolio():
    port = load_portfolio(ROOT / "config" / "portfolios" / "sports.prod.yaml")
    assert port.id == "sports_prod"
    assert port.env == "production"
    assert port.runtime.restart == "never"
    ids = [w.instance.id for w in port.enabled_workers]
    assert ids == ["gu_sports_underdog_prod", "hp_sports_favorites_prod"]
    assert port.risk.max_concurrent_positions == 2
    assert port.risk.daily_loss_limit_cents == 500


def test_load_example_demo_portfolio():
    port = load_portfolio(ROOT / "config" / "portfolios" / "sports.demo.yaml")
    assert port.env == "demo"
    assert len(port.enabled_workers) == 2


def test_production_portfolio_rejects_demo_worker(tmp_path):
    demo = ROOT / "config" / "instances" / "gu_sports_underdog.demo.yaml"
    data = {
        "id": "bad",
        "env": "production",
        "workers": [{"instance": str(demo)}],
    }
    with pytest.raises(PortfolioError, match="demo instance"):
        parse_portfolio(data, source=tmp_path / "p.yaml")


def test_supervisor_dry_run_plan(tmp_path):
    a = _minimal_instance(tmp_path, "gu_a", "a.db")
    b = _minimal_instance(tmp_path, "hp_b", "b.db")
    portfolio_path = tmp_path / "port.yaml"
    portfolio_path.write_text(
        yaml.dump({
            "id": "test_port",
            "env": "demo",
            "workers": [{"instance": str(a)}, {"instance": str(b)}],
            "risk": {"max_concurrent_positions": 2, "daily_loss_limit_cents": 500},
            "runtime": {"spawn_stagger_seconds": 0, "poll_seconds": 1},
        }),
        encoding="utf-8",
    )
    port = load_portfolio(portfolio_path)
    plan = build_plan(port, duration_minutes=90, python_exe="python")
    assert plan.in_window
    assert len(plan.workers) == 2
    assert "--max-runtime-minutes" in plan.workers[0].argv
    assert "90" in plan.workers[0].argv
    args = parse_args(["--portfolio", str(portfolio_path), "--dry-run"])
    assert args.dry_run


def test_gate_fail_open_without_env(monkeypatch):
    monkeypatch.delenv(GATE_ENV, raising=False)
    ok, reason = check_portfolio_entry("AAA")
    assert ok
    assert reason == ""


def test_gate_pause_and_concurrent(tmp_path, monkeypatch):
    gu_db = tmp_path / "gu.db"
    hp_db = tmp_path / "hp.db"
    _blotter(gu_db, live=["FSU"])
    _blotter(hp_db)
    gate = tmp_path / "gate.db"
    init_gate(
        gate,
        portfolio_id="p",
        worker_dbs={"gu": str(gu_db), "hp": str(hp_db)},
        max_concurrent_positions=1,
        daily_loss_limit_cents=500,
    )
    monkeypatch.setenv(GATE_ENV, str(gate))
    ok, reason = check_portfolio_entry("SAC")
    assert not ok
    assert "concurrent" in reason

    set_pause(gate, True, "schedule stop_new_entries_at")
    ok, reason = check_portfolio_entry("SAC")
    assert not ok
    assert "pause" in reason or "stop_new_entries" in reason


def test_gate_daily_loss_halts(tmp_path):
    gu_db = tmp_path / "gu.db"
    hp_db = tmp_path / "hp.db"
    _blotter(gu_db, booked=[("AAA", -300)])
    _blotter(hp_db, booked=[("BBB", -250)])
    dbs = {"gu": str(gu_db), "hp": str(hp_db)}
    assert booked_session_pnl_cents(dbs) == -550
    limits = evaluate_limits(
        worker_dbs=dbs,
        max_concurrent_positions=2,
        daily_loss_limit_cents=500,
    )
    assert limits["halt"]
    assert "daily loss" in limits["reason"]


def test_entry_gate_honors_portfolio_pause(tmp_path, monkeypatch):
    gate = tmp_path / "gate.db"
    init_gate(
        gate,
        portfolio_id="p",
        worker_dbs={},
        max_concurrent_positions=2,
        daily_loss_limit_cents=500,
    )
    set_pause(gate, True, "portfolio pause_entries")
    monkeypatch.setenv(GATE_ENV, str(gate))
    ok, reason = entry_gates.check_entry_allowed(
        phase="entry",
        ticker="T",
        cash_balance_cents=10_000,
    )
    assert not ok
    assert "pause" in reason
    ok_hedge, _ = entry_gates.check_entry_allowed(
        phase="hedge",
        ticker="T",
        cash_balance_cents=10_000,
    )
    assert ok_hedge


def test_run_supervisor_poll_once(tmp_path):
    a = _minimal_instance(tmp_path, "gu_a", "a.db")
    portfolio_path = tmp_path / "port.yaml"
    portfolio_path.write_text(
        yaml.dump({
            "id": "solo",
            "workers": [{"instance": str(a)}],
            "runtime": {"spawn_stagger_seconds": 0, "poll_seconds": 1},
            "persistence": {"gate_path": str(tmp_path / "gate.db")},
        }),
        encoding="utf-8",
    )
    port = load_portfolio(portfolio_path)
    fake = FakeProc()
    spawned = []

    def spawn(planned, env, log_dir):
        spawned.append((planned.instance_id, env[GATE_ENV]))
        from orchestration.supervisor import WorkerProc
        return WorkerProc(planned=planned, proc=fake)

    result = run_supervisor(
        port,
        spawn=spawn,
        sleep_fn=lambda _s: None,
        poll_once=True,
    )
    assert result.spawned == 1
    assert spawned[0][0] == "gu_a"
    assert fake.signals  # cooperative interrupt
    assert result.reason == "poll_once"


def test_interrupt_process_is_cooperative():
    fake = FakeProc()
    interrupt_process(fake)
    assert fake.code == 0
    if os.name == "nt":
        assert fake.signals == [signal.CTRL_BREAK_EVENT]
    else:
        assert fake.signals == [signal.SIGINT]


def test_outside_window_does_not_spawn(tmp_path):
    a = _minimal_instance(tmp_path, "gu_a", "a.db")
    port = parse_portfolio(
        {
            "id": "night",
            "workers": [{"instance": str(a)}],
            "schedule": {
                "timezone": "America/New_York",
                "windows": [{"days": ["sun"], "start": "18:00", "stop": "23:00"}],
            },
        },
        source=tmp_path / "p.yaml",
    )
    result = run_supervisor(
        port,
        now=_dt("2026-12-20T10:00:00"),
        spawn=lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("must not spawn")),
        poll_once=True,
    )
    assert result.spawned == 0
    assert "outside schedule" in result.reason
