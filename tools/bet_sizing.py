"""
tools/bet_sizing.py — replay past orders under different bet sizing rules (places nothing)

Question it answers: with the same bets, how much would each sizing rule have made,
and how deep would it have fallen on the way?

Input is a CSV with one row per order, made from any strategy's backtest:

  placed, filled, settled   times in unix seconds; leave filled empty if it never filled
  price                     dollars paid per contract, 0.70 for 70c
  won                       1 or 0
  fee_rate                  optional, 0.0175 for resting orders (default) or 0.07
  available                 optional, contracts that could have been bought at this price

Rules are written kind:amount, with @win-rate for Kelly. Commas try every value:

  flat:1                    always spend $1
  percent:1,2,5             always spend that percent of the bankroll
  kelly:0.25,0.5@learn      a quarter or half of the Kelly bet

Where Kelly gets its win rate:

  @learn       from bets already settled at that point, pulled toward break-even
  @cautious    the same, minus one standard error
  @recent      like learn, from the last 200 settled bets only
  @0.75        a fixed number
  @hindsight   the win rate of the whole file. Cheating, shown only as an upper reference.

  python tools/bet_sizing.py orders.csv
  python tools/bet_sizing.py orders.csv --rules flat:1 kelly:0.1,0.25@learn,cautious --max-bet-pct 5
  python tools/bet_sizing.py orders.csv --true-win-rate 0.704     # what if there is no edge?

See docs/BET_SIZING.md.
"""

from __future__ import annotations

import argparse
import csv
import math
import random
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, replace
from datetime import datetime, timezone

MAKER_FEE_RATE = 0.0175
DAY = 86400
# Sports days run past midnight UTC, so a day starts at 10:00 UTC (early morning US Eastern).
DAY_START = 10 * 3600
RECENT = 200
DEFAULT_RULES = [
    "flat:1", "percent:1,2,5", "kelly:0.1,0.25,0.5,1@learn", "kelly:0.25,0.5@cautious", "kelly:0.25,1@hindsight",
]
ESTIMATES = ("learn", "cautious", "recent", "hindsight")


@dataclass(frozen=True)
class Order:
    placed: float
    filled: float | None
    settled: float
    price: float
    won: bool
    fee_rate: float = MAKER_FEE_RATE
    available: float | None = None

    @property
    def cost(self) -> float:
        """Dollars per contract, fee included. This is also the break-even win rate."""
        return self.price + self.fee_rate * self.price * (1 - self.price)


@dataclass(frozen=True)
class Rule:
    kind: str
    amount: float
    win_rate: str = ""

    def __str__(self) -> str:
        return f"{self.kind}:{self.amount:g}" + (f"@{self.win_rate}" if self.win_rate else "")


@dataclass(frozen=True)
class Setup:
    """Everything that is not the rule itself."""

    bankroll: float = 100.0
    max_bet_pct: float = 100.0        # of the bankroll, per bet
    max_bet_dollars: float = math.inf
    max_open_pct: float = 100.0       # of the bankroll, in all open bets together
    share: float = 0.1                # part of the available contracts we would have got
    prior: float = 100.0              # break-even bets that "learn" starts from
    whole_contracts: bool = False
    resting_ties_up_cash: bool = False
    start: float = -math.inf          # earlier orders are only learned from


@dataclass
class Result:
    final: float
    max_drawdown: float               # worst fall from a peak, 0 to 1
    bets: int
    spent: float
    biggest: float
    short: int                        # orders cut or skipped for lack of cash or the open limit
    curve: list[tuple[float, float]]


def parse_rules(texts: list[str]) -> list[Rule]:
    rules = []
    for text in texts:
        kind, _, rest = text.partition(":")
        amounts, _, rates = rest.partition("@")
        if kind not in ("flat", "percent", "kelly"):
            raise ValueError(f"unknown rule {text!r}: use flat, percent or kelly")
        if kind == "kelly" and not rates:
            raise ValueError(f"{text!r} needs a win rate, for example kelly:0.25@learn")
        if kind != "kelly" and rates:
            raise ValueError(f"{text!r}: only kelly takes a win rate")
        for rate in rates.split(","):
            if kind == "kelly" and rate not in ESTIMATES and not 0 < float(rate) < 1:
                raise ValueError(f"win rate {rate!r} must be between 0 and 1")
            for amount in amounts.split(","):
                if not 0 < float(amount) < math.inf:
                    raise ValueError(f"amount in {text!r} must be above 0")
                rules.append(Rule(kind, float(amount), rate))
    return rules


