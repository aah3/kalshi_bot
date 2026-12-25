"""tools/favorites_shadow.py: the fixed rule, the once-per-game check and the report."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path

import pytest

from tools import favorites_shadow as fs

START = datetime(2026, 12, 26, 20, 0, tzinfo=timezone.utc).timestamp()


def market(ticker: str, bid: float, ask: float, end: str = "2026-12-26T23:30:00Z", **extra) -> dict:
    return {"ticker": ticker, "event_ticker": ticker.rsplit("-", 1)[0], "status": "active",
            "yes_bid_dollars": str(bid), "yes_ask_dollars": str(ask), "occurrence_datetime": end, **extra}


class FakeKalshi:
    def __init__(self, markets: list[dict]) -> None:
        self.markets = markets
        self.book = {"orderbook_fp": {"no_dollars": [["0.0500", "40"], ["0.0600", "30"], ["0.0700", "10"]],
                                      "yes_dollars": [["0.0500", "5"]]}}

    def __call__(self, path: str, **params):
        if path.endswith("/orderbook"):
            return self.book
        if "series_ticker" in params:
            return {"markets": [m for m in self.markets if fs.series_of(m["ticker"]) == params["series_ticker"]]}
        if "event_ticker" in params:
            return {"markets": [m for m in self.markets if m["event_ticker"] == params["event_ticker"]]}
        return {"markets": [m for m in self.markets if m["ticker"] in params["tickers"].split(",")]}


def test_check_time_depends_on_whether_the_start_is_known():
    assert fs.check_time(market("KXNBAGAME-X-A", 0, 0)) == START
    assert fs.check_time(market("KXITFMATCH-X-A", 0, 0)) == START - 5.5 * 3600


@pytest.mark.parametrize("bid, ask, expected", [
    (0.92, 0.93, 0.93),
    (0.89, 0.91, 0.91),     # middle is exactly 90c
    (0.88, 0.91, None),     # middle 89.5c
    (0.86, 0.97, None),     # spread over 10c
    (0.99, 1.00, None),     # nobody selling
])
def test_pick_follows_the_fixed_rule(bid, ask, expected):
    picks = fs.pick([market("KXNBAGAME-X-A", bid, ask)])
    assert [p["price"] for p in picks] == ([] if expected is None else [expected])


def test_two_team_game_gives_one_trade():
    picks = fs.pick([market("KXNBAGAME-X-A", 0.05, 0.07), market("KXNBAGAME-X-B", 0.93, 0.95)])
    assert [(p["ticker"], p["side"]) for p in picks] == [("KXNBAGAME-X-B", "yes")]


def test_soccer_can_give_a_no_trade():
    picks = fs.pick([market("KXEPLGAME-X-A", 0.80, 0.82), market("KXEPLGAME-X-TIE", 0.12, 0.13),
                     market("KXEPLGAME-X-B", 0.05, 0.07)])
    assert picks == [{"ticker": "KXEPLGAME-X-B", "side": "no", "middle": 0.94, "price": 0.95}]


def test_on_offer_reads_the_other_side_of_the_book():
    assert fs.on_offer(FakeKalshi([]).book, "yes", 0.93) == [10, 40, 80]


def test_each_game_is_checked_once_even_after_a_restart(tmp_path):
    kalshi, clock = FakeKalshi([market("KXNBAGAME-X-A", 0.92, 0.93), market("KXNBAGAME-X-B", 0.07, 0.08)]), [START - 60]
    recorder = fs.Recorder(tmp_path, kalshi, lambda: clock[0])
    recorder.list_games()
    recorder.check_due()
    assert recorder.checked == 0
    clock[0] = START + 5
    recorder.check_due()
    assert (recorder.checked, recorder.picked) == (1, 1)
    again = fs.Recorder(tmp_path, kalshi, lambda: clock[0])
    again.list_games()
    assert again.waiting == {}
    lines = fs.read_lines(tmp_path / "checks.jsonl")
    assert len(lines) == 1 and lines[0]["picks"][0]["on_offer"] == [10, 40, 80]


def test_late_check_is_a_miss_and_a_moved_game_waits(tmp_path):
    kalshi, clock = FakeKalshi([market("KXNBAGAME-X-A", 0.92, 0.93), market("KXNBAGAME-Y-A", 0.92, 0.93)]), [START - 60]
    recorder = fs.Recorder(tmp_path, kalshi, lambda: clock[0])
    recorder.list_games()
    kalshi.markets[1]["occurrence_datetime"] = "2026-12-27T03:30:00Z"
    clock[0] = START + 3600
    recorder.check_due()
    assert recorder.missed == 1 and recorder.picked == 0
    assert recorder.waiting == {"KXNBAGAME-Y": START + 4 * 3600}


def test_one_failing_game_does_not_hold_up_the_others(tmp_path):
    kalshi, clock = FakeKalshi([market("KXNBAGAME-X-A", 0.92, 0.93), market("KXNBAGAME-Y-A", 0.92, 0.93)]), [START - 60]

    def flaky(path, **params):
        if params.get("event_ticker") == "KXNBAGAME-X":
            raise OSError("down")
        return kalshi(path, **params)

    recorder = fs.Recorder(tmp_path, flaky, lambda: clock[0])
    recorder.list_games()
    clock[0] = START + 5
    recorder.check_due()
    assert recorder.checked == 1 and list(recorder.waiting) == ["KXNBAGAME-X"]
    clock[0] = START + 3600
    recorder.check_due()
    assert recorder.missed == 1 and recorder.waiting == {}


def test_settle_and_report(tmp_path):
    kalshi, clock = FakeKalshi([market("KXITFMATCH-X-A", 0.95, 0.96)]), [START - 5.5 * 3600]
    recorder = fs.Recorder(tmp_path, kalshi, lambda: clock[0])
    recorder.list_games()
    recorder.check_due()
    fs.settle(tmp_path, kalshi)
    assert fs.read_lines(tmp_path / "results.jsonl") == []
    kalshi.markets[0].update(status="finalized", settlement_value_dollars="1.0000")
    fs.settle(tmp_path, kalshi)
    fs.settle(tmp_path, kalshi)
    results = fs.read_lines(tmp_path / "results.jsonl")
    assert results == [{"ticker": "KXITFMATCH-X-A", "yes_paid": 1.0}]
    text = fs.format_report(fs.read_lines(tmp_path / "checks.jsonl"), results)
    assert text.count("profit after the fee: +3.7c") == 2     # 100 - 96 - 0.27


def test_no_side_profit_uses_the_no_payout():
    checks = [{"event": "E", "picks": [{"ticker": "KXEPLGAME-X-B", "side": "no", "middle": 0.94, "price": 0.95,
                                        "on_offer": [1, 1, 1]}]}]
    assert "won 100.0%" in fs.format_report(checks, [{"ticker": "KXEPLGAME-X-B", "yes_paid": 0.0}])


def test_range_treats_one_game_as_one_draw():
    single = {str(i): [0.1 if i % 2 else -0.1] for i in range(20)}
    doubled = {k: v * 2 for k, v in single.items()}
    assert fs.average_with_range(doubled)[1] == pytest.approx(fs.average_with_range(single)[1])


def test_file_cannot_send_an_order():
    source = Path(fs.__file__).read_text(encoding="utf-8")
    assert not re.search(r"portfolio/|method\s*=|data\s*=|Credential|execution\.|trading\.", source)
