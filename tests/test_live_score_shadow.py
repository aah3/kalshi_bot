"""Live score recorder: win chance, practice trades, delay report, and that it cannot trade."""

from __future__ import annotations

import ast
import asyncio
import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from discovery import live_score_shadow as ls
from tools import live_score_shadow as tool

ROOT = Path(__file__).resolve().parent.parent
EVENT = "KXNBAGAME-26DEC25SASNYK"
SAS, NYK = f"{EVENT}-SAS", f"{EVENT}-NYK"
NBA = ls.LEAGUES["KXNBAGAME"]


def _details(away, home, *, period=2, clock="6:00", scored=1000, status="inprogress", delayed=False):
    return {
        "away_points": away, "home_points": home, "period": period, "period_remaining_time": clock,
        "status": status, "score_last_updated_ts": scored, "last_event_created_ts": scored,
        "live_data_delayed": delayed, "provider": "x",
    }


def _replay(*looks, pregame=True, min_edge=ls.MIN_EDGE):
    replay = ls.Replay(min_edge)
    game = {"k": "game", "event": EVENT, "away": SAS, "home": NYK}
    replay.feed(game)
    if pregame:
        replay.feed({**game, "pregame": {SAS: 0.5, NYK: 0.5}})
    for t, details, prices in looks:
        line = {"k": "look", "t": t, "st": t}
        if details:
            line["s"] = {EVENT: details}
        if prices:
            line["p"] = prices
        replay.feed(line)
    return replay


# ── It cannot trade ──────────────────────────────────────────────────────────

