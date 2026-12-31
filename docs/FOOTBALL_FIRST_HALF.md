# NO on football underdogs leading the first half (practice mode)

`tools/football_first_half.py` runs the bet on live Kalshi prices without money.
**It cannot send a real order.** It answers two questions: does the profit seen in past games
hold in new ones, and how many contracts can be bought at that price?

## Where the idea comes from

Betting NO on "underdog wins by more than X" was tested on 10,595 games in 2026. It made no
profit in any sport. One small group did better: first-half margins in NFL and college football
when the underdog costs under 20c.

| Past games | Games | YES cost | Happened | NO at the ask, after the fee |
|---|---|---|---|---|
| Since Nov 25 | 62 | 8.0c | 2.4% | +3.8c (+/-2.1) |
| Before that | 59 | 7.3c | 3.7% | +1.7c (+/-3.0) |
| More college games | 96 | 7.6c | 2.7% | +2.8c (+/-3.1) |
| All | 217 | 7.6c | 2.9% | +2.8c (+/-1.7) |

It is a lead, not a result. The group was picked after looking at about 90 of them, and only 16 of
the 217 games had a losing bet. All past games are used up, so only new games can check it.

## What it does

1. **Pick.** 30 minutes before the start it looks at the game once. The game fits if the
   underdog's middle price is under 20c, with a spread of 10c or less.
2. **Bet.** It "buys" 10 NO contracts at the ask on every market "underdog leads the first half by
   more than X" with a YES bid of 1c or more and a spread of 10c or less. It writes down how many
   contracts are on offer at that price, and up to 1c and 2c more.
3. **Waiting order.** Where the best NO bid is 85c or more, it also "orders" NO at 85c until the
   first half is over. It counts as filled only when the price goes past 85c.
4. **End.** It books what Kalshi pays out.

The start is Kalshi's expected end minus three hours, as in the past tests. The rule is fixed in
`strategy/football_first_half.py`. Do not change it while recording.

## Run it

It reads public data only, so it needs no key.

```powershell
.venv\Scripts\python.exe tools\football_first_half.py run
.venv\Scripts\python.exe tools\football_first_half.py report
```

`run` goes on until Ctrl+C (or `--minutes N`). After a restart it picks up its open bets. A game
is missed if the program is off, or more than 10 minutes late, at the look 30 minutes before the
start. Files are in `data/football_first_half/`, and `log.txt` there keeps what the window said.

## How long it takes

Few games are left this season, so expect a handful. They show whether the recorder works and how
many contracts are on offer. The profit needs about 200 games, which means most of next season.

One game has about seven bets that win or lose together, so `report` counts them as a group when
it shows the +/- range.
