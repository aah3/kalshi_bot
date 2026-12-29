# 70c and 80c favorites orders (practice mode)

`tools/favorite_dips.py` runs the strategy with practice money on live Kalshi prices.
**It cannot send a real order.** Whether the rule makes money is still being tested.

## What it does

1. **Scan.** Every 15 minutes it lists the games in 41 leagues. It looks at each game
   once: about 30 minutes before the start, or 9 hours before the expected end for tennis,
   UFC, boxing, esports and cricket, where Kalshi gives no start.
2. **Order.** If a side of the game winner market is priced at 90c or more (the middle of
   bid and ask) and the spread is 10c or less, it places one practice buy order at 70c.
3. **Wait.** The order stays in for the whole game. It fills only when the price goes
   below 70c, because at exactly 70c other orders may be ahead of ours.
4. **Finish.** A filled bet is held until Kalshi pays out. An unfilled order ends with
   the game.

The same program also runs a second account that orders the same games at **80c**, with
its own bankroll, limits and record. It fills more often, so it teaches us sooner. On past
games since August it made +3.7c per contract (give or take 2.7c) on 736 filled orders,
against +5.0c (give or take 3.9c) on 479 at 70c. The 80c price was picked after comparing
many, so only new games can prove it. The two bet on the same games: do not add their
results together, and do not treat them as spreading risk.

Several games at once each get their own order, first come first served, until the money
cap is reached.

## Run it

It reads public data only, so it needs no key.

```powershell
.venv\Scripts\python.exe tools\favorite_dips.py run
.venv\Scripts\python.exe tools\favorite_dips.py report
```

`run` goes on until Ctrl+C (or `--minutes N`). After a restart it picks up its open orders
and reads the prices it missed, so a dip while it was off still counts. Games that came due
while it was off are not bet on. Files are in `data/favorite_dips/`,
and in `data/favorite_dips/80c/` for the 80c account.

## Money settings

In `config/favorite_dips.yaml`. Each account gets these separately:

| Setting | Default | Meaning |
|---|---|---|
| `bankroll_dollars` | 1000 | Practice money to start with |
| `bet_pct` | 0.5 | Cost of one normal order with its fee, as a share of the current bankroll, rounded down to whole contracts |
| `max_committed_pct` | 25 | Most money in waiting orders and open bets together. A game that would go over it is skipped |
| `daily_loss_pct` | 5 | After losing this share of the day's starting bankroll, it cancels waiting orders and buys nothing until 6 AM US Eastern. Open bets are held |
| `high_start_cents` | 95 | A favorite priced here or higher before the game gets a bigger bet |
| `high_start_times` | 2 | How many normal bets it gets |
| `tennis_times` | 0.5 | How many normal bets a tennis favorite gets. One with a high start gets both, 2 x 0.5 = 1 |

### Bigger and smaller bets (on trial since 2026-12-29)

On a $1,000 bankroll a normal order is about $5, a 95c+ favorite gets about $10 and tennis
about $2.50. On past games in the main leagues, profit per dollar bet was:

| Start price | 70c, before Aug | 70c, since Aug | 80c, before Aug | 80c, since Aug |
|---|---|---|---|---|
| 95c or more | +26.5% ± 8.0 | +14.2% ± 8.5 | +15.0% ± 5.0 | +9.1% ± 5.0 |
| Below 95c | +15.0% ± 4.7 | +3.3% ± 4.1 | +8.0% ± 3.0 | +2.9% ± 2.4 |

The pattern was found on those same games, so it is not proven. `report` therefore shows
what the same bet on every game would have made, and the results for 95c+, 96c+, below 95c,
tennis and other sports. It counts only orders placed since the sizes differ. Each saved
order keeps the normal size in `base`. The real money test is not affected: it stays at one
contract per order.

`max_committed_pct` is also the most the strategy can lose if every open order fills and
loses. On the 2,971 past orders since August, a 25% cap skipped 57 (2%), 15% skipped 386
(13%), and without a cap the most in use at once was 43%.

The 25% figures are for 70c orders. At 80c more of them can fill at once.

The 70c rule (90c, 70c, hold to the end) is fixed in `strategy/favorite_dips.py`. It
must stay the same as the weekly check, or the two stop describing the same strategy.

## Where it differs from the weekly check

The weekly check decides whether the rule works. This program shows how it runs day to day.

- **One bet per game.** With a draw possible, "A wins" and "B does not win" can both be at
  90c. This takes the team to win, the weekly check counts
  both. It happened in 27 of 3,799 past games.
- Orders can be skipped or canceled by the limits above.
- A split payout, such as a canceled game, is booked at what Kalshi paid.

## What practice cannot tell you

- Whether all contracts would have filled. It assumes the full order does. That is
  reasonable for 14 contracts and less so for hundreds.
- How Kalshi treats many waiting orders. They probably tie up cash, so the cap counts them
  in full.

## Real money

A separate program places these orders for real, one contract each. See
[FAVORITE_DIPS_LIVE.md](FAVORITE_DIPS_LIVE.md). This one still cannot send an order.
