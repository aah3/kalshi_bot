"""tools/bet_sizing.py: the bankroll arithmetic, what Kelly is allowed to know, and the limits."""

from __future__ import annotations

import math
import random
import subprocess
import sys
from pathlib import Path

import pytest

from tools import bet_sizing as bs
from tools.bet_sizing import Order, Rule, Setup, simulate

NO_FEE = dict(fee_rate=0.0)
HOUR = 3600


def order(n: int, won: bool, price: float = 0.5, **extra) -> Order:
    """Bet number n: one a day, never overlapping unless times are given."""
    t = n * bs.DAY
    return Order(**{**dict(placed=t, filled=t + HOUR, settled=t + 2 * HOUR, price=price, won=won, **NO_FEE), **extra})


def rule(text: str) -> Rule:
    return bs.parse_rules([text])[0]


def test_flat_bets_add_and_percent_bets_compound():
    orders = [order(0, True), order(1, True), order(2, False)]
    assert simulate(orders, rule("flat:10")).final == pytest.approx(110)
    r = simulate(orders, rule("percent:10"))
    assert r.final == pytest.approx(100 * 1.1 * 1.1 * 0.9)
    assert r.max_drawdown == pytest.approx(0.1)


def test_fee_is_part_of_the_cost():
    o = order(0, True, 0.7, fee_rate=0.0175)
    assert o.cost == pytest.approx(0.703675)
    assert simulate([o], rule("flat:0.703675")).final == pytest.approx(100 + 1 - 0.703675)


def test_kelly_is_the_best_growth_and_zero_without_an_edge():
    p, cost = 0.75, 0.70
    best = max((f / 1000 for f in range(999)), key=lambda f: p * math.log(1 + f * (1 - cost) / cost) + (1 - p) * math.log(1 - f))
    assert bs.kelly(p, cost) == pytest.approx(best, abs=0.001)
    assert bs.kelly(0.70, 0.70) == 0
    assert bs.kelly(0.60, 0.70) == 0


def test_learning_never_uses_a_result_before_it_is_settled():
    first = order(0, True)
    overlapping = order(0, True, filled=1.5 * HOUR, settled=5 * HOUR)
    later = order(1, True)
    setup = Setup(prior=1)
    # Nothing is settled when the first two fill, so both see a break-even win rate and bet nothing.
    assert simulate([first, overlapping], rule("kelly:1@learn"), setup).bets == 0
    assert simulate([first, overlapping, later], rule("kelly:1@learn"), setup).bets == 1


def test_changing_the_last_result_does_not_change_earlier_bets():
    rng = random.Random(3)
    wins = [rng.random() < 0.7 for _ in range(60)]
    a = simulate([order(i, w) for i, w in enumerate(wins)], rule("kelly:0.5@learn"))
    b = simulate([order(i, w) for i, w in enumerate(wins[:-1] + [not wins[-1]])], rule("kelly:0.5@learn"))
    assert a.curve[:-1] == b.curve[:-1]


def test_skipped_bets_are_still_learned_from():
    orders = [order(i, True) for i in range(5)]
    assert simulate(orders, rule("kelly:1@learn"), Setup(prior=1)).bets == 4


def test_estimates():
    seen = [False] * 100 + [True] * 200
    args = (0.5, seen, 200, 0.9, 100)
    assert bs.estimate("learn", *args) == pytest.approx(250 / 400)
    assert bs.estimate("recent", *args) == pytest.approx(250 / 300)
    assert bs.estimate("cautious", *args) < bs.estimate("learn", *args)
    assert bs.estimate("hindsight", *args) == 0.9
    assert bs.estimate("0.7", *args) == 0.7
    assert bs.estimate("learn", 0.5, [], 0, 0.9, 0) == 0.5


def test_limits_per_bet_and_on_open_bets():
    together = [order(0, False, settled=9 * HOUR) for _ in range(4)]
    assert simulate(together, rule("flat:40"), Setup(max_bet_pct=10)).final == pytest.approx(60)
    assert simulate(together, rule("flat:40"), Setup(max_bet_dollars=5)).final == pytest.approx(80)
    assert simulate(together, rule("flat:20"), Setup(max_open_pct=30)).final == pytest.approx(70)
    broke = simulate(together, rule("flat:40"))
    assert broke.final == pytest.approx(0)
    assert broke.short == 2


