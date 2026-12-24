"""
orchestration/portfolio_gate.py

Shared portfolio risk gate used by the supervisor and by worker entry checks.

Workers read ``KALSHI_PORTFOLIO_GATE`` (sqlite). Missing env = fail-open so
solo ``main.py --instance`` is unchanged. Hedges/stops are never gated here
(``check_entry_allowed`` already skips non-entry phases).

The gate never flattens and never sends orders. A halt blocks new entries for
good; workers cancel resting entries, manage their exits and stop once flat.
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

from metrics.booked_pnl import BOOKED_PNL_SQL
from risk.trading_day import trading_day_start

GATE_ENV = "KALSHI_PORTFOLIO_GATE"


def check_portfolio_entry(ticker: str | None = None) -> tuple[bool, str]:
    """Return (ok, reason) for a new entry. Fail-open when no gate is configured."""
    path = os.environ.get(GATE_ENV, "").strip()
    if not path:
        return True, ""
    gate_path = Path(path)
    if not gate_path.is_file():
        return False, f"portfolio gate missing: {gate_path}"
    try:
        return _check_limits(read_gate(gate_path), ticker)
    except Exception as exc:
        return False, f"portfolio gate unreadable: {exc}"


def portfolio_halt_reason() -> str:
    """Why the supervisor stopped all buying, or "" if it has not."""
    path = os.environ.get(GATE_ENV, "").strip()
    if not path or not Path(path).is_file():
        return ""
    return read_gate(path)["halt_reason"]


def _check_limits(snapshot: dict[str, Any], ticker: str | None) -> tuple[bool, str]:
    if snapshot.get("pause_entries"):
        return False, snapshot.get("pause_reason") or "portfolio pause_entries"

    max_concurrent = snapshot.get("max_concurrent_positions")
    if max_concurrent:
        live = count_live_inventory(snapshot["worker_dbs"])
        if live >= int(max_concurrent):
            return False, (
                f"portfolio concurrent {live} >= {max_concurrent}"
                + (f" ({ticker})" if ticker else "")
            )

    daily_limit = snapshot.get("daily_loss_limit_cents")
    if daily_limit is not None:
        pnl = booked_session_pnl_cents(snapshot["worker_dbs"])
        if pnl <= -int(daily_limit):
            return False, (
                f"portfolio session P&L {pnl}c <= -{daily_limit}c daily loss"
            )
    return True, ""


def init_gate(
    path: str | Path,
    *,
    portfolio_id: str,
    worker_dbs: dict[str, str],
    max_concurrent_positions: int | None,
    daily_loss_limit_cents: int | None,
) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with _conn(path) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS meta (
                k TEXT PRIMARY KEY,
                v TEXT
            );
            CREATE TABLE IF NOT EXISTS workers (
                instance_id TEXT PRIMARY KEY,
                db_path TEXT NOT NULL
            );
            """
        )
        _put_meta(conn, "portfolio_id", portfolio_id)
        _put_meta(conn, "pause_entries", "0")
        _put_meta(conn, "pause_reason", "")
        _put_meta(conn, "halt_reason", "")
        _put_meta(
            conn,
            "max_concurrent_positions",
            "" if max_concurrent_positions is None else str(max_concurrent_positions),
        )
        _put_meta(
            conn,
            "daily_loss_limit_cents",
            "" if daily_loss_limit_cents is None else str(daily_loss_limit_cents),
        )
        conn.execute("DELETE FROM workers")
        for instance_id, db_path in worker_dbs.items():
            conn.execute(
                "INSERT INTO workers(instance_id, db_path) VALUES (?, ?)",
                (instance_id, str(db_path)),
            )
    return path


def set_pause(path: str | Path, paused: bool, reason: str = "") -> None:
    with _conn(path) as conn:
        _put_meta(conn, "pause_entries", "1" if paused else "0")
        _put_meta(conn, "pause_reason", reason if paused else "")


