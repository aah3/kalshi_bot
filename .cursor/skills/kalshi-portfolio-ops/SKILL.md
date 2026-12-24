---
name: kalshi-portfolio-ops
description: >-
  Operate the Kalshi portfolio supervisor and dual sports sleeves: launch,
  status (processes, gate, blotter, logs), bounce leftover ENTERED state,
  migrate data/ runtime files, and shut down without flattening. Use when
  the user asks about the supervisor, dual sleeves, bot status, gate pause,
  green_up/high_prob production workers, or run_portfolio_prod.
---

# Kalshi portfolio ops

## Hard rules

- Never flatten. Shutdown is SIGINT / CTRL_BREAK / `--max-runtime-minutes`.
- Never `Stop-Process` a trading worker on Windows.
- Never start production without typed YES (`run_portfolio_prod.ps1`) unless
  the operator set `-SkipConfirm` and acknowledged real money in chat.
- One process = one strategy. N strategies = supervisor + N `--instance`
  workers. `runtime.restart: never`.
- Isolated DBs. Query the **sleeve** file, not `data/kalshi_bot_prod.db`.
- Do not move a live `.db`. `.\scripts\migrate_runtime_data.ps1` refuses while
  a supervisor or worker is running. Stop first, then migrate.

## Launch

```powershell
.\scripts\run_portfolio_prod.ps1 -DurationMinutes 420
.\scripts\run_portfolio_prod.ps1 -DryRun
```

Portfolio: `config/portfolios/sports.prod.yaml` (GU basketball/hockey/tennis,
HP football/baseball/soccer). Spawn stagger is 3s (REST 429s). Workers get
`KALSHI_PORTFOLIO_GATE`. Missing gate env = fail-open (solo `main.py`).

## Status

Full command list: [docs/RUNTIME_DATA.md](../../../docs/RUNTIME_DATA.md).

Minimum check:

1. Supervisor + two `main.py --instance` processes alive.
2. Gate: `pause_entries` (slots full or schedule) vs `halt` (shutting down).
3. Each sleeve: `tools/blotter.py open` with `KALSHI_PROD_DB_PATH` set to
   `data/kalshi_bot_prod_gu_sports.db` or `_hp_sports.db`.
4. Tails: `logs/portfolio_*_prod.out.log` and `data/*.jsonl` (`-Tail`, GU jsonl is huge).

Gate booked P&L covers trades entered since **6 AM US Eastern** and resets then. Trust the blotter.

## Leftover ENTERED after settlement

If Kalshi settled a market (`no`/`yes`) and the blotter parent is closed but
the strategy object is still `ENTERED`, the concurrent slot stays occupied.
**Bounce that worker only** after confirming blotter inventory is 0 for that
ticker. Reload reads the blotter and frees the slot. Do not flatten.

## Windows spawn

Workers use `CREATE_NEW_PROCESS_GROUP` so `CTRL_BREAK_EVENT` reaches them.
Hidden-window `AttachConsole` / `GenerateConsoleCtrlEvent` fails (Win32 187).
PowerShell `$PID` is the host — never `foreach ($pid in ...)`.
