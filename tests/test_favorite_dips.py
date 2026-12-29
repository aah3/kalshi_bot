"""The 70c favorites strategy: the rule, the money limits and the practice fills."""

from __future__ import annotations

import http.client
import re
from pathlib import Path

import pytest

import strategy.favorite_dips as rule
from strategy.favorite_dips import Account, Order, Settings, choose, load_settings, order_cost
from tests.test_favorites_shadow import START, market
from tools import favorite_dips as fd
from tools import favorites_shadow as fs

DAY = 24 * 3600
ONE_PCT = Settings(bet_pct=1)


def candle(at: float, ask_low: float | None = None, bid_high: float | None = None, low: float | None = None,
           high: float | None = None) -> dict:
    text = lambda v: None if v is None else str(v)
    return {"end_period_ts": int(at), "yes_ask": {"low_dollars": text(ask_low)}, "yes_bid": {"high_dollars": text(bid_high)},
            "price": {"low_dollars": text(low), "high_dollars": text(high)}}


class FakeKalshi:
    def __init__(self, *markets: dict) -> None:
        self.markets, self.candles, self.archive = list(markets), {}, {}

    def __call__(self, path: str, **params):
        if path == "/markets/candlesticks":
            assert params["end_ts"] - params["start_ts"] <= fd.WINDOW + 1
            return {"markets": [{"market_ticker": t, "candlesticks": [
                c for c in self.candles.get(t, []) if params["start_ts"] <= c["end_period_ts"] <= params["end_ts"]]}
                for t in params["market_tickers"].split(",")]}
        if path.startswith("/historical/markets/"):
            return {"market": self.archive[path.rsplit("/", 1)[1]]}
        if "series_ticker" in params:
            return {"markets": [m for m in self.markets if fs.series_of(m["ticker"]) == params["series_ticker"]]}
        if "event_ticker" in params:
            return {"markets": [m for m in self.markets if m["event_ticker"] == params["event_ticker"]]}
        return {"markets": [m for m in self.markets if m["ticker"] in params["tickers"].split(",")]}

    def settle(self, i: int, yes_paid: float, close: str = "2026-12-26T23:00:00Z") -> None:
        self.markets[i].update(status="finalized", settlement_value_dollars=str(yes_paid), close_time=close)


class Run:
    """A trader on a fake clock, one step per call."""

    def __init__(self, folder: Path, *markets: dict, settings: Settings = ONE_PCT) -> None:
        self.folder, self.settings, self.kalshi, self.now = folder, settings, FakeKalshi(*markets), START - 60
        self.restart()

    def restart(self) -> None:
        self.trader = fd.Trader(self.folder, self.settings, self.kalshi, lambda: self.now)
        self.trader.list_games()

    def step(self, at: float) -> Account:
        self.now = at
        self.trader.follow_orders()
        self.trader.check_due()
        return self.trader.account

    def report(self) -> str:
        return fd.format_report(self.folder, self.settings)


@pytest.fixture
def one_game(tmp_path) -> Run:
    run = Run(tmp_path, market("KXNBAGAME-X-A", 0.92, 0.93), market("KXNBAGAME-X-B", 0.07, 0.08))
    run.step(START + 5)
    return run


# ── Rule and money limits ────────────────────────────────────────────────────

def test_one_bet_per_game_prefers_the_team_to_win():
    no = {"ticker": "B", "side": "no", "middle": 0.97}
    assert choose([no, {"ticker": "A", "side": "yes", "middle": 0.91}])["ticker"] == "A"
    assert choose([{"ticker": "C", "side": "no", "middle": 0.92}, no])["ticker"] == "B"
    assert choose([]) is None


def test_order_is_one_percent_of_the_bankroll_with_its_fee():
    assert Account(ONE_PCT).size(START) == (14, "")
    assert order_cost(14, 70) == 14 * 70 + 6 <= 1000
    # $100 buys one contract: 70c plus a 1c fee. $70 is not enough for the fee.
    assert Account(Settings(bankroll_dollars=100, bet_pct=1)).size(START) == (1, "")
    assert Account(Settings(bankroll_dollars=70, bet_pct=1)).size(START) == (0, "bankroll too small")


def test_money_cap_counts_waiting_orders_and_open_bets():
    account = Account(ONE_PCT)
    while (sized := account.size(START))[0]:
        n = len(account.open)
        account.open[str(n)] = Order(str(n), str(n), "yes", 0.92, sized[0], START, filled=START if n % 2 else None)
    assert sized == (0, "money cap")
    assert len(account.open) == 25 and account.committed_cents <= 25_000
    account.close("0", 1.0, START)      # never filled, so it only frees its money
    assert account.bankroll_cents == 100_000 and account.size(START) == (14, "")


def test_daily_loss_limit_resets_the_next_trading_day():
    account = Account(ONE_PCT, booked=[(START, -4999)])
    assert not account.daily_loss_reached(START)
    account.booked.append((START, -1))
    assert account.size(START) == (0, "daily loss limit")
    assert account.size(START + DAY)[0] == 13     # 1% of $950


