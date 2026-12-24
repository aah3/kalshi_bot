"""
orchestration/supervisor.py

Phase 2 portfolio supervisor: launch N StrategyInstance workers, enforce
schedule windows, and apply a shared risk gate.

A breached loss limit stops buying for good but leaves the workers running, so
exits stay managed. Each worker stops itself once it holds nothing.

Shutdown is cooperative (SIGINT / CTRL_BREAK → workers cancel resting orders).
This process never flattens leftover or operator positions, never auto-restarts
workers, and never Stop-Process by default.
"""

from __future__ import annotations

import argparse
import os
import signal
import sqlite3
import subprocess
import sys
import time
import zlib
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, TextIO

from orchestration.portfolio import (
    REPO_ROOT,
    Portfolio,
    PortfolioError,
    default_gate_path,
    load_portfolio,
)
from orchestration.portfolio_gate import (
    GATE_ENV,
    evaluate_limits,
    init_gate,
    set_halt,
    set_pause,
)
from orchestration.schedule import (
    in_window,
    seconds_until_window,
    should_pause_entries,
)
from risk import push_alert

# Consecutive failed risk checks before the supervisor stops all buying.
MAX_CHECK_FAILURES = 5

CREATE_NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)


@dataclass
class PlannedWorker:
    instance_id: str
    instance_path: Path
    argv: list[str]
    db_path: str


@dataclass
class SupervisorPlan:
    portfolio_id: str
    in_window: bool
    pause_entries: bool
    wait_seconds: float | None
    workers: list[PlannedWorker]
    gate_path: Path
    env: str | None
    halt_reason: str = ""


@dataclass
class WorkerProc:
    planned: PlannedWorker
    proc: subprocess.Popen
    stdout: TextIO | None = None
    stderr: TextIO | None = None


@dataclass
class SupervisorResult:
    exit_code: int
    reason: str
    spawned: int = 0


SpawnFn = Callable[[PlannedWorker, dict[str, str], Path], WorkerProc]


def build_plan(
    portfolio: Portfolio,
    *,
    duration_minutes: float | None = None,
    python_exe: str | None = None,
    now: datetime | None = None,
) -> SupervisorPlan:
    python_exe = python_exe or sys.executable
    gate_path = default_gate_path(portfolio)
    open_now = in_window(portfolio.schedule, now)
    pause = should_pause_entries(portfolio.schedule, now)
    wait = None if open_now else seconds_until_window(portfolio.schedule, now)
    runtime_minutes = duration_minutes
    if runtime_minutes is None:
        runtime_minutes = portfolio.runtime.max_runtime_minutes

    workers: list[PlannedWorker] = []
    for worker in portfolio.enabled_workers:
        argv = [
            python_exe,
            str(REPO_ROOT / "main.py"),
            "--instance",
            str(worker.instance_path),
        ]
        if runtime_minutes:
            argv.extend(["--max-runtime-minutes", str(runtime_minutes)])
        from config import resolve_runtime_path

        raw_db = worker.instance.persistence.db_path or ""
        db_path = resolve_runtime_path(raw_db) if raw_db else ""
        workers.append(
            PlannedWorker(
                instance_id=worker.instance.id,
                instance_path=worker.instance_path,
                argv=argv,
                db_path=db_path,
            )
        )
    return SupervisorPlan(
        portfolio_id=portfolio.id,
        in_window=open_now,
        pause_entries=pause,
        wait_seconds=wait,
        workers=workers,
        gate_path=gate_path,
        env=portfolio.env,
    )


def format_plan(plan: SupervisorPlan) -> str:
    lines = [
        f"portfolio: {plan.portfolio_id}",
        f"  env:            {plan.env or '(inherit)'}",
        f"  in_window:      {plan.in_window}",
        f"  pause_entries:  {plan.pause_entries}",
        f"  wait_seconds:   {plan.wait_seconds}",
        f"  gate:           {plan.gate_path}",
        f"  workers:        {len(plan.workers)}",
    ]
    for worker in plan.workers:
        lines.append(f"    - {worker.instance_id}: {' '.join(worker.argv)}")
    return "\n".join(lines)


