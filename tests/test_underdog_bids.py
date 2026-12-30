"""Bids against popular favorites: the rule, the two ways of counting a fill, and restarts."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

import strategy.underdog_bids as rule
from strategy.underdog_bids import bid_price, choose
from tests.test_favorites_shadow import START, market
from tools import underdog_bids as ub
from tools.team_records import Record

EVENT = "KXNBAGAME-26DEC26AAABBB"      # AAA visits BBB
CHECK, TIP_OFF = START, START + 1800


def record(wins: int, losses: int, others: int = 0) -> Record:
    favorite = [True] * wins + [False] * losses
    return Record(results=favorite + [False] * others, as_favorite=favorite)


# ── Rule ─────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("quote, favorite, underdog, fits", [
    ((60, 62), record(4, 1), record(0, 5), True),
    ((69, 70), record(4, 1), record(0, 5), True),
    ((69, 71), record(4, 1), record(0, 5), False),      # exactly 70c
    ((49, 51), record(4, 1), record(0, 5), False),      # no favorite
    ((55, 66), record(4, 1), record(0, 5), False),      # spread over 10c
    ((60, 62), record(7, 2), record(0, 5), False),      # 78%
    ((60, 62), record(4, 0, 3), record(0, 5), False),   # favorite only 4 times
    ((60, 62), record(4, 1), record(0, 4), False),
])
def test_which_games_fit(quote, favorite, underdog, fits):
    records = {"Home": favorite, "Away": underdog}
    assert choose("Home", "Away", quote, records) == (("Home", "Away") if fits else None)


def test_visiting_favorite_and_unknown_team():
    assert choose("Home", "Away", (38, 40), {"Home": record(0, 5), "Away": record(5, 0)}) == ("Away", "Home")
    assert choose("Home", "Away", (60, 62), {"Home": record(5, 0)}) is None


@pytest.mark.parametrize("quote, price", [((38, 40), 39), ((38, 39), 38), ((38.5, 39.1), 38.5), ((35, 40), 37), ((0, 5), None)])
def test_bid_is_the_middle_rounded_down_but_not_below_the_best_bid(quote, price):
    assert bid_price(quote) == price


# ── Following a bid ──────────────────────────────────────────────────────────

class FakeKalshi:
    def __init__(self) -> None:
        self.markets = [market(f"{EVENT}-BBB", 0.60, 0.62, yes_sub_title="Home"),
                        market(f"{EVENT}-AAA", 0.38, 0.39, yes_sub_title="Away")]
        self.candles: list[dict] = []
        self.trades: list[dict] = []
        self.archive: dict[str, dict] = {}

    def __call__(self, path: str, **params):
        if path.endswith("/orderbook"):
            return {"orderbook_fp": {"yes_dollars": [["0.3700", "500"], ["0.3800", "100.5"]], "no_dollars": []}}
        if path == "/markets/candlesticks":
            return {"markets": [{"market_ticker": params["market_tickers"], "candlesticks": self.candles}]}
        if path == "/markets/trades":
            i = int(params.get("cursor") or 0)      # one trade per page
            return {"trades": self.trades[i : i + 1], "cursor": str(i + 1) if i + 1 < len(self.trades) else ""}
        if path.startswith("/historical/markets/"):
            return {"market": self.archive[path.rsplit("/", 1)[1]]}
        if "series_ticker" in params:
            return {"markets": self.markets if params["series_ticker"] == "KXNBAGAME" else []}
        if "event_ticker" in params:
            return {"markets": self.markets}
        return {"markets": [m for m in self.markets if m["ticker"] in params["tickers"].split(",")]}

    def sell(self, count: float, price: float, taker: str = "no") -> None:
        self.trades.append({"count_fp": str(count), "yes_price_dollars": str(price), "taker_side": taker})


def candle(at: float, low: float) -> dict:
    return {"end_period_ts": int(at), "yes_ask": {"low_dollars": "0.39"}, "price": {"low_dollars": str(low)}}


class Run:
    def __init__(self, folder: Path) -> None:
        self.folder, self.kalshi, self.now = folder, FakeKalshi(), CHECK - 60
        with (folder / "NBA.jsonl").open("w") as fh:
            for day in range(1, 6):     # Home won five as favorite, and Away lost five as underdog
                fh.write(json.dumps({"event": f"E{day}", "day": f"2026-12-0{day}", "home": "Home", "away": "Away",
                                     "home_won": True, "bid": 60, "ask": 62}) + "\n")
        self.restart()

    def restart(self) -> None:
        self.bidder = ub.Bidder(self.folder, self.kalshi, lambda: self.now)
        self.bidder.records_at["NBA"] = self.now
        self.bidder.list_games()

    def step(self, at: float) -> None:
        self.now = at
        self.bidder.follow_bids()
        self.bidder.check_due()

    def end(self, paid: float) -> None:
        self.kalshi.markets[1].update(status="finalized", settlement_value_dollars=str(paid))


@pytest.fixture
def run(tmp_path, monkeypatch) -> Run:
    monkeypatch.setattr(ub, "practice_dir", lambda: tmp_path)
    run = Run(tmp_path)
    run.step(CHECK + 5)
    return run


def test_bid_is_placed_half_an_hour_before_the_start(run):
    bid = run.bidder.open[f"{EVENT}-AAA"]
    assert (bid["underdog"], bid["favorite"], bid["price"], bid["ahead"]) == ("Away", "Home", 38, 100.5)
    assert (bid["placed"], bid["start"]) == (CHECK + 5, TIP_OFF)


def fill(run: Run) -> dict:
    run.step(TIP_OFF + 60)
    assert not run.bidder.fills     # Kalshi may still be late with the last trades
    run.step(TIP_OFF + 121)
    return run.bidder.fills[f"{EVENT}-AAA"]


def test_price_below_our_bid_is_a_certain_fill(run):
    run.kalshi.candles = [candle(CHECK + 60, 0.30), candle(CHECK + 120, 0.37)]
    assert fill(run)["below"] is True


def test_minute_of_the_bid_and_minutes_after_the_start_do_not_count(run):
    run.kalshi.candles = [candle(CHECK + 60, 0.30), candle(CHECK + 120, 0.38), candle(TIP_OFF + 60, 0.20)]
    line = fill(run)
    assert (line["below"], line["reached"]) == (False, False)


@pytest.mark.parametrize("last, reached", [(10.5, True), (10.4, False)])
def test_our_turn_comes_after_everyone_ahead(run, last, reached):
    run.kalshi.sell(100, 0.38)
    run.kalshi.sell(500, 0.38, taker="yes")     # a buyer at 38c takes nothing from the bids
    run.kalshi.sell(500, 0.39)                  # a better bid was hit, not ours
    run.kalshi.sell(last, 0.38)
    line = fill(run)
    assert (line["below"], line["reached"], line["sold"]) == (False, reached, 100 + last)


def test_result_and_report_after_a_restart(run):
    run.kalshi.candles = [candle(CHECK + 120, 0.37)]
    run.restart()
    run.end(1.0)
    run.step(TIP_OFF + 3 * 3600)        # the program was off at the start
    assert not run.bidder.open
    text = ub.format_report(run.folder)
    assert "Bids placed: 1   waiting for the start: 0" in text
    assert "Certain fills: 1 finished, paid 38.0c on average, won 100%, profit +61.6c per contract, $6.16" in text
    assert "Not filled, had we got them: none finished yet" in text
    run.restart()
    assert not run.bidder.open


def test_archived_game_is_dropped_not_called_unfilled(run):
    old = run.kalshi.markets.pop(1)
    run.kalshi.archive[old["ticker"]] = {**old, "status": "finalized", "settlement_value_dollars": "1.0"}
    run.step(START + 90 * 24 * 3600)
    assert not run.bidder.open and "dropped, prices no longer available: 1" in ub.format_report(run.folder)


def test_no_bid_without_fresh_team_records(tmp_path, monkeypatch):
    monkeypatch.setattr(ub, "practice_dir", lambda: tmp_path)
    run = Run(tmp_path)
    run.bidder.records_at.clear()
    run.step(CHECK + 5)
    assert not run.bidder.open and EVENT in run.bidder.waiting      # tried again a minute later
    run.bidder.records_at["NBA"] = run.now
    run.step(CHECK + 65)
    assert run.bidder.open


def test_only_the_five_leagues_are_listed(run):
    assert run.bidder.series == ("KXNBAGAME", "KXNCAAMBGAME", "KXNCAAWBGAME", "KXNHLGAME", "KXNFLGAME")


def test_cannot_send_an_order():
    for module in (rule, ub):
        source = Path(module.__file__).read_text(encoding="utf-8")
        assert not re.search(r"portfolio/|method\s*=|data\s*=\s*json|Credential|import urllib.request|execution\.|trading\.", source)