@pytest.mark.parametrize("text", ["bet_pct: 0", "bet_pct: yes", "daily_loss_pct: 101", "bet_pct: 30", "bet_pct: 13", "bet_size: 1", "- 1",
                                  "bankroll_dollars: .nan"])
def test_bad_settings_are_refused(tmp_path, text):
    (tmp_path / "s.yaml").write_text(text)
    with pytest.raises(ValueError):
        load_settings(tmp_path / "s.yaml")


def test_shipped_settings():
    assert load_settings(fd.SETTINGS_FILE) == Settings() == Settings(1000, 0.5, 25, 5, 95, 2, 0.5)


def test_80c_account_buys_fewer_contracts():
    assert Account(ONE_PCT, 80).size(START) == (12, "")
    assert order_cost(12, 80) == 12 * 80 + 4


# ── Bigger and smaller bets ──────────────────────────────────────────────────

@pytest.mark.parametrize("ticker, bid, ask, contracts", [
    ("KXNBAGAME-X-A", 0.94, 0.95, 7),       # middle 94.5c: a normal bet
    ("KXNBAGAME-X-A", 0.94, 0.96, 14),      # exactly 95c
    ("KXATPMATCH-X-A", 0.92, 0.93, 3),
    ("KXATPMATCH-X-A", 0.96, 0.97, 7),      # both rules: 2 x 0.5
])
def test_bet_size_by_game(tmp_path, ticker, bid, ask, contracts):
    run = Run(tmp_path, market(ticker, bid, ask), settings=Settings())
    order = run.trader._decide(run.kalshi.markets)["order"]
    assert (order["contracts"], order["base"]) == (contracts, 7)


def test_report_compares_with_the_same_bet_on_every_game(tmp_path):
    old = {"ticker": "KXNBAGAME-OLD-A", "event": "KXNBAGAME-OLD", "side": "yes", "start": 0.97, "contracts": 14,
           "placed": START - DAY, "filled": None, "price": 70}
    fs.append_line(tmp_path / "checks.jsonl", {"event": "KXNBAGAME-OLD", "at": START - DAY, "order": old})
    run = Run(tmp_path, market("KXNBAGAME-OLD-A", 0.97, 0.98), market("KXNBAGAME-X-A", 0.96, 0.97),
              market("KXNBAGAME-Y-A", 0.92, 0.93), settings=Settings())
    assert "Bet sizes" not in run.report()
    run.step(START + 5)
    for i, ticker in enumerate(("KXNBAGAME-OLD-A", "KXNBAGAME-X-A", "KXNBAGAME-Y-A")):
        run.kalshi.candles[ticker] = [candle(START + 600, low=0.60)]
        run.kalshi.settle(i, float(i < 2))
    run.restart()
    account = run.step(START + 4 * 3600)
    # The older order keeps its size and counts in the bankroll, not in the comparison.
    assert sorted(p for _, p in account.booked) == [-493, 414, 414]
    text = run.report()
    assert "2 finished bets since they differ" in text
    assert "Our sizes: profit -$0.79 on $14.79 spent (-5.3%)" in text
    assert "Same size on all: profit -$2.86 on $9.86 spent (-29.0%)" in text
    assert "Started at 95c or more: 1 finished, 1 won, profit $2.07" in text
    assert "Tennis: 0 finished, 0 won, nothing to compare yet" in text


# ── Practice fills ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("side, prices, expected", [
    ("yes", dict(ask_low=0.69), 69),
    ("yes", dict(ask_low=0.75, low=0.68), 68),
    ("yes", dict(ask_low=0.0), 100),                    # nobody selling
    ("yes", dict(), 100),
    ("no", dict(bid_high=0.31), 69),
    ("no", dict(bid_high=0.20, high=0.33), 67),
    ("no", dict(bid_high=1.0), 100),
])
def test_lowest_price(side, prices, expected):
    assert fd.lowest_price(candle(0, **prices), side) == expected


def test_order_fills_only_below_70c_and_after_it_was_placed(one_game):
    order = one_game.trader.account.open["KXNBAGAME-X-A"]
    assert (order.side, order.contracts, order.placed) == ("yes", 14, START + 5)
    candles = one_game.kalshi.candles["KXNBAGAME-X-A"] = [candle(START + 60, ask_low=0.50), candle(START + 120, ask_low=0.70)]
    one_game.step(START + 180)
    assert order.filled is None
    candles.append(candle(START + 180, ask_low=0.69))       # Kalshi was late with this minute
    one_game.step(START + 240)
    assert order.filled == START + 180


def test_winner_and_loser_profit(tmp_path):
    run = Run(tmp_path, market("KXNBAGAME-X-A", 0.92, 0.93), market("KXNBAGAME-Y-A", 0.92, 0.93),
              market("KXNBAGAME-Z-A", 0.92, 0.93))
    run.step(START + 5)
    run.kalshi.candles["KXNBAGAME-X-A"] = [candle(START + 600, low=0.60)]
    run.kalshi.settle(0, 1.0)
    run.kalshi.settle(1, 0.0)       # lost with no dip seen: a loser always fills
    run.kalshi.settle(2, 1.0)       # won without a dip: never filled
    account = run.step(START + 4 * 3600)
    assert not account.open
    assert sorted(p for _, p in account.booked) == [-986, 414]
    text = run.report()
    assert "filled: 2   never filled: 1" in text and "finished: 2   won: 1" in text
    assert "$1,000.00 -> $994.28" in text


