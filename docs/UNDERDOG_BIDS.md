# Bids against popular favorites (practice mode)

`tools/underdog_bids.py` runs the strategy on live Kalshi prices without money.
**It cannot send a real order.** The question it answers is whether these bids would really fill.

## What it does

1. **Team records.** It keeps this season's finished games of the NBA, men's and women's
   college basketball, the NHL and the NFL, and updates them every three hours.
2. **Pick.** 30 minutes before the start it looks at the game once. The game fits if the
   favorite is above 50c and under 70c, has won 80% or more of its games as favorite (five or
   more of them), and both teams have played five or more games.
3. **Bid.** It "bids" for 10 contracts of the underdog at the middle price, rounded down, and
   writes down how many contracts already wait at that price.
4. **Start.** The bid ends at the start. A filled bet is held until Kalshi pays out.

The start is Kalshi's expected end minus three hours, as in the past tests.

## Two ways to count a fill

| Count | When |
|---|---|
| Certain | The price went below our bid. This is how the past tests and the Sunday check count |
| Probable | At our price or lower, enough was sold for everyone ahead of us and our 10 contracts |

The past tests counted only certain fills, 28% of bids. They could not see who was ahead of us,
so the real share is probably higher. `report` shows both, with the profit of each, and what the
bids that did not fill would have made. If those did much better, the bids fill mainly on the
wrong games.

People ahead of us can also take their bids back, which we do not see. That would fill us sooner
than counted.

## Run it

It reads public data only, so it needs no key.

```powershell
.venv\Scripts\python.exe tools\underdog_bids.py run
.venv\Scripts\python.exe tools\underdog_bids.py report
```

The first start loads the season and takes 10 to 20 minutes. Games that come due before their
league is loaded are not bid on. After that, `run` goes on until Ctrl+C (or `--minutes N`).
After a restart it picks up its open bids and reads the prices it missed. Files are in
`data/underdog_bids/`, and `log.txt` there keeps what the window said.

## How long it takes

In December about six games a day fitted the rule. The fill question should be clear after about
100 bids, two to three weeks. The profit needs 455 certain fills, about 1,600 games, which is a
season or longer.

The rule is fixed in `strategy/underdog_bids.py` and must stay the same as the Sunday check.
For the past results see [TEAM_RECORDS.md](TEAM_RECORDS.md#popular-favorites).

## Where it differs from the Sunday check

- It skips a game if the program was off, or more than 10 minutes late.
- The Sunday check reads the quote of one minute. This reads the live quote at the check.
- There is no bankroll and no money limit: every bid is 10 contracts, about $4.
