# Live score recorder

`tools/live_score_shadow.py` saves Kalshi's live basketball scores and prices side
by side, and replays them through a simple win-chance rule to log practice trades.
It never sends an order.

It exists to answer one question: does the score reach us before the price moves?
On 5,196 past games, buying a team priced at least 7c too low for the score made
money only when the score was a few seconds old. By about 20 seconds the edge was gone.

## Run it

It reads public data only, so it needs no key.

```powershell
.venv\Scripts\python.exe tools\live_score_shadow.py record
.venv\Scripts\python.exe tools\live_score_shadow.py report
```

`record` runs until Ctrl+C (or `--minutes N`), looks every 2 seconds (`--every`),
and prints a status line each minute. It finds NBA, WNBA and college games by itself
and waits when none are on. Files are in `data/live_score/`. It makes about one
request a second, on top of what a running bot uses.

Prices come from the order books, because Kalshi's market list is cached for up to
15 seconds. Recordings made before December 25, 2026 used that list, so `report`
skips their prices.

## Reading the report

- **Usual delay**: from the feed's own time for the points to when we saw them.
  It includes up to 2 seconds of waiting between looks.
- **Already in price**: how much of the price move, measured a minute later, had
  happened by the time we saw the score. Near 100% means we are too late.
- **Practice trades**: one contract, once per team per game, held to the end. A
  trade counts as filled only if the price is still there on the next look. The
  result includes the taker fee.

## How it picks trades

- The win chance uses the score, the time left and the price at the scheduled
  start. The weights in `discovery/live_score_shadow.py` were fitted on games before
  August 2026.
- It buys when the chance beats the ask by 7c after the fee (`--min-edge` on `report`).
- It skips spreads over 4c, the last minute, breaks, and games where Kalshi marks
  the feed as delayed.

## What it cannot tell you

- What a larger order would have cost. The recording does save how many contracts
  were for sale at the best price.
- Anything about games whose feed has no play times. Those are recorded, but not
  traded or timed.