def test_no_side_and_split_payout(tmp_path):
    run = Run(tmp_path, market("KXEPLGAME-X-A", 0.80, 0.82), market("KXEPLGAME-X-TIE", 0.12, 0.13),
              market("KXEPLGAME-X-B", 0.05, 0.07))
    run.step(START + 5)
    run.kalshi.candles["KXEPLGAME-X-B"] = [candle(START + 600, bid_high=0.35)]
    run.kalshi.settle(2, 0.4)
    assert run.step(START + 4 * 3600).booked[0][1] == 14 * 60 - 986


def test_restart_keeps_orders_and_finds_a_dip_from_while_it_was_off(one_game):
    dip = START + 7 * 3600
    one_game.kalshi.candles["KXNBAGAME-X-A"] = [candle(dip, ask_low=0.65)]
    one_game.restart()
    assert not one_game.trader.waiting
    account = one_game.step(START + 9 * 3600)
    assert account.open["KXNBAGAME-X-A"].filled == dip
    one_game.kalshi.settle(0, 1.0)
    one_game.step(START + 10 * 3600)
    one_game.restart()
    assert one_game.trader.account.bankroll_cents == 100_414 and not one_game.trader.account.open


def test_daily_loss_cancels_waiting_orders_but_keeps_bets(tmp_path):
    games = [market(f"KXNBAGAME-{c}-A", 0.92, 0.93) for c in "XYZ"]
    late = market("KXNBAGAME-L-A", 0.92, 0.93, end="2026-12-27T03:30:00Z")
    run = Run(tmp_path, *games, late, settings=Settings(bet_pct=1, daily_loss_pct=0.9))
    run.step(START + 5)
    run.kalshi.candles["KXNBAGAME-Y-A"] = [candle(START + 600, ask_low=0.60)]
    run.kalshi.settle(0, 0.0)
    account = run.step(START + 4 * 3600 + 5)
    assert list(account.open) == ["KXNBAGAME-Y-A"]
    text = run.report()
    assert "canceled, daily loss limit: 1" in text and "skipped, daily loss limit: 1" in text


def test_80c_order_fills_on_a_smaller_dip_and_keeps_its_own_record(tmp_path):
    kalshi, now = FakeKalshi(market("KXNBAGAME-X-A", 0.92, 0.93)), [START + 5]
    kalshi.candles["KXNBAGAME-X-A"] = [candle(START + 600, ask_low=0.75)]
    accounts = {}
    for price in (70, 80):
        (tmp_path / str(price)).mkdir()
        trader = fd.Trader(tmp_path / str(price), ONE_PCT, kalshi, lambda: now[0], price)
        now[0] = START - 60
        trader.list_games()
        now[0] = START + 5
        trader.check_due()
        now[0] = START + 900
        trader.follow_orders()
        accounts[price] = fd.load_account(tmp_path / str(price), ONE_PCT, price)     # as after a restart
    assert accounts[70].open["KXNBAGAME-X-A"].filled is None
    order = accounts[80].open["KXNBAGAME-X-A"]
    assert (order.price, order.contracts, order.filled) == (80, 12, START + 600)
    assert accounts[80].close(order.ticker, 1.0, START) == 12 * 20 - 4
    assert fd.format_report(tmp_path / "80", ONE_PCT, 80).startswith("Orders at 80c")


def test_records_from_before_the_80c_order_still_load(tmp_path):
    old = {"ticker": "T", "event": "E", "side": "yes", "start": 0.92, "contracts": 14, "placed": START, "filled": None}
    fs.append_line(tmp_path / "checks.jsonl", {"event": "E", "at": START, "order": old})
    assert fd.load_account(tmp_path, ONE_PCT).committed_cents == 986


def test_archived_market_without_prices_is_not_called_unfilled(one_game):
    old = one_game.kalshi.markets.pop(0)
    one_game.kalshi.archive[old["ticker"]] = {**old, "status": "finalized", "settlement_value_dollars": "1.0",
                                              "close_time": "2026-12-26T23:00:00Z"}
    one_game.step(START + 90 * DAY)
    assert "canceled, prices no longer available: 1" in one_game.report()


def test_an_answer_cut_short_does_not_end_the_program():
    def step():
        raise http.client.IncompleteRead(b"half")
    assert fd.attempt(step) is False


def test_strategy_cannot_send_an_order():
    for module in (rule, fd):
        source = Path(module.__file__).read_text(encoding="utf-8")
        assert not re.search(r"portfolio/|method\s*=|data\s*=\s*json|Credential|import urllib.request|execution\.|trading\.(?!d)", source)
