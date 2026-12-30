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

1. **Late player news.** Tested, see [Late news](#late-news) below: the winner price is too
   fast, and spread markets follow it late only before the game. Real but rare: at 20 contracts
   per market it would be worth roughly $100 a season, so it is parked.
2. **Bid against popular close favorites.** Tested, see [Popular favorites](#popular-favorites)
   below: positive so far, now being checked on new games. *Drop it if* 455 filled orders on
   new games do not show a profit.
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
| NBA injuries | official.nba.com, history since 2021-22 | Not used: the NBA's terms limit downloads to personal use and bar using its statistics for gambling |
| NHL goalies | MoneyPuck game files | Free for non-commercial use only, ask first |
| College team ratings by day | cbbdata (Barttorvik) | Free key, terms not stated on its page |
| Sportsbook odds | The Odds API | $30 a month |

## Late news

Tested on 2026-12-27. The NBA's injury reports were not used (see the table above).
Instead, sudden jumps in Kalshi's own winner price stood in for the news, on 1-minute prices
for the 24 hours before 1,971 NBA games. One jump in five starts in the exact minute a
quarter-hourly injury report can come out; chance would give one in fifteen.

- **Winner price: too fast.** After a jump of 3c or more, the price moved only another 0.3c
  (before August 2026) to 0.6c (since) in the next five minutes. The spread and fee cost over
  2c. Hockey looked the same, on 100 jumps.
- **Totals and player markets:** some follow late, none by enough to cover the cost.
- **Spread markets: late.** On average they had made less than half of their move by the end
  of the minute in which the winner price jumped, and needed about ten minutes for the rest.

| Winner jumped 5c or more, spread market had moved less than 1.5c | Games | Markets | Gain per contract |
|---|---|---|---|
| November and December 2026, where the lag was found | 16 | 115 | +1.8c (+/-1.1) |
| Earlier games, looked at afterwards | 35 | 157 | +2.7c (+/-1.2) |

The gain is the middle price 30 minutes later, minus the ask at the end of the jump minute,
minus one fee. It is not a settled result: held to the end, results swing by 13c or more either
way on this few games, which says nothing yet. A minute later the gain is +1.6c on both sets,
but no longer clear of zero on the earlier games. After jumps of 3 to 5c there is nothing left.

Limits: this happens in about 1 game in 40, and past data does not show how many contracts
were on offer.

**During the game the lag is gone.** On 326 NBA games since November 8, 2026, the winner price
often moved 5c or more in one minute, but only 769 of 44,128 spread quotes had moved less than
1.5c by the end of that minute. Buying those gave -2.2c (+/-1.9) in the first half of the games
and +0.8c (+/-1.6) in the second half, measured five to six minutes later.

The $100 is 51 games in about 1.3 seasons, 5 markets per game and 2.4c each, at 20 contracts.
The number of contracts is an assumption.

## Popular favorites

Tested on 2026-12-27 on the same 1,545 games as the exception above, 1,528 of them with a
usable price. The order is a bid for the underdog, placed 30 minutes before the start and left
until the start. It counts as filled only if the price trades below the bid. Profit is per
filled contract after the maker fee, held to the end.

| Bid | Filled | All | Before August 2026 | Since |
|---|---|---|---|---|
| At the best bid | 20% | +7.7c (+/-5.5) | +7.1c (+/-6.1) | +10.7c (+/-12.7) |
| At the middle | 28% | +4.7c (+/-4.7) | +3.6c (+/-5.1) | +11.1c (+/-12.0) |
| 1c under the ask | 29% | +4.5c (+/-4.6) | +3.5c (+/-5.0) | +10.3c (+/-11.9) |

The filled orders were not the bad ones, which is the usual trap with resting orders. But this
is not proof: these are mostly the games in which the pattern was first found, so the numbers
flatter it. Only new games can settle it.

The rule for new games is fixed: bid at the middle, the plan written down before this test. It
needs about 455 filled orders, or about 1,600 games, to tell +4.5c from nothing. Expect most of
a season or longer.

Since 2026-12-30 `tools/underdog_bids.py` also runs the rule live in practice mode, to see whether
the bids would really fill. See [UNDERDOG_BIDS.md](UNDERDOG_BIDS.md).

## Player track records and in-game moves

Tested on 2026-12-27 on NBA points, assists and rebounds, 327 games from November 8 to
December 26, 2026. Results come from the player's exact total, which Kalshi publishes when it
settles a market. All prices were bought at the ask, after the taker fee, unless noted.

**Track records before the game: no.** For 11,164 player games, the line priced nearest 50c was
compared with seven measures of the player's own history: how often they passed that line this
season and in the last five games, their average, a hot streak, the last game, and how often
they had beaten their prices. None predicted the result better than the price in both November
and December, and none made money in both.

**During the game: a little mean reversion, no momentum, nothing to trade.**

| | Points | Assists | Rebounds |
|---|---|---|---|
| Typical pull back in the next 15 minutes | 0.4c | 1.0c | 1.2c |
| Average gap between bid and ask | 2.6c | 4.1c | 4.3c |

The pull back is for a typical move over the last five minutes. It is clear in both months but
far smaller than the cost, and some of it is only the quote bouncing. Measured to the final
result there is neither momentum nor reversion: the price after a move is about right. For
points, betting with or against moves of 8 to 30c lost money every way it was tried.

Resting a bid against moves of 10c or more did worse. The filled ones lost about 8c, because
they fill mainly when the player's price keeps going the wrong way.

## Games where a key player sits out

Tested on 2026-12-27 on past NBA games: January to June 2026, and October to December 26, 2026.
**No strategy came out of it.** When a team is missing one of its two best scorers, the price
30 minutes before the start is about right.

Kalshi's own player markets show who sat out: the result says "Confirmed DNP", or a player who
normally has a market has none that day. A key player is one of the team's top two scorers so
far that season, with an average of 14 points or more. Games where the opponent was also
missing one are left out. "Result minus price" is how much more often the team won, or covered
the spread, than its price said.

| Missing | Games | Winner market | Spread market |
|---|---|---|---|
| Leading scorer | 132 | +4.3 points (+/-7.6) | +5.5 points (+/-8.7) |
| Either of the top two scorers | 246 | -0.2 points (+/-5.5) | -1.6 points (+/-6.3) |

- Neither backing the short-handed team nor betting against it was shown to pay after the fee,
  in either period. The +4.3 is within luck, and came mostly from this season (+7.2, against
  +0.9 before).
- Splitting by first game missed or later ones, and by favorite or underdog, showed nothing
  clear. Those groups have 36 to 68 games each.
- The team's price fell about 2.4c over the 12 hours before the start when its leading scorer
  sat out. That is not a trade: these games were picked knowing the player would miss.

Limits: the ranges are wide, so an edge of several cents could still be hiding. Before this
season fewer players had markets, so who was missing is less certain, and points were estimated
from which lines were passed.
