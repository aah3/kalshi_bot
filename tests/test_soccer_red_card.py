"""NO on soccer ties after an underdog's red card: the rule, the wait, restarts and the report."""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

import strategy.soccer_red_card as rule
from strategy.soccer_red_card import no_price, underdog
from tests.test_favorites_shadow import START, market
from tools import soccer_red_card as rc

EVENT = "KXEPLGAME-26DEC26AAABBB"
TIE = f"{EVENT}-TIE"


@pytest.mark.parametrize("home, away, team", [
    ((20, 21), (55, 56), "home"), ((55, 56), (20, 21), "away"), ((36, 37), (36, 37), None),
    ((20, 27), (55, 56), None), ((0, 0), (55, 56), None),
])
def test_underdog(home, away, team):
    assert underdog(home, away) == team


@pytest.mark.parametrize("tie, price", [
    ((9, 10), 91), ((19, 20), 81), ((19, 21), None), ((0, 2), None), ((8, 13), 92), ((8, 14), None), ((0, 0), None),
])
def test_price_of_no(tie, price):
    assert no_price(tie) == price


class FakeKalshi:
    def __init__(self) -> None:
        self.game = {"id": "g1", "primary_event_tickers": ["KXEPL1H-X", EVENT], "start_date": "2026-12-26T20:00:00Z",
                     "title": "Away at Home", "details": {"home_team_id": "h", "away_team_id": "a"}}
        self.markets = [market(f"{EVENT}-AAA", 0.05, 0.06, custom_strike={"soccer_team": "h"}),
                        market(f"{EVENT}-BBB", 0.85, 0.86, custom_strike={"soccer_team": "a"}),
                        market(TIE, 0.09, 0.10, custom_strike={"soccer_team": "t"})]
        self.before = {f"{EVENT}-AAA": (0.20, 0.21), f"{EVENT}-BBB": (0.55, 0.56)}
        self.home: list[tuple[str, str]] = []
        self.away: list[tuple[str, str]] = []
        self.state = "inprogress"

    def __call__(self, path: str, **params):
        if path == "/milestones":
            return {"milestones": [self.game], "cursor": ""}
        if path.startswith("/live_data/batch"):
            cards = {f"{side}_significant_events": [{"event_type": kind, "time": at} for kind, at in events]
                     for side, events in (("home", self.home), ("away", self.away))}
            return {"live_datas": [{"milestone_id": i, "details": {**cards, "widget_status": self.state}}
                                   for i in parse_qs(urlsplit(path).query)["milestone_ids"]]}
        if path.endswith("/orderbook"):
            return {"orderbook_fp": {"yes_dollars": [["0.0800", "30"], ["0.0900", "25"]], "no_dollars": []}}
        if path == "/markets/candlesticks":
            assert params["end_ts"] == START - 120
            return {"markets": [{"market_ticker": t, "candlesticks": [
                {"yes_bid": {"close_dollars": str(b)}, "yes_ask": {"close_dollars": str(a)}}]} for t, (b, a) in self.before.items()]}
        if "event_ticker" in params:
            return {"markets": self.markets}
        return {"markets": [m for m in self.markets if m["ticker"] in params["tickers"].split(",")]}


class Run:
    def __init__(self, folder: Path) -> None:
        self.folder, self.kalshi, self.now = folder, FakeKalshi(), START + 60
        self.restart()

    def restart(self) -> None:
        self.recorder = rc.RedCards(self.folder, self.kalshi, lambda: self.now)
        self.recorder.list_games()

    def look(self, minute: float) -> list[dict]:
        self.now = START + 60 * minute
        self.recorder.look()
        return rc.read_lines(self.folder / "checks.jsonl")


@pytest.fixture
def run(tmp_path, monkeypatch) -> Run:
    monkeypatch.setattr(rc, "practice_dir", lambda: tmp_path)
    return Run(tmp_path)


def test_bets_five_minutes_after_the_card(run):
    run.look(29)
    run.kalshi.home = [("yellow_card", "10'"), ("red_card", "29'")]
    assert run.look(30) == [] and run.look(34.5) == []
    (line,) = run.look(35)
    assert line["bet"] == {"ticker": TIE, "event": EVENT, "price": 91, "on_offer": [25, 55, 55]}
    assert run.look(36) == [line]
    run.restart()
    assert not run.recorder.games and list(run.recorder.open) == [TIE]


@pytest.mark.parametrize("change", ["favorite", "tie too high", "late minute", "closed", "no prices"])
def test_no_bet(run, change):
    run.look(29)
    run.kalshi.home = [("red_card", "29'")]
    if change == "favorite":
        run.kalshi.home, run.kalshi.away = [], [("red_card", "29'")]
    elif change == "tie too high":
        run.kalshi.markets[2].update(yes_bid_dollars="0.25", yes_ask_dollars="0.26")
    elif change == "late minute":
        run.kalshi.home = [("red_card", "81'")]
    elif change == "closed":
        run.kalshi.markets[2]["status"] = "closed"
    else:
        run.kalshi.before.popitem()
    run.look(30)
    (line,) = run.look(35)
    assert not line.get("bet") and not line.get("missed") and not run.recorder.open


def test_first_card_decides():
    events = lambda *times: [{"event_type": "red_card", "time": t} for t in times]
    assert rc.first_card({"home_significant_events": events("90+2'"), "away_significant_events": events("45+3'", "60'")}) == (45, "away")
    assert rc.first_card({"home_significant_events": None}) is None


def test_card_taken_back(run):
    run.look(29)
    run.kalshi.home = [("red_card", "29'")]
    run.look(30)
    run.kalshi.home = []
    assert run.look(32) == [] and run.look(36) == []
    run.kalshi.home = [("red_card", "40'")]
    run.look(37)
    assert run.look(41) == [] and run.look(42)[0]["bet"]


@pytest.mark.parametrize("looks", [[30], [26, 30], [29, 30, 40]])
def test_missed_when_the_program_was_off(run, looks):
    for minute in looks:
        run.kalshi.home = [("red_card", "29'")] if minute >= 30 else []
        lines = run.look(minute)
    assert [line["missed"] for line in lines] == [True]


def test_finished_games_are_dropped(run):
    run.kalshi.home, run.kalshi.state = [("red_card", "29'")], "finished"
    assert run.look(120) == [] and not run.recorder.games


def test_result_and_report(run):
    assert "0 of 400 finished bets" in rc.format_report(run.folder)
    run.look(29)
    run.kalshi.home = [("red_card", "29'")]
    run.look(30), run.look(35)
    run.recorder.follow()
    assert "Practice bets: 1, 1 not finished" in rc.format_report(run.folder)
    run.kalshi.markets[2].update(status="finalized", settlement_value_dollars="0.0000")
    run.recorder.follow()
    text = rc.format_report(run.folder)
    # +9 - 0.57 fee
    assert "1 finished, cost 91.0c, won 100.0%, lost 0, profit +8.4c per contract, $0.84 at 10 contracts each" in text
    assert "1 of 1 bets had 10 or more at our price" in text
    run.restart()
    assert not run.recorder.open


def test_cannot_send_an_order():
    for module in (rule, rc):
        source = Path(module.__file__).read_text(encoding="utf-8")
        assert not re.search(r"portfolio/|method\s*=|data\s*=\s*json|Credential|import urllib.request|execution\.|trading\.", source)
