# Bet sizing test

`tools/bet_sizing.py` replays the same past orders under different sizing rules and
compares the bankrolls. It reads a CSV and never sends an order.

Sizing cannot create an edge. It only decides how fast a real one grows and how far the
bankroll falls on the way.

## Run it

```powershell
.venv\Scripts\python.exe tools\bet_sizing.py orders_70.csv
.venv\Scripts\python.exe tools\bet_sizing.py orders_70.csv --rules flat:1 percent:1,2 kelly:0.1,0.25@learn --max-bet-pct 2
.venv\Scripts\python.exe tools\bet_sizing.py orders_70.csv --start 2026-08-01      # learn from earlier orders, bet from August
.venv\Scripts\python.exe tools\bet_sizing.py orders_70.csv --true-win-rate 0.704   # what if there is no edge?
```

Rules are `flat:dollars`, `percent:of the bankroll` and `kelly:fraction@win-rate`. Commas
try several values. The win rate can be `learn`, `cautious`, `recent`, `hindsight` or a
number; the top of the script explains each.

| Option | Meaning |
|---|---|
| `--bankroll` | Starting money, $100 by default |
| `--max-bet-pct`, `--max-bet-dollars`, `--max-open-pct` | Limits on one bet and on all open bets |
| `--share` | Part of the available contracts we would get, 0.1 by default |
| `--prior` | How many break-even bets learning starts from, 100 by default |
| `--resting-ties-up-cash` | Waiting orders hold their cost. Kalshi's error page suggests cancelling resting orders to free balance, so it probably works this way |
| `--whole-contracts` | Round down to whole contracts |
| `--draws` | Random seasons per rule, 1,000 by default |

## The input file

One row per order, from any strategy. Times are unix seconds and prices are dollars.

| Column | Meaning |
|---|---|
| `placed`, `filled`, `settled` | Leave `filled` empty if the order never filled |
| `price`, `won` | 0.70, and 1 or 0 |
| `fee_rate` | Optional, 0.0175 (resting) by default, 0.07 for buying at the ask |
| `available` | Optional, contracts that could have been bought |

Bets must be held to the end. Early exits are not supported.

## Reading the table

- **ended with, worst fall**: the real order of games, starting from the bankroll.
- **per $ bet**: profit divided by all money bet.
- **short**: orders cut or skipped because the cash or the open limit was used up.
- **median, bad season**: middle and worst 5% of random seasons built from whole days of
  the same games. `--true-win-rate` redraws the results instead.
- **fell 50%+**: how often the bankroll halved from a peak at some point.

## What it leaves out

- The fee is not rounded up to a whole cent, which matters for orders of one or two contracts.
- The `available` count comes from past volume. Where we would have stood in the queue is unknown.
- Random seasons repeat the past. They cannot show an edge fading away.
