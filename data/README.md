# Runtime data

SQLite blotters, JSONL logs, WAL sidecars, kill-switch sentinels, and
portfolio gates live here — not in the repo root.

Defaults (override with `KALSHI_DATA_DIR` or instance YAML `persistence`):

| Kind | Typical path |
|------|----------------|
| Demo blotter / log | `data/kalshi_bot_demo.db` / `.jsonl` |
| Prod blotter / log | `data/kalshi_bot_prod.db` / `.jsonl` |
| GU sports sleeve | `data/kalshi_bot_{demo,prod}_gu_sports.*` |
| HP sports sleeve | `data/kalshi_bot_{demo,prod}_hp_sports.*` |
| Portfolio gate | `data/kalshi_bot_*_sports_portfolio.gate.db` |
| Ended soak logs | `data/kalshi_bot_prod_gu_sports.soakN-ended-*.jsonl` |

`logs/` is separate: supervisor/worker **stdout/stderr** captures, not JSONL.

These files are gitignored. Query a sleeve with
`KALSHI_PROD_DB_PATH=data/<file>.db` (or `KALSHI_DEMO_DB_PATH`) before
`tools/blotter.py`. Do not move a `.db` that a live process still has open;
stop the supervisor first, then `.\scripts\migrate_runtime_data.ps1`.

Operator notes: [docs/RUNTIME_DATA.md](../docs/RUNTIME_DATA.md).
