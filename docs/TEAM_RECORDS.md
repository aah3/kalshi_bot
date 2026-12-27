# Team records

`tools/team_records.py` shows each team's season next to the Kalshi price: wins and
losses, how often it was the favorite before the game and how often it then won, the same
as underdog, its last five games, and whether it wins more or less than its prices said.
It places nothing and needs no key.

```powershell
.venv\Scripts\python.exe tools\team_records.py update --sport NBA
.venv\Scripts\python.exe tools\team_records.py teams  --sport NBA
.venv\Scripts\python.exe tools\team_records.py games  --sport NBA
```

`update` fetches the games finished since the last run; the first run for a sport takes
from 3 minutes (NBA) to about 15 (baseball, college). Sports: NBA, WNBA, NCAAMB, NCAAWB,
NHL, NFL, NCAAF, MLB. Files are in `data/team_records/`. The season start dates are at the
top of the script and need a new date each season.

"vs price" is the average of result minus price: +5 means the team won 5 games in 100 more
than its prices said.

## Do records beat the price? No

Tested on 2026-12-26: 26,169 finished games in those eight sports (April 2025 to December
2026), 18,618 of them with a pregame price and at least five earlier games for both teams.
Profits are per contract, bought at the ask, after the fee, held to the end. Ranges are 95%.

- In all eight sports the price alone forecast better than the season record or a strength
  rating, and adding 13 record measures to the price made the forecast slightly worse.
- The favorite by price won 66.6% of games and the team with the better record 62.9%. When
  the two disagreed, the better record won only 41.9% of 4,115 games.
- Betting on the side with the clearly better season record lost 3.1c before August 2026
  and 3.4c since. Recent form, home and away records, wins as favorite, wins as underdog,
  head to head, rest days and schedule strength did not pay in both periods either.
- Streaks of four or more, bet with: -0.4c at first, -2.2c on games priced afterwards.
- NHL teams facing a tired opponent looked good at first (+5.0c) and then lost 4.3c on
  179 games priced afterwards.
- Prices that sat far from the team's usual level were not wrong on average.

**One exception, too small to trade yet.** In close games (favorite at 50 to 70c), a
favorite that had won 80% or more of its games as favorite (five or more of them) won 3.8
points less than its price (+/-2.5, 1,545 games). Buying its opponent made only +1.3c
(+/-2.5) after the spread and the fee. The rule was then fixed and tried on 317 women's
college games not priced before: the gap was +2.2 points (+/-5.4) and the result -1.0c.
Those 317 are included in the 1,545. It came out of more than 100 comparisons, so some of it
is luck.

## What to investigate next, in order

Each one has a test that can end it.

1. **Late player news** (NBA first, then NHL goalies). Records are old news; who plays
   tonight is not. The NBA publishes its injury report through the day and past reports
   are archived. Line each change up with our 1-minute prices and measure how long the
   price takes to move. *Drop it if* most of the move is done within a minute of the report.
2. **Bid against popular close favorites.** The exception above, but with a resting order
   at the middle instead of paying the ask, which saves most of the 2 to 3c cost. *Test:*
   replay fills on stored 1-minute prices, counting a fill only when the price trades
   through. *Drop it if* the filled orders do not win more than they cost, or the total is
   not positive both before and since August 2026.
3. **Use records to choose which 90c+ dips to buy.** The dip orders at 70c did better when
   the favorite had won 75% or more of its games: +7.1c since August against -5.1c for the
   rest, but on 40 and 49 orders (+/-13c), so this is only a hint. *Test:* report the two
   groups separately in the Sunday check, with no change to the orders. *Drop it if* the
   gap is gone after 300 new filled orders.
4. **Early prices.** Records may help when a market first opens, days before the game, and
   trading is thin. *Test:* compare the opening price and the price 30 minutes before the
   start with the result and with a simple rating. *Drop it if* the opening price is as
   accurate, or the spread is wider than the error.
5. **Sportsbook prices for college basketball.** The books already weigh records, injuries
   and matchups. NFL showed no gap; small college games are the likeliest place for one.
   Needs The Odds API ($30 for a month).

Not worth more time: win-loss records, streaks, head to head, rest days, and home or away
form as bets on their own.

## Extra data

| Data | Source | Catch |
|---|---|---|
| Records, favorite history | Kalshi's finished markets | None, this tool uses it |
| NBA injuries | official.nba.com, history since 2021-22 | Some gaps, NBA terms apply |
| NHL goalies | MoneyPuck game files | Free for non-commercial use only, ask first |
| College team ratings by day | cbbdata (Barttorvik) | Free key, terms not stated on its page |
| Sportsbook odds | The Odds API | $30 a month |
