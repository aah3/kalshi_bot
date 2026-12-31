"""NO orders on entertainment long shots: the rule, the hourly look, the two ways of counting a fill, and restarts."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from strategy.entertainment_longshots import is_long_shot, order_price
from tools import entertainment_longshots as el

HOUR = 3600
T0 = datetime(2027, 1, 4, 12, 0, tzinfo=timezone.utc).timestamp()
TICKER = "KXNETFLIXRANKSHOW-27JAN11-ABC"


@pytest.mark.parametrize("quote, fits", [
    ((3, 5), True), ((2, 5), False),            # middle 4c and 3.5c
    ((11, 12), True), ((11, 13), False),        # 11.5c and 12c
    ((1, 11), True), ((1, 12), False),          # spread 10c and 11c
    ((0, 9), False), ((8, 8), False),
])
def test_which_quotes_are_long_shots(quote, fits):
    assert is_long_shot(quote) is fits


def test_we_join_the_best_no_bid():
    assert order_price((5, 9)) == 91
    assert order_price((5.2, 8.7)) == 91.3


def iso(at: float) -> str:
    return datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def market(ticker: str = TICKER, bid: float = 0.20, ask: float = 0.22, opened: float = T0 - 48 * HOUR, days: float = 9) -> dict:
    return {"ticker": ticker, "event_ticker": ticker.rsplit("-", 1)[0], "status": "active", "open_time": iso(opened),
            "expected_expiration_time": iso(opened + days * 24 * HOUR), "yes_bid_dollars": str(bid), "yes_ask_dollars": str(ask)}


class FakeKalshi:
    def __init__(self) -> None:
        self.markets, self.new = [market()], []
        self.candles: dict[str, list[dict]] = {}
        self.trades: list[dict] = []
        self.archive: dict[str, dict] = {}
        self.fail = ""
        self.candle_calls: list[dict] = []

    def __call__(self, path: str, **params):
        if self.fail and path.endswith(self.fail):
            raise OSError("no connection")
        if path == "/series":
            return {"series": [{"ticker": "KXNETFLIXRANKSHOW", "fee_type": "quadratic", "fee_multiplier": 1},
                               {"ticker": "KXOSCARS", "fee_type": "quadratic_with_maker_fees", "fee_multiplier": 1}]}
        if path == "/events":
            events = {m["event_ticker"] for m in self.markets} if params["status"] == "open" else set()
            return {"events": [{"event_ticker": e, "series_ticker": e.split("-")[0]} for e in events]}
        if path.endswith("/orderbook"):
            return {"orderbook_fp": {"no_dollars": [["0.9000", "70"], ["0.9100", "30.5"]], "yes_dollars": [["0.0500", "9"]]}}
        if path == "/markets/candlesticks":
            self.candle_calls.append(params)
            return {"markets": [{"market_ticker": t, "candlesticks": self.candles.get(t, [])}
                                for t in params["market_tickers"].split(",")]}
        if path == "/markets/trades":
            rows = [t for t in self.trades if params["min_ts"] <= t["at"] <= params["max_ts"]]
            i = int(params.get("cursor") or 0)      # one trade per page
            return {"trades": rows[i : i + 1], "cursor": str(i + 1) if i + 1 < len(rows) else ""}
        if path.startswith("/historical/markets/"):
            return {"market": self.archive[path.rsplit("/", 1)[1]]}
        if "min_created_ts" in params:
            return {"markets": self.new}
        if "series_ticker" in params:
            return {"markets": [m for m in self.markets if m["ticker"].startswith(params["series_ticker"] + "-")]}
        return {"markets": [m for m in self.markets + self.new if m["ticker"] in params["tickers"].split(",")]}

    def trade(self, at: float, price: float, count: float, taker: str = "yes") -> None:
        self.trades.append({"at": at, "yes_price_dollars": str(price), "count_fp": str(count), "taker_side": taker})


def candle(at: float, bid: float, ask: float) -> dict:
    return {"end_period_ts": int(at), "yes_bid": {"close_dollars": str(bid)}, "yes_ask": {"close_dollars": str(ask)}}


class Run:
    def __init__(self, folder: Path) -> None:
        self.folder, self.kalshi, self.now = folder, FakeKalshi(), T0 - 600
        self.restart()

    def restart(self) -> None:
        self.shots = el.LongShots(self.folder, self.kalshi, lambda: self.now)
        self.shots.load()

    def look(self, at: float) -> None:
        self.now = at + 5
        self.shots.look(at)

    def price(self, bid: float, ask: float) -> None:
        self.kalshi.markets[0].update(yes_bid_dollars=str(bid), yes_ask_dollars=str(ask))

    def follow(self, at: float) -> None:
        self.now = at
        self.shots.follow()

    def end(self, at: float, yes_paid: float) -> None:
        self.kalshi.markets[0].update(status="finalized", close_time=iso(at), settlement_value_dollars=str(yes_paid))

    def lines(self, name: str) -> list[dict]:
        path = self.folder / name
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


@pytest.fixture
def run(tmp_path, monkeypatch) -> Run:
    monkeypatch.setattr(el, "practice_dir", lambda: tmp_path)
    return Run(tmp_path)


@pytest.fixture
def ordered(run) -> Run:
    run.look(T0)
    run.price(0.05, 0.09)
    run.look(T0 + HOUR)
    return run


PLACED = T0 + HOUR + 5
OVER = PLACED + 24 * HOUR + 121


# ── Which markets ────────────────────────────────────────────────────────────

def test_watches_only_short_entertainment_markets(tmp_path):
    run = Run(tmp_path)
    run.kalshi.markets = [market(), market("KXOSCARS-27-X", days=46), market("KXOSCARS-27-Y", days=45), market("KXNBAGAME-27-Z")]
    run.restart()
    assert set(run.shots.watch) == {TICKER, "KXOSCARS-27-Y"}


def test_new_markets_are_added_every_hour(run):
    run.kalshi.new = [market("KXOSCARS-27-NEW", opened=T0 - HOUR), market("KXNBAGAME-27-Z")]
    run.shots.add_new()
    assert set(run.shots.watch) == {TICKER, "KXOSCARS-27-NEW"}


# ── The hourly look ──────────────────────────────────────────────────────────

def test_order_the_first_time_it_is_a_long_shot(run):
    run.look(T0)
    assert not run.shots.open
    run.price(0.05, 0.09)
    run.look(T0 + HOUR)
    order = run.shots.open[TICKER]
    assert (order["price"], order["ahead"], order["placed"], order["fee_rate"]) == (91, 30.5, PLACED, 0)
    assert order["until"] == PLACED + 24 * HOUR
    run.look(T0 + 2 * HOUR)
    run.restart()
    run.look(T0 + 3 * HOUR)
    assert len(run.lines("checks.jsonl")) == 1     # never a second order


def test_no_past_prices_needed_if_we_looked_since_it_opened(run):
    run.shots.watch[TICKER] = T0 - HOUR
    run.look(T0)
    run.price(0.05, 0.09)
    run.look(T0 + HOUR)
    assert TICKER in run.shots.open and not run.kalshi.candle_calls


@pytest.mark.parametrize("missed, looks", [(-5, (0, 1)), (3, (0, 1, 2, 5))])    # before the first look, and in a gap
def test_left_out_if_it_was_a_long_shot_while_we_were_not_looking(run, missed, looks):
    run.kalshi.candles[TICKER] = [candle(T0 + missed * HOUR, 0.06, 0.08)]
    for i in looks:
        run.look(T0 + i * HOUR)
    run.price(0.05, 0.09)
    run.look(T0 + 6 * HOUR)
    assert not run.shots.open and run.lines("checks.jsonl")[0]["late"] is True


def test_left_out_if_it_was_a_long_shot_before_we_looked(run):
    run.price(0.05, 0.09)
    run.kalshi.candles[TICKER] = [candle(T0 - 5 * HOUR, 0.06, 0.08), candle(T0 - HOUR, 0.20, 0.22)]
    run.look(T0)
    assert not run.shots.open
    assert run.lines("checks.jsonl")[0]["late"] is True


def test_ordered_if_past_prices_show_this_is_the_first_time(run):
    run.price(0.05, 0.09)
    run.kalshi.candles[TICKER] = [candle(T0 - HOUR, 0.20, 0.22), candle(T0, 0.05, 0.09)]
    run.look(T0)
    assert TICKER in run.shots.open


def test_a_failed_look_can_be_repeated(run):
    run.look(T0)
    run.price(0.05, 0.09)
    run.kalshi.fail = "/orderbook"
    with pytest.raises(OSError):
        run.look(T0 + HOUR)
    run.kalshi.fail = ""
    run.look(T0 + HOUR)
    assert TICKER in run.shots.open


def test_past_prices_stay_within_what_one_call_allows(run):
    run.shots.watch = {f"M{i}": T0 - (i % 40) * 24 * HOUR for i in range(150)}
    run.shots._seen_before(list(run.shots.watch), T0)
    asked = [t for c in run.kalshi.candle_calls for t in c["market_tickers"].split(",")]
    assert sorted(asked) == sorted(run.shots.watch)
    for c in run.kalshi.candle_calls:
        tickers = c["market_tickers"].split(",")
        assert len(tickers) <= 100 and len(tickers) * (c["end_ts"] - c["start_ts"]) / HOUR <= 10_000
        assert all(run.shots.watch[t] >= c["start_ts"] for t in tickers)


# ── Fills and results ────────────────────────────────────────────────────────

@pytest.mark.parametrize("trades, past, reached", [
    ([], False, False),
    ([(0.09, 40, "yes")], False, False),                        # 30.5 ahead of us and our 10: not enough
    ([(0.09, 40, "yes"), (0.09, 0.5, "yes")], False, True),
    ([(0.08, 90, "yes"), (0.09, 90, "no")], False, False),      # cheaper offers, and a seller of YES
    ([(0.10, 1, "yes")], True, True),
])
def test_two_ways_to_count_a_fill(ordered, trades, past, reached):
    for i, trade in enumerate(trades):
        ordered.kalshi.trade(PLACED + 60 + i, *trade)
    ordered.kalshi.trade(PLACED - 60, 0.20, 500)                # before our order
    ordered.kalshi.trade(PLACED + 24 * HOUR + 60, 0.20, 500)    # after we took it back
    ordered.follow(OVER - 60)
    assert not ordered.shots.fills
    ordered.follow(OVER)
    fill = ordered.shots.fills[TICKER]
    assert (fill["past"], fill["reached"]) == (past, reached)


def test_a_market_that_ends_early_stops_the_wait_at_its_close(ordered):
    ordered.kalshi.trade(PLACED + 60, 0.10, 1)
    ordered.end(PLACED + 2 * HOUR, yes_paid=1)
    ordered.follow(PLACED + 2 * HOUR + 60)
    assert TICKER in ordered.shots.open     # Kalshi may still be late with the last trades
    ordered.follow(PLACED + 3 * HOUR)
    assert not ordered.shots.open
    assert ordered.lines("orders.jsonl")[-1]["paid"] == 0


def test_a_restart_picks_up_the_open_order(ordered):
    ordered.kalshi.trade(PLACED + 60, 0.10, 1)
    ordered.restart()
    ordered.follow(OVER)
    ordered.restart()
    ordered.end(PLACED + 90 * HOUR, yes_paid=0)
    ordered.follow(PLACED + 91 * HOUR)
    ordered.restart()
    assert not ordered.shots.open
    assert [line["type"] for line in ordered.lines("orders.jsonl")] == ["wait over", "end"]
    text = el.format_report(ordered.folder)
    assert "Certain fills: 1 finished in 1 events, cost 91.0c, won 100.0%, profit +9.0c per contract, $0.90" in text


def test_dropped_when_the_trades_are_archived(ordered):
    ordered.kalshi.archive[TICKER] = {**ordered.kalshi.markets.pop(), "status": "finalized", "close_time": iso(PLACED + 30 * HOUR),
                                      "settlement_value_dollars": "0.0"}
    ordered.follow(PLACED + 60 * 24 * HOUR)
    assert not ordered.shots.open
    assert "dropped, trades no longer available: 1" in el.format_report(ordered.folder)


def test_margin_counts_one_event_as_one_group():
    alone = [(str(i), (-1.0) ** i) for i in range(20)]
    together = [(str(i // 2 % 2 + i // 4 * 2), (-1.0) ** (i // 2)) for i in range(20)]
    assert el.margin(together) == pytest.approx(el.margin(alone) * 2**0.5, rel=0.05)


def test_maker_fee_is_charged_where_kalshi_has_one():
    order = {"event": "E", "price": 90.0, "fee_rate": 0.0175}
    assert "profit +9.8c" in el.result("x", [(order, 1.0)])     # 10c less 0.16c