def test_code_has_no_way_to_send_orders():
    for name in ("tools/live_score_shadow.py", "discovery/live_score_shadow.py"):
        tree = ast.parse((ROOT / name).read_text(encoding="utf-8"))
        called = {n.func.attr for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
        assert not called & {"post", "put", "patch", "delete", "request", "ws_connect"}
        imported = {n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        assert not any(m.startswith(("execution", "credentials", "orchestration")) for m in imported)


# ── Win chance ───────────────────────────────────────────────────────────────

@pytest.mark.parametrize("league", ls.LEAGUES.values(), ids=lambda x: x.name)
def test_win_chance_behaves(league):
    full = league.periods * league.period_seconds
    assert ls.win_chance(league, 0, full, 0.7) == pytest.approx(0.7, abs=0.06)
    for lead in (-20, -3, 0, 7):
        a = ls.win_chance(league, lead, full / 3, 0.4)
        assert a < ls.win_chance(league, lead + 1, full / 3, 0.4)
        assert a < ls.win_chance(league, lead, full / 3, 0.5)
        assert a + ls.win_chance(league, -lead, full / 3, 0.6) == pytest.approx(1)
    assert ls.win_chance(league, 8, 60, 0.5) > ls.win_chance(league, 8, full / 2, 0.5) > 0.5


def test_seconds_left_and_clock():
    assert ls.seconds_left(NBA, 1, "12:00") == 2880
    assert ls.seconds_left(NBA, 4, "23.4") == 23.4
    assert ls.seconds_left(NBA, 5, "4:30") == 270   # overtime
    assert ls.seconds_left(NBA, 0, "12:00") is None
    assert ls.seconds_left(NBA, 2, "") is None


def test_split_teams():
    assert ls.split_teams(EVENT, [NYK, SAS]) == (SAS, NYK)
    assert ls.split_teams("KXNBAGAME-26DEC251200SASNYK", [NYK, SAS]) == (SAS, NYK)
    assert ls.split_teams(EVENT, [NYK]) is None


def test_best_prices():
    assert ls.best_prices({"yes_dollars": [["0.3", "1"]], "no_dollars": [["0.65", "4"], ["0.6", "9"]]}) == [0.3, 0.35, 4]
    assert ls.best_prices({"yes_dollars": None, "no_dollars": []}) == [0, 1, 0]


def test_old_recordings_with_cached_prices_are_ignored():
    old = {NYK: CHEAP[NYK][:2]}
    assert not _replay((1000, _details(40, 55), old), (1002, None, None), (1004, None, None)).trades


# ── Practice trades ──────────────────────────────────────────────────────────

CHEAP = {NYK: [0.50, 0.51, 9]}    # home leads by 15 but costs 51c


def test_buys_when_cheap_and_price_holds():
    r = _replay((1000, _details(40, 55), CHEAP), (1002, None, None), (1004, None, None))
    # The first look only starts the clock: its state may be old.
    assert [(t.ticker, t.price, t.filled) for t in r.trades] == [(NYK, 0.51, True)]
    assert r.trades[0].chance > 0.8


def test_missed_when_price_moves_before_the_next_look():
    r = _replay((998, _details(40, 55), CHEAP), (1000, None, {NYK: [0.80, 0.81, 9]}))
    assert [t.filled for t in r.trades] == [False]


def test_each_team_is_bought_once_per_game():
    r = _replay(*[(1000 + 2 * i, _details(40, 55) if i == 0 else None, CHEAP if i == 0 else None) for i in range(10)])
    assert len(r.trades) == 1


@pytest.mark.parametrize("details, prices", [
    (_details(40, 55), {NYK: [0.80, 0.83, 9]}),                        # fairly priced
    (_details(40, 55), {NYK: [0.40, 0.51, 9]}),                        # spread too wide
    (_details(40, 55, delayed=True), CHEAP),
    (_details(40, 55, status="closed"), CHEAP),
    (_details(40, 55, scored=800), CHEAP),                          # stuck feed
    (_details(40, 55, period=4, clock="0:40"), CHEAP),              # last minute
])
def test_no_trade(details, prices):
    assert not _replay((1000, details, prices), (1002, None, None), (1004, None, None)).trades


def test_no_trade_without_a_pregame_price():
    assert not _replay((1000, _details(40, 55), CHEAP), (1002, None, None), pregame=False).trades


def test_hole_in_recording_cancels_a_waiting_trade():
    r = _replay((1000, _details(40, 55), CHEAP), (1060, None, None))
    assert not r.trades


# ── Delay ────────────────────────────────────────────────────────────────────

def test_reaction_measures_delay_and_share_priced():
    looks = [(990, _details(40, 40, scored=980), {NYK: [0.49, 0.51, 9]})]
    looks += [(996, None, None), (1002, None, {NYK: [0.54, 0.56, 9]}), (1008, _details(40, 43, scored=1000), None)]
    looks += [(1014, None, {NYK: [0.59, 0.61, 9]})] + [(1020 + 6 * i, None, None) for i in range(10)]
    r = _replay(*looks)
    (reaction,) = r.reactions()
    assert reaction.delay == 8
    assert (reaction.before, reaction.seen, reaction.after) == pytest.approx((0.50, 0.55, 0.60))
    assert ls.share_already_priced([reaction]) == pytest.approx(0.5)


def test_score_change_across_a_hole_is_not_timed():
    looks = [(1000, _details(40, 40, scored=990), {NYK: [0.49, 0.51, 9]}), (1100, _details(40, 43, scored=1050), None)]
    looks += [(1100 + 10 * i, None, None) for i in range(1, 9)]
    assert not _replay(*looks).reactions()


# ── Recorder and report ──────────────────────────────────────────────────────

class FakeClient:
    def __init__(self, start):
        self.start, self.details, self.calls = start, _details(0, 0, period=1, clock="12:00"), []

    async def get(self, path, **params):
        self.calls.append(path)
        if path == "/milestones":
            base = {"start_date": self.start.strftime("%Y-%m-%dT%H:%M:%SZ")}
            later = {**base, "id": "later", "primary_event_tickers": ["KXNBAGAME-26DEC26AAABBB"],
                     "start_date": (self.start + timedelta(hours=9)).strftime("%Y-%m-%dT%H:%M:%SZ")}
            return {"cursor": "more", "milestones": [
                {**base, "id": "m1", "primary_event_tickers": [EVENT, "KXNBASPREAD-26DEC25SASNYK"]},
                {**base, "id": "other", "primary_event_tickers": ["KXKBLGAME-26DEC25AAABBB"]}, later]}
        if path == "/markets":
            return {"markets": [{"ticker": SAS}, {"ticker": NYK}]}
        if path.endswith("/candlesticks"):
            return {"candlesticks": [{"yes_bid": {"close_dollars": "0.4900"}, "yes_ask": {"close_dollars": "0.5100"}},
                                     {"yes_bid": {"close_dollars": None}, "yes_ask": {"close_dollars": "1.0000"}}]}
        if path == "/markets/orderbooks":
            assert params["tickers"] == [SAS, NYK]
            book = {"yes_dollars": [["0.0100", "5.00"], ["0.4900", "7.00"]], "no_dollars": [["0.4900", "30.50"], ["0.0200", "1.00"]]}
            return {"orderbooks": [{"ticker": t, "orderbook_fp": book} for t in params["tickers"]]}
        assert path == "/live_data/batch"
        assert params["milestone_ids"] == ["m1"]
        return {"live_datas": [{"milestone_id": "m1", "type": "basketball_game", "details": {**self.details, "last_play": "x"}}]}


def test_recorder_writes_changes_and_drops_finished_games(tmp_path):
    client = FakeClient(datetime.now(timezone.utc) - timedelta(minutes=10))
    recorder = tool.Recorder(client, out_dir=tmp_path)

    async def run():
        await recorder.find_games()
        await recorder.add_pregame()
        await recorder.look()
        await recorder.look()
        client.details = _details(2, 0, period=4, clock="0:00", status="closed")
        await recorder.look()
        await recorder.find_games()
        await recorder.look()

    asyncio.run(run())
    (path,) = tmp_path.glob("looks-*.jsonl")
    rows = [json.loads(x) for x in path.read_text().splitlines()]
    assert [r["k"] for r in rows] == ["game", "game", "look", "look", "look"]
    assert rows[1]["pregame"] == {SAS: 0.5, NYK: 0.5}
    assert set(rows[2]) >= {"s", "p"} and "last_play" not in rows[2]["s"][EVENT]
    assert rows[2]["p"] == {SAS: [0.49, 0.51, 30.5], NYK: [0.49, 0.51, 30.5]}
    assert "s" not in rows[3] and "p" not in rows[3]
    assert rows[4]["s"][EVENT]["status"] == "closed"
    assert recorder.games == 0
    assert client.calls.count("/milestones") == 2   # did not follow the cursor past upcoming games


def test_times_are_corrected_for_the_clock():
    recorder = tool.Recorder(None, clock_ahead=100.0, out_dir=Path("."))
    assert recorder.now() == pytest.approx(time.time() - 100, abs=1)


def test_report_scores_settled_trades():
    r = _replay((1000, _details(40, 55), CHEAP), (1002, None, None))
    assert "None settled yet." in tool.format_report(r, {})
    text = tool.format_report(r, {NYK: 1.0})
    assert "1 filled, 0 missed" in text
    assert "+47.3c per contract" in text
    assert "needs 10 games" in text


def test_report_with_no_recordings(tmp_path):
    assert "Games recorded: 0" in tool.format_report(tool.load(tmp_path, 0.07), {})


def test_load_skips_a_half_written_line(tmp_path):
    good = json.dumps({"k": "game", "event": EVENT, "away": SAS, "home": NYK})
    (tmp_path / "looks-2026-12-25.jsonl").write_text(good + '\n{"k": "lo', encoding="utf-8")
    assert list(tool.load(tmp_path, 0.07).games) == [EVENT]
