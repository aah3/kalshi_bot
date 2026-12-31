# NO orders on entertainment long shots (practice mode)

`tools/entertainment_longshots.py` runs the strategy on live Kalshi prices without money.
**It cannot send a real order.** The questions it answers are whether these orders would really
fill, and whether the filled ones make money.

## What it does

1. **Watch.** It follows every entertainment market (Netflix rankings, YouTube views, album sales,
   awards and so on) that opened 45 days or less before its expected end. New ones are added every hour.
2. **Look.** Every hour, on the hour, it reads their prices.
3. **Order.** The first time a YES contract has a middle price of 4c or more and under 12c, with a
   spread of 10c or less, it "orders" 10 NO contracts at the best NO bid, and writes down how many
   contracts already wait there. One order per market, ever.
4. **Wait.** The order is taken back after 24 hours. A filled bet is held until Kalshi pays out.

A market that was already a long shot before the program first looked is left out, because the rule
is about the first time. On the first start that is most of them.

## Two ways to count a fill

| Count | When |
|---|---|
| Certain | A trade went past our price, so everyone at our price was filled |
| Probable | Enough was sold at our price for everyone ahead of us and our 10 contracts |

People ahead of us can also take their orders back, which we do not see. That would fill us sooner
than counted.

`report` shows the profit of both, and what the orders that did not fill would have made. The
margins count all markets of one event as one group, because they win or lose together.

## Run it

It reads public data only, so it needs no key.

```powershell
.venv\Scripts\python.exe tools\entertainment_longshots.py run
.venv\Scripts\python.exe tools\entertainment_longshots.py report
```

The start takes a few minutes. After that, `run` goes on until Ctrl+C (or `--minutes N`). After a
restart it picks up its open orders and reads the trades it missed. New orders are only placed
while it runs. Files are in `data/entertainment_longshots/`, and `log.txt` there keeps what the
window said.

## Past results

Markets settled up to December 31, 2026, with this same rule (1,410 markets in 505 events):

| | Share | Won | Profit per contract |
|---|---|---|---|
| Price touched ours (first in line) | 46% | 92.4% | +2.7c (±2.0) |
| Price went past ours (certain) | 37% | 91.5% | +1.9c (±2.4) |
| Never touched | 54% | 98.0% | +8.8c (±1.1), had they filled |

The YES side cost 7.6c on average and won 4.5%. Orders fill more often on the wrong markets, which
takes away most of the gain. Entertainment was picked because it looked best of eight categories,
and then held up on 382 other events (+2.3c, ±2.7, certain fills).

## How long it takes

The profit needs about 850 certain fills to tell +1.9c from zero. On
December 31 the last two days had about 13 first times a day that were still long shots, so expect a
little more than that. At 37% filled, that is about five months. The fill question should be clear after
about 100 orders, one to two weeks.

There is no bankroll and no money limit: every order is 10 contracts, about $9. `report` shows how
much money a real account would have in open bets.
