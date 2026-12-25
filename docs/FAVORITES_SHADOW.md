# Heavy favorites recorder

`tools/favorites_shadow.py` logs what would have happened if we had bought every game
winner favorite priced at 90c or more. It never sends an order.

It exists to answer one question: is the small edge in past games real? On 4,179 past
favorites at 90c or more, the average price was 94.2c and 95.9% won. After the spread
and the fee that is +0.6c per contract, give or take 0.6c, so it is not proven. Tennis
favorites at 95c or more looked better (+2.3c on 494), but that group was picked after
seeing the results.

## Run it

It reads public data only, so it needs no key.

```powershell
.venv\Scripts\python.exe tools\favorites_shadow.py record
.venv\Scripts\python.exe tools\favorites_shadow.py report
```

`record` runs until Ctrl+C (or `--minutes N`). It can be stopped and restarted: a game is
never checked twice, and games that came due while it was off count as missed or are left
out. Files are in `data/favorites/`.

## The rule

It was fixed before recording started. Changing it midway makes the result meaningless.

1. Look at each game once: about 30 minutes before the start, or 9 hours before the
   expected end for tennis, UFC, boxing, esports and cricket, where Kalshi gives no start.
2. Take the side whose bid-ask middle is 90c or more, if the spread is 10c or less.
3. Buy at the ask, pay the taker fee, hold to the end.

The report also shows tennis at 95c or more on its own.

## Reading the report

- **Contracts on offer**: how many could have been bought at our price, and up to 1c or
  2c above it.
- **Profit after the fee**: per contract, with a 95% range. The fee is not rounded up to
  a whole cent, which would matter for orders of a few contracts.
- **Trades needed**: about 4,500 for the main rule and 500 for tennis. Past games had
  about 55 and 9 a day, so roughly three and two months. If the range still includes
  zero by then, the edge is not proven.

## What it cannot tell you

- Whether someone else would have taken the contracts first.
- Anything about games in series that are not in the list at the top of the script.
