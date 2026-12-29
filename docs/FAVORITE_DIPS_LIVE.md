# One-contract test with real money

`tools/favorite_dips_live.py` places the 70c and 80c favorites orders for real, one
contract each. It is a separate program from the practice run (`tools/favorite_dips.py`),
with its own files, and both can run at the same time.

## What it should tell us

1. **Do our waiting orders fill when past prices say they would?** For each real order the
   program also works out, from prices alone, whether the practice method would have called
   it filled. The report compares the two on the same orders.
2. **Do the filled ones win as often as in past games?** That was 73.7% at 70c and 83.2% at
   80c since August 2026. If we mostly get the losing ones, this number drops.

The first answer needs about 50 fills by price. The second needs several hundred, so expect
weeks, not days.

## What it can cost

| Limit | Value |
|---|---|
| Size | 1 contract per order, fixed in the program |
| One order | 80c at most, plus a fee of up to 1c |
| Whole test | $25: `max_loss_dollars` in `config/favorite_dips_live.yaml` |

The $25 covers everything at once: past losses, bets held and waiting orders. A new order is
placed only if the test would stay within $25 even if every open order filled and lost.
Winnings do not raise it.

Replaying 5,942 past orders since August, a $25 cap skipped 11% of them, on days with many
games at once. $15 skipped 29% and $40 skipped 2%. The furthest the replayed test fell below
its start was $5.

## Rule

The same as the practice run: one look per game, a favorite at 90c or more with a spread of
10c or less, one order at 70c and one at 80c, left in until the game ends, held to the end.
The code that finds and picks the games is shared.

Two differences:

- It skips a game if you already hold anything in it.
- If you later buy the other side of a market where an order waits, it cancels that order.
  Kalshi would otherwise use our buy to close your position.

It never sells, and it cancels only orders that it placed itself. It does not start
green_up or high_prob.

## Before the first run

**Cash.** Kalshi keeps cash in separate parts, and an order placed by a program can use only
the cash in its own part ([Kalshi's page](https://docs.kalshi.com/getting_started/exchange_sharding)).
Basketball, tennis and baseball are in part 3. Football, hockey, soccer, fighting, esports
and cricket are in part 0. This command only reads, and shows what is in each:

```powershell
.venv\Scripts\python.exe tools\favorite_dips_live.py cash
```

To move cash, use the Exchange Indexes page in your Kalshi settings. The program never moves
money. An order without enough cash is refused and shows up in the report.

**Demo site.** This uses your demo key and no real money. It places a 1c order on each side
of one market, checks that Kalshi shows the same side and price, and cancels it:

```powershell
.venv\Scripts\python.exe tools\favorite_dips_live.py demo-check
```

## Run it

```powershell
.venv\Scripts\python.exe tools\favorite_dips_live.py run      # shows the limits, then asks for YES
.venv\Scripts\python.exe tools\favorite_dips_live.py report
.venv\Scripts\python.exe tools\favorite_dips_live.py cancel   # takes back every waiting order
```

**Closing the window does not cancel waiting orders.** They stay at Kalshi and can fill,
within the same $25. That way a restart does not spoil the test. To take them back, stop
`run` with Ctrl+C and use `cancel`. Filled bets are held to the end either way.

After a restart it picks up where it was. Games that came due while it was off are not bet on.
Files are in `data/favorite_dips_live/`. Keep them: they hold the losses that count toward
the $25.

## When something goes wrong

Look at the end of `data/favorite_dips_live/log.txt`. It keeps everything `run` shows in its
window after you type YES, and the reason it stopped:

```powershell
Get-Content data\favorite_dips_live\log.txt -Tail 40
```

| The log ends with | Meaning |
|---|---|
| `stopped with Ctrl+C` | You stopped it |
| `STOPPED: ...` | It stopped itself, for the reason shown |
| `CRASHED` and more lines | An error in the program. The last line names it |
| Anything else | The window was closed, it got stuck, or the PC went to sleep or off |

While it runs, it adds a line at least about every 15 minutes, so the last time in the file
shows when it stopped.

- **No clear answer to an order.** It is never sent twice. The program looks it up by its
  own id, and counts its money until Kalshi has answered.
- **Kalshi refuses the key, or shows a different order than we sent.** The program stops.
  Waiting orders stay at Kalshi. If phone alerts are set up, one is sent.
- **Kalshi cancels an order before the game ends.** It does this to every order in a market
  that was paused and then opened again. The order is not placed again, and the report leaves
  it out of the comparison and counts it separately.

## Not tested yet

It has run only against a stand-in for Kalshi, never against the real order system or the
demo site. `demo-check` is the first real try.