def load(path: str) -> list[Order]:
    orders = []
    with open(path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            order = Order(
                placed=float(row["placed"]),
                filled=float(row["filled"]) if row["filled"] else None,
                settled=float(row["settled"]),
                price=float(row["price"]),
                won=row["won"] == "1",
                fee_rate=float(row.get("fee_rate") or MAKER_FEE_RATE),
                available=float(row["available"]) if row.get("available") else None,
            )
            if not 0 < order.price < 1:
                raise ValueError(f"price {order.price} must be in dollars, between 0 and 1")
            if not order.placed <= (order.filled or order.placed) <= order.settled:
                raise ValueError(f"times out of order: {row}")
            orders.append(order)
    if not any(o.filled for o in orders):
        raise ValueError(f"no filled orders in {path}")
    return orders


def kelly(win_rate: float, cost: float) -> float:
    """Share of the bankroll to spend on a contract that costs `cost` and pays $1."""
    return max(0.0, (win_rate - cost) / (1 - cost))


def estimate(kind: str, cost: float, seen: list[bool], wins: int, hindsight: float, prior: float) -> float:
    if kind == "hindsight":
        return hindsight
    if kind not in ESTIMATES:
        return float(kind)
    n = len(seen)
    if kind == "recent":
        n, wins = min(n, RECENT), sum(seen[-RECENT:])
    if n + prior == 0:
        return cost
    rate = (wins + prior * cost) / (n + prior)
    if kind == "cautious":
        rate -= math.sqrt(max(rate * (1 - rate), 0.0) / (n + prior))
    return rate


def timeline(orders: list[Order], resting: bool) -> list[tuple[float, int, int]]:
    """(time, step, order index). At the same moment: settle, then place, then fill."""
    events = []
    for i, o in enumerate(orders):
        if o.filled is not None:
            events += [(o.filled, 2, i), (o.settled, 3 if o.settled == o.filled else 0, i)]
        elif resting:
            events.append((o.settled, 0, i))
        if resting:
            events.append((o.placed, 1, i))
    return sorted(events)


def simulate(orders: list[Order], rule: Rule, setup: Setup = Setup()) -> Result:
    resting = setup.resting_ties_up_cash
    filled = [o for o in orders if o.filled is not None]
    hindsight = sum(o.won for o in filled) / len(filled) if filled else 0.0
    cash, reserved, open_cost = setup.bankroll, 0.0, 0.0
    held: dict[int, float] = {}        # contracts per order, resting or bought
    seen: list[bool] = []
    wins = bets = short = 0
    peak, drawdown, spent, biggest = setup.bankroll, 0.0, 0.0, 0.0
    curve = []

    def size(o: Order) -> float:
        nonlocal short
        equity = cash + reserved + open_cost
        if rule.kind == "flat":
            want = rule.amount
        elif rule.kind == "percent":
            want = equity * rule.amount / 100
        else:
            rate = estimate(rule.win_rate, o.cost, seen, wins, hindsight, setup.prior)
            want = equity * rule.amount * kelly(rate, o.cost)
        want = min(want, equity * setup.max_bet_pct / 100, setup.max_bet_dollars)
        room = max(0.0, min(cash, equity * setup.max_open_pct / 100 - reserved - open_cost))
        if want > room + 1e-9:
            short += 1
            want = room
        contracts = want / o.cost
        return math.floor(contracts + 1e-9) if setup.whole_contracts else contracts

    for when, step, i in timeline(orders, resting):
        o = orders[i]
        active = o.placed >= setup.start
        if step == 1 and active:
            held[i] = size(o)
            cash -= held[i] * o.cost
            reserved += held[i] * o.cost
        elif step == 2 and active:
            if resting:
                asked = held[i]
                cash += asked * o.cost
                reserved -= asked * o.cost
            else:
                asked = size(o)
            got = asked if o.available is None else min(asked, setup.share * o.available)
            if setup.whole_contracts:
                got = math.floor(got + 1e-9)
            held[i] = got
            paid = got * o.cost
            cash -= paid
            open_cost += paid
            spent += paid
            biggest = max(biggest, paid)
            bets += got > 0
        elif step in (0, 3):
            contracts = held.pop(i, 0.0)
            if o.filled is None:
                cash += contracts * o.cost
                reserved -= contracts * o.cost
                continue
            seen.append(o.won)
            wins += o.won
            if active:
                open_cost -= contracts * o.cost
                cash += contracts * o.won
                equity = cash + reserved + open_cost
                peak = max(peak, equity)
                drawdown = max(drawdown, 1 - equity / peak)
                curve.append((when, equity))
    return Result(cash + reserved + open_cost, drawdown, bets, spent, biggest, short, curve)


def day_of(o: Order) -> int:
    return int((o.settled - DAY_START) // DAY)


def reshuffle(orders: list[Order], setup: Setup, rng: random.Random, true_win_rate: float | None) -> list[Order]:
    """Another season like this one: whole days drawn at random, so games that overlapped still do.

    With a true win rate, the calendar stays as it was and only the results are drawn again.
    """
    if true_win_rate is not None:
        return [replace(o, won=rng.random() < true_win_rate) if o.filled is not None and o.placed >= setup.start else o
                for o in orders]
    out = [o for o in orders if o.placed < setup.start]
    days = defaultdict(list)
    for o in orders:
        if o.placed >= setup.start:
            days[day_of(o)].append(o)
    names = sorted(days)
    for slot in names:
        drawn = rng.choice(names)
        shift = (slot - drawn) * DAY
        out += [replace(o, placed=max(o.placed + shift, setup.start), settled=o.settled + shift,
                        filled=None if o.filled is None else o.filled + shift) for o in days[drawn]]
    return out


def _draw(job: tuple) -> list[tuple[float, float]]:
    orders, rules, setup, seed, true_win_rate = job
    season = reshuffle(orders, setup, random.Random(seed), true_win_rate)
    return [(r.final, r.max_drawdown) for r in (simulate(season, rule, setup) for rule in rules)]


def draws(orders: list[Order], rules: list[Rule], setup: Setup, count: int, true_win_rate: float | None = None,
          seed: int = 1) -> list[list[tuple[float, float]]]:
    """Per rule, (final bankroll, worst fall) in `count` random seasons. Every rule sees the same seasons."""
    if not setup.resting_ties_up_cash:
        orders = [o for o in orders if o.filled is not None]
    jobs = [(orders, rules, setup, f"{seed}-{n}", true_win_rate) for n in range(count)]
    with ProcessPoolExecutor() as pool:
        return [list(x) for x in zip(*pool.map(_draw, jobs, chunksize=max(1, count // 40)))]


def quantile(values: list[float], q: float) -> float:
    return sorted(values)[round(q * (len(values) - 1))]


def table(orders: list[Order], rules: list[Rule], setup: Setup, count: int, true_win_rate: float | None = None) -> list[dict]:
    random_seasons = draws(orders, rules, setup, count, true_win_rate) if count else [[] for _ in rules]
    rows = []
    for rule, seasons in zip(rules, random_seasons):
        r = simulate(orders, rule, setup)
        row = {"rule": str(rule), "final": r.final, "worst_fall_pct": 100 * r.max_drawdown, "bets": r.bets,
               "biggest_bet": r.biggest, "profit_per_dollar_bet": (r.final - setup.bankroll) / r.spent if r.spent else 0.0,
               "short_of_cash": r.short}
        if seasons:
            finals = [f for f, _ in seasons]
            row.update(median=quantile(finals, .5), bad_season=quantile(finals, .05), good_season=quantile(finals, .95),
                       chance_of_loss_pct=100 * sum(f < setup.bankroll for f in finals) / count,
                       chance_of_halving_pct=100 * sum(d >= .5 for _, d in seasons) / count)
        rows.append(row)
    return rows


def show(rows: list[dict]) -> str:
    money = lambda x: f"${x:,.0f}" if x >= 1000 else f"${x:,.2f}"
    lines = [f"{'rule':24s}{'ended with':>12s}{'worst fall':>12s}{'bets':>6s}{'biggest':>10s}{'per $ bet':>11s}{'short':>7s}"
             + (f"{'median':>12s}{'bad season':>12s}{'lost money':>12s}{'fell 50%+':>11s}" if "median" in rows[0] else "")]
    for r in rows:
        line = (f"{r['rule']:24s}{money(r['final']):>12s}{r['worst_fall_pct']:>11.0f}%{r['bets']:>6d}{money(r['biggest_bet']):>10s}"
                f"{100 * r['profit_per_dollar_bet']:>+10.1f}%{r['short_of_cash']:>7d}")
        if "median" in r:
            line += (f"{money(r['median']):>12s}{money(r['bad_season']):>12s}{r['chance_of_loss_pct']:>11.0f}%"
                     f"{r['chance_of_halving_pct']:>10.0f}%")
        lines.append(line)
    return "\n".join(lines)


def main() -> None:
    p = argparse.ArgumentParser(description="Replay past orders under different bet sizing rules. Places nothing.")
    p.add_argument("orders", help="CSV of past orders, see the top of this file")
    p.add_argument("--rules", nargs="+", default=DEFAULT_RULES, help="for example flat:1 kelly:0.1,0.25@learn")
    p.add_argument("--bankroll", type=float, default=100.0)
    p.add_argument("--start", help="first day to bet, YYYY-MM-DD; earlier orders are only learned from")
    p.add_argument("--max-bet-pct", type=float, default=100.0, help="most of the bankroll in one bet")
    p.add_argument("--max-bet-dollars", type=float, default=math.inf)
    p.add_argument("--max-open-pct", type=float, default=100.0, help="most of the bankroll in open bets")
    p.add_argument("--share", type=float, default=0.1, help="part of the available contracts we would get")
    p.add_argument("--prior", type=float, default=100.0, help="break-even bets that learning starts from")
    p.add_argument("--whole-contracts", action="store_true")
    p.add_argument("--resting-ties-up-cash", action="store_true", help="waiting orders hold their cost until filled or over")
    p.add_argument("--true-win-rate", type=float, help="draw the random seasons with this win rate instead")
    p.add_argument("--draws", type=int, default=1000, help="random seasons per rule, 0 to skip")
    p.add_argument("--csv", help="also write the table to this file")
    a = p.parse_args()
    try:
        orders, rules = load(a.orders), parse_rules(a.rules)
    except (OSError, ValueError, KeyError) as exc:
        p.error(str(exc))
    start = datetime.strptime(a.start, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp() if a.start else -math.inf
    setup = Setup(a.bankroll, a.max_bet_pct, a.max_bet_dollars, a.max_open_pct, a.share, a.prior,
                  a.whole_contracts, a.resting_ties_up_cash, start)
    used = [o for o in orders if o.filled is not None and o.placed >= start]
    if not used:
        p.error("no filled orders on or after --start")
    print(f"{len(used)} filled orders, won {100 * sum(o.won for o in used) / len(used):.1f}%, "
          f"break-even {100 * sum(o.cost for o in used) / len(used):.1f}%, bankroll ${a.bankroll:,.0f}")
    if a.draws and a.true_win_rate is not None:
        print(f"Random seasons are drawn with a true win rate of {100 * a.true_win_rate:.1f}%")
    rows = table(orders, rules, setup, a.draws, a.true_win_rate)
    print(show(rows))
    if a.csv:
        with open(a.csv, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, rows[0].keys())
            w.writeheader()
            w.writerows(rows)


if __name__ == "__main__":
    main()
