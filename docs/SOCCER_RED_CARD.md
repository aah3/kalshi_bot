# NO on soccer ties after the underdog's red card (practice mode)

`tools/soccer_red_card.py` runs the bet on live Kalshi games without money.
**It cannot send a real order.** It answers two questions: does the profit seen in past games
hold in new ones, and how many contracts can be bought at that price?

## Where the idea comes from

Soccer ties were tested in 22,375 games from May 2025 to January 1, 2027. Prices were fair before
and during games. One small group did better: the underdog has a player sent off and the tie
costs under 20c about 5 minutes later.

| Past games | Bets | Tie cost | Ended tied | NO at the ask, after the fee |
|---|---|---|---|---|
| Before Nov 2026 | 312 | 9.4c | 5.8% | +2.3c |
| Since Nov 2026 | 114 | 8.4c | 5.3% | +2.0c |
| All | 426 | 9.1c | 5.6% | +2.2c (+/-2.2) |

It is a lead, not a result. It was found after looking at more than 300 groups, so luck can
explain it. All past games are used up, so only new games can check it.

## What it does

1. **Watch.** Every 30 seconds it reads the cards of all live soccer games from Kalshi's own data.
   Only the first red card of a game counts, up to minute 80.
2. **Wait.** It waits 5 minutes. If the card is taken back by then, nothing happens.
3. **Bet.** It fits if the team had the lower price 2 minutes before kickoff, and the tie's middle
   price is now under 20c with a spread of 5c or less. It "buys" 10 NO contracts on the tie at the
   ask and writes down how many are on offer.
4. **End.** It books what Kalshi pays out.

The rule is fixed in `strategy/soccer_red_card.py`. Do not change it while recording. In past games
the time of the card was worked out from the match clock, so the 5 minutes were only approximate.

## Run it

It reads public data only, so it needs no key.

```powershell
.venv\Scripts\python.exe tools\soccer_red_card.py run
.venv\Scripts\python.exe tools\soccer_red_card.py report
```

`run` goes on until Ctrl+C (or `--minutes N`). After a restart it picks up its open bets. A card
shown while the program was off or for more than 3 minutes unseen is counted as missed. Files are in
`data/soccer_red_card/`, and `log.txt` there keeps what the window said.

## How long it takes

November and December had about 55 such bets a month. The profit needs about 400, so 7 to 8 months
with the program always on. Some leagues have no card data on Kalshi and are never seen.
