# Production MVP — agent briefing

**This file is the source of truth for the current production MVP.** Ignore
`docs/ROADMAP.md` and `testing.md` for this MVP — they describe a broader,
multi-strategy roadmap that is explicitly out of scope here.

This file was reconstructed on 2026-09-17 from the operator's working notes
(`prod-mvp-next-steps.md` / `project-context.md`) after being found missing
from `origin/main` and the full git history. If a fuller version of this
document exists elsewhere, treat that one as authoritative and update this
copy to match.

## Mission (do not expand)

Run **two** $1 Sports sleeves under the portfolio supervisor:

- Green-up: `config/instances/gu_sports_underdog.prod.yaml`
- High-prob: `config/instances/hp_sports_favorites.prod.yaml`
- Portfolio: `config/portfolios/sports.prod.yaml`
- Runner: `.\scripts\run_portfolio_prod.ps1`

Per sleeve: **$1** max position, **1** concurrent, **$5** sleeve daily loss
(`risk.scope: sleeve`). Portfolio gate: **2** concurrent across workers, **$5**
booked session loss. Shutdown cancels resting orders only — it does **not**
flatten. Do **not** add `kelly` / `arb` / `mean_reversion`, and do **not** raise
size, until the operator asks.

## Hard rules

- No live trading without explicit prod approval for that session
- Never point a demo YAML at production keys (`run_instance_prod.ps1` and
  `register_autostart.ps1` both refuse `*.demo.*` instance paths)
- Never flatten the operator's manual politics GTC positions — the bot only
  acts on its own blotter-tracked legs
- Never `Stop-Process` the bot on Windows — shutdown is cooperative
  (SIGINT / `--max-runtime-minutes`), which cancels resting orders only
- Circuit-breaker **session / daily loss** is the **blotter sleeve**
  (`risk.scope: sleeve`) — operator politics / ANTREV marks must not halt
  the $1 micro-pilot. **Drawdown %** stays whole-account as a catastrophe
  ceiling (`max_drawdown_pct: 0.50`). Soaks 4–5 died on whole-account $5
  session loss; do not revert `scope` to `account` without operator sign-off.
- Leftover blotter parents (e.g. T-0039) occupy `max_concurrent_positions`
  and are rehydrated into strategy state on startup. Do not flatten them.
- Do not re-register Task Scheduler autostart unless the operator explicitly
  asks for an unattended overnight soak

## Status (as of 2026-12-20)

- Dual $1 sleeves ran attended, then cut over to the portfolio supervisor
  (`python -m orchestration.supervisor`, PR #19). Isolated DBs/logs, shared
  gate, 3s spawn stagger, `restart: never`.
- Sports discovery is split: GU = basketball/hockey/tennis; HP =
  football/baseball/soccer (PR #18).
- Sleeve session-loss (`risk.scope: sleeve`), leftover blotter restore,
  IOC 0-fill slot release, skip-log throttle, and GTC stop `post_only`
  latch are on `main` (PRs #10–#17).
- Runtime blotters/JSONL belong in `data/` — see [RUNTIME_DATA.md](RUNTIME_DATA.md).
- Kill-switch alerting and autostart tooling landed via
  [PR #2](https://github.com/aah3/kalshi_bot/pull/2). Nothing starts at logon.

## Next steps (do not reorder without operator sign-off)

1. Finish the supervised Sunday-night session; confirm both sleeves shut
   down cleanly (~02:34 ET Monday if launched at 19:34 with 420 minutes).
2. After stop: `.\scripts\migrate_runtime_data.ps1` for any root files still
   locked during this change, then restart from `data/`.
3. Raise size — only if the operator asks after both sleeves run clean.

See `/cursor/stores/bc-84d340da-a959-468a-93ab-e9d74ac961ee/docs/prod-mvp-next-steps.md`
in the project agent store for the fuller running log of what has already
happened per session.