def run_supervisor(
    portfolio: Portfolio,
    *,
    duration_minutes: float | None = None,
    python_exe: str | None = None,
    now: datetime | None = None,
    spawn: SpawnFn | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    should_stop: Callable[[], bool] | None = None,
    poll_once: bool = False,
) -> SupervisorResult:
    """
    Spawn enabled workers and poll the shared gate.

    ``poll_once`` is for tests: spawn (or skip if out of window), one risk
    pass, return without waiting on children.
    """
    spawn = spawn or _spawn_worker
    plan = build_plan(
        portfolio,
        duration_minutes=duration_minutes,
        python_exe=python_exe,
        now=now,
    )
    if not portfolio.enabled:
        return SupervisorResult(0, "portfolio disabled")
    if not plan.workers:
        return SupervisorResult(1, "no enabled workers")
    if not plan.in_window:
        return SupervisorResult(
            0,
            f"outside schedule window (next in {plan.wait_seconds}s)",
        )

    worker_dbs = {
        w.instance_id: w.db_path
        for w in plan.workers
        if w.db_path
    }
    init_gate(
        plan.gate_path,
        portfolio_id=portfolio.id,
        worker_dbs=worker_dbs,
        max_concurrent_positions=portfolio.risk.max_concurrent_positions,
        daily_loss_limit_cents=portfolio.risk.daily_loss_limit_cents,
    )
    pause_reason = "schedule stop_new_entries_at" if plan.pause_entries else ""
    set_pause(plan.gate_path, plan.pause_entries, pause_reason)

    child_env = os.environ.copy()
    child_env[GATE_ENV] = str(Path(plan.gate_path).resolve())
    if portfolio.env:
        child_env["KALSHI_ENV"] = portfolio.env

    log_dir = REPO_ROOT / "logs"
    # A hash, because the name is sent to ntfy.
    alarm = push_alert.SilenceAlarm(f"{zlib.crc32(portfolio.id.encode()):08x}")
    running: list[WorkerProc] = []
    try:
        for i, planned in enumerate(plan.workers):
            running.append(spawn(planned, child_env, log_dir))
            if i + 1 < len(plan.workers) and portfolio.runtime.spawn_stagger_seconds:
                sleep_fn(portfolio.runtime.spawn_stagger_seconds)

        halt_reason = ""
        halted = ""  # why buying stopped for good
        halt_saved = False
        failures = 0
        reported: set[str] = set()
        while True:
            alarm.check_in()
            if should_stop and should_stop():
                halt_reason = "supervisor stop"
                break
            clock = now if poll_once else None
            if not in_window(portfolio.schedule, clock):
                halt_reason = "schedule window ended"
                break
            pause = should_pause_entries(portfolio.schedule, clock)
            try:
                if not halted:
                    limits = evaluate_limits(
                        worker_dbs=worker_dbs,
                        max_concurrent_positions=portfolio.risk.max_concurrent_positions,
                        daily_loss_limit_cents=portfolio.risk.daily_loss_limit_cents,
                    )
                    if limits["halt"]:
                        halted = limits["reason"]
                        _report_halt(halted, "A loss limit was reached.")
                    else:
                        want_pause = pause or bool(limits["pause_entries"])
                        reason = pause_reason if pause else limits["reason"]
                        set_pause(plan.gate_path, want_pause, reason)
                if halted and not halt_saved:
                    set_halt(plan.gate_path, halted)
                    halt_saved = True
                failures = 0
            except (sqlite3.Error, OSError) as exc:
                # A locked database usually clears; unchecked limits must not last.
                failures += 1
                _warn(f"risk check failed ({failures}/{MAX_CHECK_FAILURES}): {exc!r}")
                if failures >= MAX_CHECK_FAILURES and not halted:
                    halted = f"risk checks keep failing: {exc}"
                    _report_halt(halted, "The loss limits could not be checked.")

            for worker in running:
                name = worker.planned.instance_id
                code = worker.proc.poll()
                if code is not None and name not in reported:
                    reported.add(name)
                    _warn(
                        f"worker {name} exited with code {code} and will not restart; "
                        "nothing is managing any position it left open"
                    )
                    if code != 0:
                        push_alert.send_in_background(
                            "Trading bot strategy crashed",
                            "One strategy stopped and will not restart. Nothing is "
                            "managing any position it left open.",
                        )

            alive = [w for w in running if w.proc.poll() is None]
            if not alive:
                halt_reason = "all workers exited"
                break
            if poll_once:
                halt_reason = "poll_once"
                break
            sleep_fn(portfolio.runtime.poll_seconds)

        _interrupt_all(running)
        _wait_all(running, sleep_fn=sleep_fn)
        halt_reason = "; ".join(filter(None, [halted, halt_reason]))
        stuck = [w.planned.instance_id for w in running if w.proc.poll() is None]
        if stuck:
            halt_reason += f"; still running after the stop signal: {', '.join(stuck)}"
            _warn(halt_reason)
            push_alert.send_in_background(
                "Trading bot did not stop",
                "A strategy is still running after it was told to stop.",
            )
        alarm.cancel()
        return SupervisorResult(1 if stuck else 0, halt_reason, spawned=len(running))
    except BaseException:
        # Never leave workers trading with nobody checking the shared limits.
        _interrupt_all(running)
        push_alert.send_in_background(
            "Trading bot stopped with an error",
            "The supervisor crashed and stopped every strategy. Nothing is managing "
            "any open position.",
        )
        raise
    finally:
        _close_logs(running)


