# Portfolio ops reference

## Current production files

| Piece | Path |
|-------|------|
| Portfolio | `config/portfolios/sports.prod.yaml` |
| GU instance | `config/instances/gu_sports_underdog.prod.yaml` |
| HP instance | `config/instances/hp_sports_favorites.prod.yaml` |
| Runner | `scripts/run_portfolio_prod.ps1` |
| Gate | `data/kalshi_bot_prod_sports_portfolio.gate.db` |
| GU DB/log | `data/kalshi_bot_prod_gu_sports.db` / `.jsonl` |
| HP DB/log | `data/kalshi_bot_prod_hp_sports.db` / `.jsonl` |
| TUI logs | `logs/portfolio_gu_sports_underdog_prod.out.log`, `logs/portfolio_hp_sports_favorites_prod.out.log` |

## Caps (sports.prod.yaml)

- Per sleeve: $1 max position, 1 concurrent, $5 sleeve daily loss, `risk.scope: sleeve`
- Portfolio gate: 2 concurrent across workers, $5 booked session loss
- Drawdown % stays whole-account (catastrophe ceiling)

## Related

- Runtime paths: `docs/RUNTIME_DATA.md`
- Schema: `docs/STRATEGY_INSTANCE.md`
- Prod soak skill: `kalshi-prod-soak`
