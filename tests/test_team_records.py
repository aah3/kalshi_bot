"""tools/team_records.py: who is home, the pregame price, and records that never see their own game."""

from __future__ import annotations

from pathlib import Path

from tools import team_records as tr

END = "2026-12-26T03:00:00Z"
UNTIL = tr.timestamp(END) - tr.PRICE_BEFORE_END


def market(event: str, team: str, result: str, name: str) -> dict:
    return {"ticker": f"{event}-{team}", "event_ticker": event, "result": result, "yes_sub_title": name,
            "occurrence_datetime": END}


def candle(ts: int, bid: float, ask: float) -> dict:
    return {"end_period_ts": ts, "yes_bid": {"close_dollars": str(bid)}, "yes_ask": {"close_dollars": str(ask)}}


def game(day: str, home: str, away: str, home_won: bool, bid: float | None = None, ask: float | None = None) -> dict:
    return {"event": f"E-{day}", "day": day, "home": home, "away": away, "home_won": home_won, "bid": bid, "ask": ask}


def test_second_team_in_the_event_name_is_home_whatever_the_order():
    den, gsw = (market("KXNBAGAME-26DEC25DENGSW", t, "no", t) for t in ("DEN", "GSW"))
    assert tr.home_and_away([den, gsw]) == (gsw, den)
    assert tr.home_and_away([gsw, den]) == (gsw, den)
    # MLB puts the start time before the teams
    laa, pit = (market("KXMLBGAME-26SEP061335LAAPIT", t, "no", t) for t in ("LAA", "PIT"))
    assert tr.home_and_away([laa, pit]) == (pit, laa)
    assert tr.home_and_away([den]) is None


def test_last_quote_ignores_later_minutes_and_wide_or_empty_books():
    assert tr.last_quote([candle(10, .60, .62), candle(20, .90, .92)], 15) == (60.0, 62.0)
    assert tr.last_quote([candle(10, .40, .62)], 15) is None
    assert tr.last_quote([candle(10, 0, 1)], 15) is None
    assert tr.last_quote([], 15) is None


def test_records_split_by_favorite_and_leave_out_the_day_itself():
    games = [game("2026-10-01", "A", "B", False, 90, 92),        # preseason
             game("2026-11-01", "A", "B", True, 69, 71),         # A favorite, won
             game("2026-11-02", "B", "A", True, 39, 41),         # A favorite at 60, lost
             game("2026-11-03", "A", "B", True)]                 # no price
    teams = tr.build(games, "2026-10-20")
    assert teams["A"].results == [True, False, True]
    assert teams["A"].as_favorite == [True, False] and teams["A"].as_underdog == []
    assert teams["B"].as_underdog == [False, True]
    assert teams["A"].above_price == [30, -60]
    assert tr.build(games, "2026-10-20", before="2026-11-02")["A"].results == [True]


class FakeKalshi:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def __call__(self, path: str, **params):
        self.calls.append(path)
        if path == "/markets":
            new, tie = "KXNBAGAME-26DEC25DENGSW", "KXNBAGAME-26DEC25MIAMEM"
            return {"markets": [market(new, "DEN", "yes", "Denver"), market(new, "GSW", "no", "Golden State"),
                                market(tie, "MIA", "scalar", "Miami"), market(tie, "MEM", "scalar", "Memphis")]}
        if path == "/historical/markets":
            old, pre = "KXNBAGAME-26OCT21BOSNYK", "KXNBAGAME-26OCT10BOSNYK"
            return {"markets": [market(e, t, r, t) for e in (old, pre) for t, r in (("BOS", "yes"), ("NYK", "no"))]}
        if path == "/markets/candlesticks":
            return {"markets": [{"market_ticker": "KXNBAGAME-26DEC25DENGSW-GSW", "candlesticks": [candle(UNTIL, .37, .38)]}]}
        return {"candlesticks": [candle(UNTIL, .55, .56)]}


def test_update_saves_each_finished_season_game_once(tmp_path: Path):
    kalshi = FakeKalshi()
    assert tr.update("NBA", tmp_path, kalshi) == 2
    games = {g["event"]: g for g in tr.read_games(tmp_path / "NBA.jsonl")}
    assert set(games) == {"KXNBAGAME-26DEC25DENGSW", "KXNBAGAME-26OCT21BOSNYK"}
    assert games["KXNBAGAME-26DEC25DENGSW"] == {
        "event": "KXNBAGAME-26DEC25DENGSW", "day": "2026-12-25", "home": "Golden State", "away": "Denver",
        "home_won": False, "bid": 37.0, "ask": 38.0}
    assert games["KXNBAGAME-26OCT21BOSNYK"]["bid"] == 55.0
    assert "/historical/markets/KXNBAGAME-26OCT21BOSNYK-NYK/candlesticks" in kalshi.calls
    assert tr.update("NBA", tmp_path, kalshi) == 0


def test_games_page_shows_both_teams_before_the_game():
    games = [game("2026-11-01", "Golden State", "Denver", True, 69, 71)]
    upcoming = [dict(market("KXNBAGAME-26NOV03DENGSW", t, "", n), yes_bid_dollars=b, yes_ask_dollars=a)
                for t, n, b, a in (("DEN", "Denver", "0.40", "0.42"), ("GSW", "Golden State", "0.58", "0.60"))]
    lines = tr.format_games(upcoming, games, "2026-10-20").splitlines()
    assert lines[1] == "2026-11-03"
    assert lines[2].split() == ["Denver", "41c", "0-1", "0-0", "0-1", "0-1", "-30", "2d"]
    assert lines[3].split() == ["at", "Golden", "State", "59c", "1-0", "1-0", "0-0", "1-0", "+30", "2d"]
    assert tr.format_games([], games, "2026-10-20") == "No upcoming games listed."