def _report_halt(reason: str, cause: str) -> None:
    _warn(f"no more buying: {reason}; exits are still managed")
    push_alert.send_in_background(
        "Trading bot stopped buying",
        f"{cause} It keeps managing the positions it holds and stops once it holds none.",
    )


def _warn(message: str) -> None:
    print(f"supervisor: {message}", file=sys.stderr, flush=True)


def interrupt_process(proc: subprocess.Popen) -> None:
    """Cooperative stop. Never flattens. Does not use Stop-Process / kill()."""
    if proc.poll() is not None:
        return
    try:
        if sys.platform == "win32":
            proc.send_signal(signal.CTRL_BREAK_EVENT)
        else:
            proc.send_signal(signal.SIGINT)
    except (ProcessLookupError, OSError):
        return


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Launch N StrategyInstance workers with a shared portfolio risk gate. "
            "Shutdown cancels resting orders; it does not flatten."
        )
    )
    parser.add_argument(
        "--portfolio",
        required=True,
        metavar="PATH",
        help="Portfolio YAML/JSON (workers + shared risk + schedule)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the spawn plan and exit (no processes, no orders)",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="Print window / pause state and exit",
    )
    parser.add_argument(
        "--duration-minutes",
        type=float,
        default=None,
        help="Passed through as --max-runtime-minutes on each worker",
    )
    parser.add_argument(
        "--skip-confirm",
        action="store_true",
        help="Skip the production YES gate (automation only)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        portfolio = load_portfolio(args.portfolio)
    except (PortfolioError, OSError) as exc:
        print(f"Portfolio error: {exc}", file=sys.stderr)
        return 1

    plan = build_plan(portfolio, duration_minutes=args.duration_minutes)
    print(format_plan(plan))
    if args.status or args.dry_run:
        return 0

    if (portfolio.env or os.environ.get("KALSHI_ENV", "")).lower() == "production":
        if not args.skip_confirm:
            confirm = input("Type YES to supervise PRODUCTION workers: ").strip()
            if confirm != "YES":
                print("Aborted.")
                return 0

    if not push_alert.enabled():
        print(f"phone alerts: off ({push_alert.TOPIC_ENV} is not set)")

    stop = {"flag": False}

    def _handle(sig, frame) -> None:  # noqa: ARG001
        stop["flag"] = True

    signal.signal(signal.SIGINT, _handle)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle)
    if sys.platform == "win32" and hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, _handle)

    result = run_supervisor(
        portfolio,
        duration_minutes=args.duration_minutes,
        should_stop=lambda: stop["flag"],
    )
    print(f"supervisor stopped: {result.reason} (spawned {result.spawned})")
    return result.exit_code


def _spawn_worker(
    planned: PlannedWorker,
    env: dict[str, str],
    log_dir: Path,
) -> WorkerProc:
    log_dir.mkdir(parents=True, exist_ok=True)
    out_path = log_dir / f"portfolio_{planned.instance_id}.out.log"
    err_path = log_dir / f"portfolio_{planned.instance_id}.err.log"
    stdout = open(out_path, "a", encoding="utf-8")
    stderr = open(err_path, "a", encoding="utf-8")
    kwargs: dict = dict(
        cwd=str(REPO_ROOT),
        env=env,
        stdout=stdout,
        stderr=stderr,
    )
    if sys.platform == "win32" and CREATE_NEW_PROCESS_GROUP:
        kwargs["creationflags"] = CREATE_NEW_PROCESS_GROUP
    proc = subprocess.Popen(planned.argv, **kwargs)
    return WorkerProc(planned=planned, proc=proc, stdout=stdout, stderr=stderr)


def _interrupt_all(running: list[WorkerProc]) -> None:
    for worker in running:
        interrupt_process(worker.proc)


def _wait_all(
    running: list[WorkerProc],
    *,
    sleep_fn: Callable[[float], None],
    timeout: float = 45.0,
) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if all(w.proc.poll() is not None for w in running):
            return
        sleep_fn(0.5)


def _close_logs(running: list[WorkerProc]) -> None:
    for worker in running:
        for handle in (worker.stdout, worker.stderr):
            if handle is None:
                continue
            try:
                handle.close()
            except OSError:
                pass


if __name__ == "__main__":
    sys.exit(main())
