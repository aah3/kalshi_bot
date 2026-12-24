"""A breached loss limit stops buying, but exits stay managed until flat."""

import asyncio
import sqlite3
from types import SimpleNamespace

import pytest

import main
from orchestration import portfolio_gate, supervisor
from orchestration.portfolio_gate import check_portfolio_entry, init_gate, set_halt
from risk.circuit_breaker import CircuitBreaker, Position
from tests.test_unattended_lifecycle import supervise  # noqa: F401  (fixture)


def signal(phase):
    return SimpleNamespace(
        ticker="T", size_cents=80, limit_price=70, meta={"phase": phase}, strategy="s"
    )


async def _noop():
    return None


# ── Circuit breaker ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("phase", ["hedge", "exit", "stop_loss"])
def test_tripped_breaker_blocks_entries_only(phase):
    cb = CircuitBreaker(_noop)
    cb.is_tripped = True
    assert not cb.approve(signal("entry"))
    assert cb.approve(signal(phase))


def test_position_cap_does_not_block_a_stop(monkeypatch):
    import risk.circuit_breaker as mod

    monkeypatch.setattr(mod.config, "MAX_OPEN_POSITIONS", 1)
    cb = CircuitBreaker(_noop)
    cb._positions["X"] = Position("X", "s", 80, 80, 80, "yes")
    assert not cb.approve(signal("entry"))
    assert cb.approve(signal("stop_loss"))


# ── Worker wind-down ──────────────────────────────────────────────────────────

class FakeExecution:
    def __init__(self, *orders):
        self._open_orders = {o: {"ticker": "T"} for o in orders}
        self.missing_orders = set()
        self.cancel_reduced_by = {}
        self.cancelled = []

    @property
    def open_orders(self):
        return dict(self._open_orders)

    async def cancel_order(self, order_id, ticker=None):
        self.cancelled.append(order_id)
        self._open_orders.pop(order_id, None)
        self.cancel_reduced_by[order_id] = 1.0
        return True


@pytest.fixture
def worker(monkeypatch):
    held = [{"ticker": "T"}]
    execution = FakeExecution("entry-1", "tp-1")
    pending = {
        "entry-1": {"ticker": "T", "trade_type": "entry", "size": 1.0},
        "tp-1": {"ticker": "T", "trade_type": "exit", "size": 1.0},
    }
    for name, value in {
        "_execution": execution, "_pending_orders": pending, "_inflight_submits": {},
        "_order_fills": {}, "_order_journal": None, "_circuit_breaker": None,
        "_live_inventory_rows": lambda: held, "WIND_DOWN_POLL_SECONDS": 0.001,
        "_shutdown_event": asyncio.Event(),
    }.items():
        monkeypatch.setattr(main, name, value)
    return SimpleNamespace(held=held, execution=execution, pending=pending)


def test_halt_cancels_entries_and_waits_until_flat(worker):
    async def run():
        task = asyncio.create_task(main.kill_switch())
        await asyncio.sleep(0.05)
        # The take-profit still rests, and the worker still runs.
        assert worker.execution.cancelled == ["entry-1"]
        assert "tp-1" in worker.execution.open_orders
        assert not main._shutdown_event.is_set()

        worker.held.clear()
        await asyncio.sleep(0.02)
        assert not main._shutdown_event.is_set()  # an order is still unaccounted for

        worker.pending.clear()
        await asyncio.wait_for(task, 1)
        assert main._shutdown_event.is_set()

    asyncio.run(run())


def test_wind_down_survives_an_error(worker, monkeypatch):
    answers = iter([sqlite3.OperationalError("locked")])

    def rows():
        for exc in answers:
            raise exc
        return []

    worker.pending.clear()
    monkeypatch.setattr(main, "_live_inventory_rows", rows)
    asyncio.run(asyncio.wait_for(main.kill_switch(), 1))
    assert main._shutdown_event.is_set()


@pytest.mark.parametrize("phase, sent", [("entry", False), ("stop_loss", True)])
def test_ticks_after_a_halt_only_send_exits(worker, monkeypatch, phase, sent):
    class Reached(Exception):
        pass

    def record_signal(_):
        raise Reached

    cb = CircuitBreaker(_noop)
    cb.is_tripped = True
    sig = signal(phase)
    sig.side, sig.edge, sig.edge_to_vig = SimpleNamespace(value="yes"), 0, 0
    monkeypatch.setattr(main, "_circuit_breaker", cb)
    monkeypatch.setattr(main, "_strategy", SimpleNamespace(
        evaluate=lambda _t: sig, get_position=lambda _t: None))
    monkeypatch.setattr(main, "check_stop_loss_allowed", lambda *_: (True, ""))
    monkeypatch.setattr(main, "config", SimpleNamespace(STOP_LOSS_CLOSE_WINDOW_MINUTES=0))
    monkeypatch.setattr(main, "_store", SimpleNamespace(record_signal=record_signal))
    if sent:
        with pytest.raises(Reached):
            asyncio.run(main.on_tick({}))
    else:
        asyncio.run(main.on_tick({}))


def test_worker_follows_a_portfolio_halt(tmp_path, monkeypatch):
    gate = init_gate(tmp_path / "g.db", portfolio_id="p", worker_dbs={},
                     max_concurrent_positions=None, daily_loss_limit_cents=None)
    monkeypatch.setenv(portfolio_gate.GATE_ENV, str(gate))
    calls = []

    async def kill():
        calls.append(1)

    async def run():
        monkeypatch.setattr(main, "_shutdown_event", asyncio.Event())
        monkeypatch.setattr(main, "_portfolio_monitor", None)
        cb = CircuitBreaker(kill)
        monkeypatch.setattr(main, "_circuit_breaker", cb)
        loop = asyncio.create_task(main._portfolio_risk_sync_loop(0.001))
        await asyncio.sleep(0.02)
        assert not cb.is_tripped
        set_halt(gate, "loss")
        await asyncio.sleep(0.05)
        main._shutdown_event.set()
        await loop
        assert cb.is_tripped and cb.portfolio_halt

    asyncio.run(run())
    assert calls == [1]
    assert check_portfolio_entry("T") == (False, "loss")
    # Starting the supervisor again clears it.
    init_gate(gate, portfolio_id="p", worker_dbs={},
              max_concurrent_positions=None, daily_loss_limit_cents=None)
    assert portfolio_gate.portfolio_halt_reason() == ""


# ── Supervisor ────────────────────────────────────────────────────────────────

def test_loss_halt_leaves_workers_running_until_they_exit(supervise, monkeypatch):  # noqa: F811
    _, procs, run = supervise
    halts, polls = [], []
    monkeypatch.setattr(supervisor, "evaluate_limits", lambda **_: {
        "halt": True, "pause_entries": False, "reason": "hit daily loss"})

    def flaky_set_halt(_path, reason):
        halts.append(reason)
        if len(halts) == 1:
            raise sqlite3.OperationalError("locked")

    monkeypatch.setattr(supervisor, "set_halt", flaky_set_halt)

    def poll():
        polls.append(1)
        if len(polls) == 5:
            assert [p.signals for p in procs] == [0, 0]
            for p in procs:
                p.code = 0
        return False

    result = run(should_stop=poll)
    assert result.reason == "hit daily loss; all workers exited"
    assert halts == ["hit daily loss"] * 2  # retried once, then saved
