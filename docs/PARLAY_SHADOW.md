# Practice-only parlay pricer

`tools/parlay_shadow.py` watches live parlay (Kalshi "combo") requests, records
what we would have charged, and later compares that with the price the bettor
paid and how the parlay ended. It never sends a quote or an order.

## Run it

Needs `KALSHI_PROD_API_KEY_ID` and `KALSHI_PROD_PRIVATE_KEY_B64` in `.env`, which
the bot already uses. It always reads production, whatever `KALSHI_ENV` says,
because demo has no real bettors.

```powershell
.venv\Scripts\python.exe tools\parlay_shadow.py record
.venv\Scripts\python.exe tools\parlay_shadow.py report
.venv\Scripts\python.exe tools\parlay_shadow.py report --last-look
```

`record` runs until Ctrl+C (or `--minutes N`) and prints a status line each
minute. `report` needs no key and can run while recording. Files are in
`data/parlay_shadow/`.

It is separate from the trading bot, but the two share Kalshi's request limit.
Recording adds a few lookups a minute. `report` makes up to 2 requests a second
while it catches up, so prefer running it when the bot is idle.

## How it prices

- Our price is the product of the leg mid prices, plus a margin. The report
  tries margins of 0% to 10%.
- It only prices parlays of 2 to 8 legs, each from a different game. Legs from one
  game move together, so multiplying their prices is wrong.
- Leg prices come from the live price stream, or a lookup when the stream has
  not mentioned a market yet. They are checked again 3 seconds later.
- We win a request only when our price is below what the bettor paid in the 60
  seconds after asking. We are then paid our price, less the 3.5% x P x (1-P)
  maker fee for combos.
- `--last-look` drops wins where the legs had moved past our price by the
  recheck. A seller can do that by not confirming, but Kalshi limits accounts that
  do it often.

## What it cannot tell you

- Whether other sellers would have cut their price to beat ours.
- Whether this account is allowed to quote, or fast enough to be chosen.
- Anything about parlays nobody bought.
