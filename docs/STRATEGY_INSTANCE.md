# StrategyInstance — continuous multi-strategy framework (Phase 1)

Phase 1 adds a declarative **StrategyInstance** so one worker can run all day
with mid-session rediscovery, without rewriting strategy/execution cores.
Phase 2 adds a **portfolio supervisor** that launches N workers, a **shared
risk gate**, and **schedule windows**. Shutdown still cancels resting orders
only — it does not flatten.

## What shipped

| Piece | Path |
|--------|------|
| Schema + YAML/JSON loader | `orchestration/strategy_instance.py` |
| Adapter → CLI args / criteria / risk | `orchestration/instance_adapter.py` |
| Universe refresh (add/drop watch) | `orchestration/universe_manager.py` |
| Example instances | `config/instances/*.{demo,prod}.yaml` |
| CLI | `python main.py --instance PATH [--instance-id ID]` |
| Portfolio schema + loader | `orchestration/portfolio.py` |
| Schedule windows | `orchestration/schedule.py` |
| Shared risk gate | `orchestration/portfolio_gate.py` |
| Supervisor (N workers) | `python -m orchestration.supervisor --portfolio PATH` |
| Example portfolios | `config/portfolios/sports.{demo,prod}.yaml` |
| Prod runner | `.\scripts\run_portfolio_prod.ps1` |

## Run (demo)

```bash
# Dry-run discovery only
python main.py --instance config/instances/gu_sports_underdog.demo.yaml --discover-only

# Trade with 15-minute rediscovery
python main.py --instance config/instances/gu_sports_underdog.demo.yaml

# Schedulable wrapper (demo env forced)
.\scripts\run_instance_demo_soak.ps1
.\scripts\run_instance_demo_soak.ps1 -DurationMinutes 90

# Phase 2 — N workers, shared gate (no orders on --dry-run)
python -m orchestration.supervisor --portfolio config/portfolios/sports.demo.yaml --dry-run
```

Soak / ops skills (Agent): `.cursor/skills/kalshi-demo-soak`,
`.cursor/skills/kalshi-prod-soak`, `.cursor/skills/kalshi-portfolio-ops`.
Log helper: `python scripts/check_soak_log.py data/<log.jsonl>`.

Requires `PyYAML` (`pip install -r requirements.txt`).

## Behavior notes

- **One process = one instance.** Multi-strategy = N processes under the
  Phase 2 supervisor (`python -m orchestration.supervisor --portfolio PATH`).
- **`refresh_seconds: null`** → startup-only discover (legacy behavior).
- **Drop policy** never unsubscribes tickers with open strategy state, resting
  orders, or blotter open/hedged trades. Protected tickers may temporarily
  exceed `max_watchlist`. Leftover blotter inventory that is not in the
  current discover set is rehydrated into strategy state (ENTERED/HEDGED),
  seeded onto the watchlist, and counted toward `max_concurrent_positions`
  so a restart cannot send a second entry while e.g. T-0039 is still open.
  An IOC/market entry that returns `fill_count=0` rolls WATCHING back to
  SCANNING and drops `_pending_orders` so a miss cannot pin the slot.
  Max-concurrent skip logs are throttled (once per ticker per 60s).
- **Risk sleeve** may tighten env-profile ceilings, never raise them.
- **`risk.scope: sleeve`** (prod default) applies session/daily loss to
  blotter-owned tickers only. Drawdown % is still whole-account. `account`
  restores the legacy whole-portfolio session-loss kill switch.
- **`instance_id`** is written into blotter `strategy_meta` and startup logs.
- **Lifecycle** `on_flat: keep_running` (default in examples) leaves the process
  up when flat so rediscovery can find new markets.
- **Shutdown** still cancels resting orders only (`on_shutdown: cancel_resting`).
- **`--max-runtime-minutes N`** (CLI or `runtime.max_runtime_minutes`) triggers that same graceful path after N minutes — use this on Windows instead of killing the process.

## Field map (quick)

See chat/plan notes for full CLI 1:1 maps. Core blocks:

- `universe` → discovery + refresh. `discover.series_prefixes` is an allowlist
  of ticker/series starts (empty = all series). Prod green_up uses basketball /
  tennis / hockey; high_prob uses football / baseball / soccer.