def set_halt(path: str | Path, reason: str) -> None:
    """Stop all buying until the supervisor is started again."""
    with _conn(path) as conn:
        _put_meta(conn, "pause_entries", "1")
        _put_meta(conn, "pause_reason", reason)
        _put_meta(conn, "halt_reason", reason)


def read_gate(path: str | Path) -> dict[str, Any]:
    with _conn(path) as conn:
        meta = dict(conn.execute("SELECT k, v FROM meta").fetchall())
        workers = list(conn.execute("SELECT instance_id, db_path FROM workers"))
    dbs = {str(instance_id): str(db_path) for instance_id, db_path in workers}
    return {
        "portfolio_id": meta.get("portfolio_id") or "",
        "pause_entries": meta.get("pause_entries") == "1",
        "pause_reason": meta.get("pause_reason") or "",
        "halt_reason": meta.get("halt_reason") or "",
        "max_concurrent_positions": _maybe_int(meta.get("max_concurrent_positions")),
        "daily_loss_limit_cents": _maybe_int(meta.get("daily_loss_limit_cents")),
        "worker_dbs": dbs,
    }


def count_live_inventory(worker_dbs: dict[str, str]) -> int:
    total = 0
    for db_path in worker_dbs.values():
        total += _live_inventory_count(db_path)
    return total


def booked_session_pnl_cents(
    worker_dbs: dict[str, str],
    now: datetime | None = None,
) -> int:
    """Sum of P&L booked this trading day, whenever the trade was entered."""
    # Same format as the blotter's exit_time, which SQLite compares as text.
    cutoff = trading_day_start(now).strftime("%Y-%m-%dT%H:%M:%S.%f+00:00")
    total = 0
    for db_path in worker_dbs.values():
        total += _booked_pnl_since(db_path, cutoff)
    return total


def evaluate_limits(
    *,
    worker_dbs: dict[str, str],
    max_concurrent_positions: int | None,
    daily_loss_limit_cents: int | None,
) -> dict[str, Any]:
    live = count_live_inventory(worker_dbs)
    pnl = booked_session_pnl_cents(worker_dbs)
    halt = False
    pause = False
    reason = ""
    if daily_loss_limit_cents is not None and pnl <= -int(daily_loss_limit_cents):
        halt = True
        reason = f"portfolio session P&L {pnl}c hit daily loss {daily_loss_limit_cents}c"
    elif (
        max_concurrent_positions is not None
        and live >= int(max_concurrent_positions)
    ):
        pause = True
        reason = f"portfolio concurrent {live} >= {max_concurrent_positions}"
    return {
        "live_inventory": live,
        "booked_pnl_cents": pnl,
        "halt": halt,
        "pause_entries": pause,
        "reason": reason,
    }


def _live_inventory_count(db_path: str) -> int:
    return _query_int(
        db_path,
        """
        SELECT COUNT(*) FROM parent_trades p
        WHERE EXISTS (
            SELECT 1 FROM trades l
            WHERE l.parent_trade_id = p.trade_id
              AND l.status = 'open'
              AND COALESCE(l.contracts, 0) > 0
        )
        """,
    )


def _booked_pnl_since(db_path: str, cutoff: str) -> int:
    return _query_int(db_path, BOOKED_PNL_SQL, (cutoff,))


def _query_int(db_path: str, sql: str, params: tuple = ()) -> int:
    """
    Run a read-only query that returns one number.

    A missing file is a worker that has not traded yet, so 0. Any other failure
    raises: reading it as 0 would switch the shared limits off.
    """
    path = Path(db_path)
    if not path.is_file():
        return 0
    conn = sqlite3.connect(
        f"file:{path.resolve().as_posix()}?mode=ro", uri=True, timeout=5
    )
    try:
        row = conn.execute(sql, params).fetchone()
    finally:
        conn.close()
    return int(row[0] if row else 0)


@contextmanager
def _conn(path: str | Path) -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(str(path), timeout=5)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=3000")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _put_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta(k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
        (key, value),
    )


def _maybe_int(raw: str | None) -> int | None:
    if raw is None or raw == "":
        return None
    return int(raw)
