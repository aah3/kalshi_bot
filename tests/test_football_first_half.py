"""NO on football underdogs leading the first half: the rule, following the bets, restarts and the report."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

import strategy.football_first_half as rule
from strategy.football_first_half import no_price, order_waits, underdog
from tests.test_favorites_shadow import START, market
from tools import football_first_half as fh

GAME, HALF = "KXNFLGAME-26DEC26AAABBB", "KXNFL1HSPREAD-26DEC26AAABBB"      # AAA is the underdog
CLOSE = START + 1800 + 95 * 60


# ── Rule ─────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("first, second, side", [
    ((16, 17), (83, 84), 0),
    ((83, 84), (16, 17), 1),
    ((19, 20), (80, 81), 0),
    ((19, 21), (79, 81), None),     # exactly 20c
    ((0, 3), (97, 100), 0),
    ((2, 13), (87, 98), None),      # spread over 10c
    ((0, 0), (0, 0), None),         # no prices
])
def test_which_games_fit(first, second, side):
    assert underdog(first, second) == side


@pytest.mark.parametrize("quote, price, waits", [
    ((8, 10), 92, True), ((13, 15), 87, True), ((13, 16), 87, False), ((1, 2), 99, True),
    ((0, 3), None, False), ((5, 16), None, False), ((90, 100), None, False),
])
def test_price_of_no_and_when_an_order_waits(quote, price, waits):
    assert (no_price(quote), order_waits(quote)) == (price, waits)


# ── Following the bets ───────────────────────────────────────────────────────

class FakeKalshi:
    def __init__(self) -> None:
        self.game = [market(f"{GAME}-AAA", 0.16, 0.17, yes_sub_title="Away"), market(f"{GAME}-BBB", 0.83, 0.84),
                     market(f"{GAME}-TIE", 0.0, 0.01)]
        self.lines = [market(f"{HALF}-AAA3", 0.13, 0.16), market(f"{HALF}-AAA7", 0.07, 0.09),
                      market(f"{HALF}-AAA21", 0.0, 0.02), market(f"{HALF}-BBB3", 0.70, 0.72)]
        self.candles: list[dict] = []
        self.archive: dict[str, dict] = {}

    def __call__(self, path: str, **params):
        if path.endswith("/orderbook"):
            return {"orderbook_fp": {"yes_dollars": [["0.0600", "30"], ["0.0700", "25"], ["0.1300", "4"]], "no_dollars": []}}
        if path == "/markets/candlesticks":
            return {"markets": [{"market_ticker": params["market_tickers"], "candlesticks": self.candles}]}
        if path.startswith("/historical/markets/"):
            return {"market": self.archive[path.rsplit("/", 1)[1]]}
        if "series_ticker" in params:
            return {"markets": self.game if params["series_ticker"] == "KXNFLGAME" else []}
        if "event_ticker" in params:
            return {"markets": [m for m in self.game + self.lines if m["event_ticker"] == params["event_ticker"]]}
        return {"markets": [m for m in self.lines if m["ticker"] in params["tickers"].split(",")]}

    def end(self, *yes_paid: float) -> None:
        for m, paid in zip(self.lines, yes_paid):
            m.update(status="finalized", settlement_value_dollars=str(paid), close_time="2026-12-26T22:05:00Z")


class Run:
    def __init__(self, folder: Path) -> None:
        self.folder, self.kalshi, self.now = folder, FakeKalshi(), START - 60
        self.restart()

    def restart(self) -> None:
        self.recorder = fh.FirstHalf(self.folder, self.kalshi, lambda: self.now)
        self.recorder.list_games()

    def step(self, at: float) -> None:
        self.now = at
        self.recorder.check_due()
        self.recorder.follow()


@pytest.fixture
def run(tmp_path, monkeypatch) -> Run:
    monkeypatch.setattr(fh, "practice_dir", lambda: tmp_path)
    return Run(tmp_path)


def candle(at: float, bid_high: float) -> dict:
    return {"end_period_ts": int(at), "yes_bid": {"high_dollars": str(bid_high)}, "price": {}}


def test_bets_on_every_line_of_the_underdog_half_an_hour_before(run):
    assert not run.recorder.open
    run.step(START + 5)
    assert {t: (b["price"], b["on_offer"], b["waits"]) for t, b in run.recorder.open.items()} == {
        f"{HALF}-AAA3": (87, [4, 4, 4], False),
        f"{HALF}-AAA7": (93, [29, 59, 59], True),
    }


def test_game_without_a_big_underdog_is_left_alone(run):
    run.kalshi.game[0].update(yes_bid_dollars="0.25", yes_ask_dollars="0.26")
    run.step(START + 5)
    assert not run.recorder.open and "with an underdog under 20c: 0" in fh.format_report(run.folder)


def test_underdog_without_first_half_markets(run):
    run.kalshi.lines = []
    run.step(START + 5)
    assert "with an underdog under 20c: 1" in fh.format_report(run.folder)
    assert "NO at the ask: none finished yet" in fh.format_report(run.folder)


@pytest.mark.parametrize("candles, filled", [
    ([(START + 60, 0.30)], False),      # the minute of the order does not count
    ([(START + 120, 0.15)], False),     # at our price others may be ahead of us
    ([(START + 120, 0.16)], True),
    ([(CLOSE, 1.0)], False),            # no NO left to buy once it is decided
])
def test_waiting_order_fills_only_past_its_price(run, candles, filled):
    run.step(START + 5)
    run.kalshi.candles = [candle(*c) for c in candles]
    run.kalshi.end(0, 0)
    run.step(CLOSE + 3600)
    lines = {line["ticker"]: line for line in fh.read_lines(run.folder / "results.jsonl")}
    assert lines[f"{HALF}-AAA7"]["filled"] is filled and "filled" not in lines[f"{HALF}-AAA3"]


def test_result_and_report_after_a_restart(run):
    run.step(START + 5)
    run.kalshi.candles = [candle(START + 600, 0.40)]
    run.kalshi.end(1, 0)
    run.restart()                       # the program was off during the game
    run.step(CLOSE + 24 * 3600)
    assert not run.recorder.open
    text = fh.format_report(run.folder)
    assert "Practice bets: 2 in 1 games, 0 not finished" in text
    # -87 - 0.79 fee and +7 - 0.46 fee
    assert "NO at the ask: 2 finished in 1 games, cost 90.0c, won 50.0%, profit -40.6c per contract, -$8.12" in text
    assert "NCAAF: none finished yet" in text and "Games with a losing bet: 1 of 1" in text
    assert "won 100.0%, profit +15.0c per contract, $1.50 at 10 contracts each (1 of 1 orders)" in text
    assert "1 of 2 bets had 10 or more at our price" in text
    run.restart()
    assert not run.recorder.open


def test_archived_market_keeps_its_result_but_says_nothing_about_the_order(run):
    run.step(START + 5)
    run.kalshi.end(0, 0)
    run.kalshi.archive = {m["ticker"]: m for m in run.kalshi.lines}
    run.kalshi.lines = []
    run.step(START + 90 * 24 * 3600)
    assert not run.recorder.open
    text = fh.format_report(run.folder)
    assert "2 finished" in text and "filled for certain: none finished yet" in text


def test_late_game_is_missed(run):
    run.step(START + 3600)
    assert not run.recorder.open and "off or late: 1" in fh.format_report(run.folder)


def test_only_football_is_listed():
    assert fh.FirstHalf.series == ("KXNFLGAME", "KXNCAAFGAME")


def test_cannot_send_an_order():
    for module in (rule, fh):
        source = Path(module.__file__).read_text(encoding="utf-8")
        assert not re.search(r"portfolio/|method\s*=|data\s*=\s*json|Credential|import urllib.request|execution\.|trading\.", source)