- `strategy_params` → `build_strategy(...)` kwargs
- `risk` / `persistence` → config + DB/log isolation. Relative `db_path` /
  `log_file` / `gate_path` resolve under `data/` (`KALSHI_DATA_DIR`). See
  [RUNTIME_DATA.md](RUNTIME_DATA.md).
- `lifecycle` / `runtime` → exit flags, monitor, quiet

## Kill-switch alerting & unattended autostart

| Piece | Path |
|--------|------|
| Out-of-band kill-switch sentinel (written by `main.kill_switch()`) | `risk/kill_switch_alert.py` |
| Operator watcher (sentinel + log tail; never `Stop-Process`, never flattens) | `scripts/watch_kill_switch.ps1` |
| Register unattended overnight autostart (Task Scheduler, at-logon) | `scripts/register_autostart.ps1` |
| Remove the autostart task | `scripts/unregister_autostart.ps1` |

- `risk/kill_switch_alert.py` writes a small, fsync'd JSON sentinel
  (`<db_stem>.kill_switch_alert.json`, next to the instance DB) the instant
  the circuit breaker's kill switch fires — independent of the buffered
  JSONL log handler, which can lose the `risk_breach` line if the process
  exits immediately after tripping.
- `scripts/watch_kill_switch.ps1` polls that sentinel (plus a log-tail
  fallback) and alerts the operator (console banner + beep). It is
  read-only with respect to the trading process: it never calls
  `Stop-Process` or flattens positions.
- A tripped breaker stops buying for good. The worker cancels its resting
  entries, keeps managing exits, and shuts down once it holds nothing.
- **Only register autostart when the operator explicitly asks** for an
  unattended overnight soak, and only after an attended session has passed
  on the current code. `register_autostart.ps1` refuses to run without
  `-Confirm` for exactly this reason. Unregister with
  `unregister_autostart.ps1` when the soak is done or before shipping
  further changes.

## Phone alerts

`risk/push_alert.py` sends alerts through [ntfy](https://ntfy.sh). They are off
until `KALSHI_NTFY_TOPIC` is set.

1. Install the ntfy app on your phone.
2. Run `python -m risk.push_alert --new-topic`. Add the line it prints to `.env`.
3. In the app, subscribe to that topic. On Android, allow it to override Do Not
   Disturb if you want alerts at night.
4. Run `python -m risk.push_alert --test` and check that your phone gets it.

Anyone who knows the topic can read its messages, so keep it out of git.
Messages never carry tickers, sizes, P&L or account details.

| Alert | Sent by |
|--------|----------|
| Buying stopped (loss limit reached, or limits could not be checked) | supervisor or worker |
| A strategy crashed, or did not stop when told to | supervisor |
| The supervisor crashed | supervisor |
| The bot went silent for 30 minutes (PC off, asleep or offline) | ntfy, unless the supervisor checks in |
| No live prices for 5 minutes, and when they return | worker |
| A position the bot is not managing, or a worker stuck starting | worker |

The silence alert needs the portfolio supervisor. It checks in every 10 minutes,
144 of the 250 messages a day that ntfy.sh allows for free. A normal stop sends
nothing.

## Phase 2 (portfolio supervisor)

One process still runs one strategy. The supervisor is a separate launcher:

```bash
python -m orchestration.supervisor --portfolio config/portfolios/sports.prod.yaml --dry-run
.\scripts\run_portfolio_prod.ps1 -DurationMinutes 1020
```

| Piece | Behavior |
|--------|----------|
| Workers | Enabled YAML paths in `workers[]`, isolated DB/log, staggered spawn (default 3s) to reduce API 429s |
| Shared gate | `KALSHI_PORTFOLIO_GATE` sqlite. `check_entry_allowed` blocks **new entries** when portfolio concurrent or booked session loss is hit, or when `pause_entries` is set. Hedges/stops still run |
| Schedule | `schedule.windows` (timezone + weekday + HH:MM, midnight wrap OK). Empty/null = always on once launched. `stop_new_entries_at` pauses entries until window `stop` |
| Loss-limit halt | No more buying until you start the supervisor again. Workers cancel resting entries, keep managing exits, and each stops once it holds nothing. The same happens if the limits cannot be checked 5 times in a row |
| Stop | Window end or operator stop → cooperative SIGINT / CTRL_BREAK on children. **Does not flatten.** `runtime.restart: never` |
| Solo workers | Unchanged. No gate env → fail-open |

Do not register this as at-logon autostart unless the operator explicitly asks after an attended session on the current code.
