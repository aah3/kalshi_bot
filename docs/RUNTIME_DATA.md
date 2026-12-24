# Runtime data and operator status

SQLite blotters, JSONL strategy logs, WAL files, kill-switch sentinels, and
portfolio gates live in **`data/`** (override with `KALSHI_DATA_DIR`).
Supervisor **stdout/stderr** still goes to **`logs/`**.

If a file is still at repo root, `config.resolve_runtime_path()` uses it until
you stop the process and run `.\scripts\migrate_runtime_data.ps1`. That script
**refuses** while a supervisor or `main.py --instance` worker is running.
Moving an open SQLite file on Windows can succeed and still leave the process
writing into an empty replacement DB.

## Layout

| File | What |
|------|------|
| `data/kalshi_bot_prod_gu_sports.db` / `.jsonl` | Green-up sports sleeve |
| `data/kalshi_bot_prod_hp_sports.db` / `.jsonl` | High-prob sports sleeve |
| `data/kalshi_bot_prod_sports_portfolio.gate.db` | Shared portfolio gate |
| `data/kalshi_bot_{demo,prod}.*` | Default env profile (no `--instance`) |
| `data/kalshi_bot_prod_green_up.*` / `_high_prob.*` | Legacy single-strategy prod scripts |
| `data/*.soakN-ended-*.jsonl` | Archived soak logs |
| `logs/portfolio_*.out.log` | Supervisor / worker TUI snapshots |

## Query a sleeve blotter

Always set the sleeve DB. The default `data/kalshi_bot_prod.db` is **not**
tonight's sports sleeves.

```powershell
$env:KALSHI_ENV = "production"
$env:KALSHI_PROD_DB_PATH = "data/kalshi_bot_prod_gu_sports.db"
.venv\Scripts\python.exe tools\blotter.py open
.venv\Scripts\python.exe tools\blotter.py trades --days 1
```

Repeat with `data/kalshi_bot_prod_hp_sports.db` for high-prob.

## Check supervisor + workers

```powershell
Get-CimInstance Win32_Process |
  Where-Object { $_.CommandLine -match 'orchestration.supervisor|main.py --instance' } |
  ForEach-Object { "PID $($_.ProcessId)  $($_.CommandLine)" }

.venv\Scripts\python.exe -m orchestration.supervisor --portfolio config/portfolios/sports.prod.yaml --status

.venv\Scripts\python.exe -c "from orchestration.portfolio_gate import read_gate, evaluate_limits; g=read_gate('data/kalshi_bot_prod_sports_portfolio.gate.db'); print(g); print(evaluate_limits(worker_dbs=g['worker_dbs'], max_concurrent_positions=g['max_concurrent_positions'], daily_loss_limit_cents=g['daily_loss_limit_cents']))"

Get-Content logs\portfolio_gu_sports_underdog_prod.out.log -Tail 25
Get-Content logs\portfolio_hp_sports_favorites_prod.out.log -Tail 25
```

`--status` does not spawn workers. `pause_entries` blocks **new entries**
only; hedges and stops still run. `halt` means buying has stopped until the
supervisor is started again; workers manage their exits and stop once flat. Booked session loss on the gate covers everything
**sold or settled** since 6 AM US Eastern, whenever it was entered. The
per-worker circuit breaker resets at the same hour (`risk/trading_day.py`) and
reads the same blotter figure, so restarting a worker does not reset its loss
limit. If a blotter cannot be read, new entries are blocked. Sleeve blotters are the source of truth for P&L.

## Hard rules

- Shutdown is SIGINT / CTRL_BREAK / `--max-runtime-minutes`. Never
  `Stop-Process` a trading worker.
- Shutdown cancels resting orders only. It does **not** flatten.
- `runtime.restart: never`. A dead worker stays dead until the operator
  starts it.
- Isolated DBs per sleeve. Do not point two workers at the same file.
- Bounce a worker only when in-memory strategy state is stuck
  (`ENTERED` after settlement already closed the blotter) **and** the
  blotter is actually flat for that ticker.

## Restarts and crashes

- `<db>.lock` allows one worker per database. A second one exits. The lock goes
  away with the process, so never delete the file to "unblock" a start.
- The worker's database also holds `bot_orders` and `bot_fills`. On startup the
  worker cancels its own orders left by an earlier run and books fills it missed.
  Orders the operator placed are not in the journal and are never touched.
- "Kalshi holds less than the blotter says" means the position was not restored.
  The worker opens nothing new until that blotter row is closed or settled.
- Workers are not restarted after a crash. The supervisor prints which one exited.