def test_resting_orders_hold_cash_only_when_asked():
    waiting = [order(0, True, filled=None, settled=9 * HOUR) for _ in range(9)]
    orders = waiting + [order(0, True, placed=60)]
    assert simulate(orders, rule("percent:10")).final == pytest.approx(110)
    held = simulate(orders, rule("percent:20"), Setup(resting_ties_up_cash=True))
    assert held.bets == 0 and held.final == pytest.approx(100)


def test_partial_fill_and_whole_contracts():
    o = order(0, True, available=50)
    assert simulate([o], rule("flat:20")).final == pytest.approx(100 + 5 * 0.5)          # a tenth of 50
    resting = simulate([o], rule("flat:20"), Setup(resting_ties_up_cash=True))
    assert resting.final == pytest.approx(100 + 5 * 0.5)
    assert simulate([order(0, True, 0.7)], rule("flat:2"), Setup(whole_contracts=True)).spent == pytest.approx(1.4)


def test_start_learns_from_earlier_orders_without_betting_them():
    orders = [order(i, True) for i in range(10)]
    r = simulate(orders, rule("kelly:0.5@learn"), Setup(start=9 * bs.DAY))
    assert r.bets == 1 and r.final > 100


def test_an_order_that_fills_as_it_settles_is_not_lost():
    r = simulate([order(0, True, settled=HOUR)], rule("flat:10"))
    assert r.final == pytest.approx(110)


def test_random_seasons_keep_whole_days_together():
    orders = [order(d, won, placed=d * bs.DAY + 12 * HOUR, filled=d * bs.DAY + 13 * HOUR, settled=d * bs.DAY + 14 * HOUR)
              for d in range(20) for won in (d % 2 == 0,) * 3]
    season = bs.reshuffle(orders, Setup(), random.Random(1), None)
    assert len(season) == 60
    by_day = {}
    for o in season:
        by_day.setdefault(bs.day_of(o), set()).add(o.won)
    assert len(by_day) == 20 and all(len(v) == 1 for v in by_day.values())


def test_true_win_rate_redraws_only_the_results():
    orders = [order(i, True) for i in range(2000)]
    season = bs.reshuffle(orders, Setup(start=1000 * bs.DAY), random.Random(1), 0.6)
    assert all(o.won for o in season[:1000])
    assert sum(o.won for o in season[1000:]) / 1000 == pytest.approx(0.6, abs=0.05)
    assert [o.filled for o in season] == [o.filled for o in orders]


@pytest.mark.parametrize("bad", ["kelly:0.25", "flat:1@learn", "martingale:2", "flat:0", "flat:nan", "kelly:1@70"])
def test_bad_rules_are_refused(bad):
    with pytest.raises(ValueError):
        bs.parse_rules([bad])


def test_command_line(tmp_path):
    path = tmp_path / "orders.csv"
    lines = ["placed,filled,settled,price,won,fee_rate,available"]
    lines += [f"{i * bs.DAY},{i * bs.DAY + HOUR if i % 5 else ''},{i * bs.DAY + 2 * HOUR},0.7,{int(i % 4 > 0)},," for i in range(40)]
    path.write_text("\n".join(lines))
    out = subprocess.run([sys.executable, "tools/bet_sizing.py", str(path), "--draws", "20", "--csv", str(tmp_path / "out.csv")],
                         capture_output=True, text=True, cwd=Path(__file__).parent.parent)
    assert out.returncode == 0, out.stderr
    assert "32 filled orders" in out.stdout and "kelly:0.25@learn" in out.stdout
    assert (tmp_path / "out.csv").read_text().count("\n") == 13


def test_cents_instead_of_dollars_are_refused(tmp_path):
    path = tmp_path / "orders.csv"
    path.write_text("placed,filled,settled,price,won\n0,1,2,70,1\n")
    with pytest.raises(ValueError, match="dollars"):
        bs.load(str(path))
