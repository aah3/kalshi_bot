"""
trading/order_journal.py

Orders this bot sent, on disk, so a restarted worker can tell its own orders
from the operator's and find out what happened to them while it was down.

Kept in the worker's own SQLite database. An order stays "open" here until the
bot has seen how it ended.
"""

from __future__ import annotations

import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any

_SCHEMA = """
CREATE TABLE IF NOT EXISTS bot_orders (
    client_order_id TEXT PRIMARY KEY,
    order_id        TEXT,
    ticker          TEXT NOT NULL,
    trade_type      TEXT NOT NULL,
    side            TEXT NOT NULL,
    strategy        TEXT NOT NULL,
    trade_id        TEXT,
    sent_at         INTEGER NOT NULL,
    done            INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_bot_orders_order ON bot_orders(order_id);
CREATE TABLE IF NOT EXISTS bot_fills (
    fill_key TEXT PRIMARY KEY,
    seen_at  INTEGER NOT NULL
);
"""
KEEP_SECONDS = 30 * 24 * 3600


class OrderJournal:
    def __init__(self, db_path: str | Path) -> None:
        self._db_path = str(db_path)
        cutoff = int(time.time()) - KEEP_SECONDS
        with closing(self._connect()) as conn, conn:
            conn.executescript(_SCHEMA)
            conn.execute("DELETE FROM bot_fills WHERE seen_at < ?", (cutoff,))
            conn.execute("DELETE FROM bot_orders WHERE done = 1 AND sent_at < ?", (cutoff,))

    def sending(self, client_order_id: str, ctx: dict[str, Any]) -> None:
        """Call before the order goes out, so a crash in between is recoverable."""
        self._run(
            "INSERT INTO bot_orders (client_order_id, ticker, trade_type, side,"
            " strategy, trade_id, sent_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            client_order_id, ctx["ticker"], ctx["trade_type"], ctx.get("side", "yes"),
            ctx.get("strategy", ""), ctx.get("trade_id"), int(time.time()),
        )

    def accepted(self, client_order_id: str, order_id: str) -> None:
        self._run(
            "UPDATE bot_orders SET order_id = ? WHERE client_order_id = ?",
            order_id, client_order_id,
        )

    def not_placed(self, client_order_id: str) -> None:
        self._run("UPDATE bot_orders SET done = 1 WHERE client_order_id = ?", client_order_id)

    def done(self, order_id: str) -> None:
        self._run("UPDATE bot_orders SET done = 1 WHERE order_id = ?", order_id)

    def fill_applied(self, fill_key: str) -> None:
        self._run("INSERT OR IGNORE INTO bot_fills VALUES (?, ?)", fill_key, int(time.time()))

    def open_orders(self) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute("SELECT * FROM bot_orders WHERE done = 0 ORDER BY sent_at, rowid")
            return [dict(r) for r in rows]

    def applied_fills(self) -> set[str]:
        with closing(self._connect()) as conn:
            return {r[0] for r in conn.execute("SELECT fill_key FROM bot_fills")}

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self._db_path, timeout=5)

    def _run(self, sql: str, *params: Any) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute(sql, params)
