"""
tools/entertainment_longshots.py — practice run of NO orders on entertainment long shots (places nothing)

Watches Kalshi's entertainment markets (Netflix rankings, YouTube views, album sales, awards).
The first time a YES contract costs about 4 to 12c, it "orders" NO at the best NO bid for
24 hours, and holds a filled bet to the end. The rule is in strategy/entertainment_longshots.py.

The questions it answers: would these orders really fill, and do the filled ones make money?

It only reads public data, so it needs no key.

  python tools/entertainment_longshots.py run        # until Ctrl+C
  python tools/entertainment_longshots.py report

Files go to data/entertainment_longshots/ (KALSHI_DATA_DIR). What run says is also in log.txt there.
"""

from __future__ import annotations

import argparse
import contextlib
import http.client
import math
import os
import sys
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config
from kalshi_time import parse_time
from orchestration.instance_lock import acquire_instance_lock
from strategy.entertainment_longshots import MAX_LIFE_DAYS, WAIT_HOURS, is_long_shot, order_price
from tools.favorite_dips import ended_markets
from tools.favorites_shadow import HOUR, append_line, get, read_lines, series_of

CATEGORY = "Entertainment"
CONTRACTS = 10
DAY = 24 * HOUR
QUOTE_BATCH = 200           # markets in one quote call
CANDLE_LIMIT = 9_000        # Kalshi allows 100 markets and 10,000 candles in one call
TRADES_LATE = 2 * 60        # give Kalshi this long to publish the last trades
MAX_GAP = 1.5 * HOUR        # after a longer gap, past prices show whether we missed the first time
LATE_LIMIT = 10 * 60        # an hourly look later than this is skipped
FILLS_NEEDED = 850          # enough to tell the past +1.9c from zero


def practice_dir() -> Path:
    path = Path(config.DATA_DIR) / "entertainment_longshots"
    path.mkdir(parents=True, exist_ok=True)
    return path


def say(text: str) -> None:
    line = f"[longshots] {datetime.now():%b %d %H:%M} {text}"
    with contextlib.suppress(OSError):      # a full disk must not stop the recording
        with (practice_dir() / "log.txt").open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    print(line, flush=True)


def attempt(step: Callable[[], Any]) -> bool:
    try:
        step()
        return True
    except (OSError, ValueError, http.client.HTTPException) as exc:    # no connection, or an answer cut short
        say(f"{exc!r}, will try again")
        return False


def cents(value: Any) -> float:
    return round(100 * float(value or 0), 1)


def quote(market: dict[str, Any]) -> tuple[float, float]:
    return cents(market.get("yes_bid_dollars")), cents(market.get("yes_ask_dollars"))


def seconds(text: str) -> float:
    return parse_time(text).timestamp()


def short_enough(market: dict[str, Any]) -> bool:
    end = market.get("expected_expiration_time")
    return bool(end) and seconds(end) - seconds(market["open_time"]) <= MAX_LIFE_DAYS * DAY


def batches(items: Iterable[str], size: int) -> Iterator[list[str]]:
    items = list(items)
    return (items[i : i + size] for i in range(0, len(items), size))


class LongShots:
    def __init__(self, folder: Path, fetch: Callable[..., dict] = get, now: Callable[[], float] = time.time) -> None:
        self._folder, self._get, self._now = folder, fetch, now
        self.series: dict[str, dict[str, Any]] = {}
        self.watch: dict[str, float] = {}           # ticker -> when it opened
        self._looks: dict[str, tuple[float, float]] = {}    # ticker -> first and last look, with none missed between
        self._created_to = 0.0                      # markets created before this are known
        checks = read_lines(folder / "checks.jsonl")
        self.done = {line["ticker"] for line in checks}
        self.open = {line["order"]["ticker"]: line["order"] for line in checks if line.get("order")}
        self.fills: dict[str, dict[str, Any]] = {}
        for line in read_lines(folder / "orders.jsonl"):
            if line["type"] == "wait over":
                self.fills[line["ticker"]] = line
            else:
                self.open.pop(line["ticker"], None)

    # ── Which markets to watch ───────────────────────────────────────────────

    def _pages(self, path: str, key: str, **params: Any) -> Iterator[dict[str, Any]]:
        cursor = ""
        while True:
            page = self._get(path, **params, **({"cursor": cursor} if cursor else {}))
            yield from page.get(key) or []
            cursor = page.get("cursor") or ""
            if not cursor:
                return

    def _add(self, markets: Iterable[dict[str, Any]]) -> None:
        for market in markets:
            ticker = market["ticker"]
            if series_of(ticker) in self.series and ticker not in self.done and short_enough(market):
                self.watch.setdefault(ticker, seconds(market["open_time"]))

    def load(self) -> None:
        """Every entertainment market that is open or about to open. Takes a few minutes."""
        began = self._now()
        self.update_series()
        for status in ("open", "unopened"):
            events = self._pages("/events", "events", status=status, limit=200)
            for series in sorted({e["series_ticker"] for e in events} & set(self.series)):
                self._add(self._pages("/markets", "markets", status=status, series_ticker=series, limit=1000))
        self._created_to = began

    def update_series(self) -> None:
        self.series = {s["ticker"]: s for s in self._get("/series", category=CATEGORY)["series"]}

    def add_new(self) -> None:
        began = self._now()
        self._add(self._pages("/markets", "markets", min_created_ts=int(self._created_to - 10 * 60),
                              mve_filter="exclude", limit=1000))
        self._created_to = began

    # ── The hourly look ──────────────────────────────────────────────────────

    def look(self, hour: float) -> None:
        """Order every long shot we see for the first time. hour is the full hour we look at."""
        found = []
        for batch in batches(sorted(self.watch), QUOTE_BATCH):
            for market in self._get("/markets", tickers=",".join(batch), limit=1000).get("markets", []):
                ticker, status = market["ticker"], market.get("status")
                if status == "active" and is_long_shot(quote(market)):
                    found.append(market)        # kept apart until it is saved
                elif status == "active":
                    first, last = self._looks.get(ticker, (hour, hour))
                    self._looks[ticker] = (first if hour - last <= MAX_GAP else hour, hour)
                elif status not in ("initialized", "inactive"):
                    self.watch.pop(ticker, None)
        late = self._seen_before([m["ticker"] for m in found if self._missed_some(m["ticker"], hour)], hour)
        for market in found:
            ticker = market["ticker"]
            if ticker in late:
                line = {"ticker": ticker, "at": round(self._now()), "late": True}
            else:
                line = {"ticker": ticker, "at": round(self._now()), "order": self._order(market)}
            append_line(self._folder / "checks.jsonl", line)
            self.done.add(ticker)
            del self.watch[ticker]
            if order := line.get("order"):
                self.open[ticker] = order
                say(f"order  NO {ticker} at {order['price']:g}c, {order['ahead']:g} contracts ahead of us")
        if late:
            say(f"{len(late)} markets were long shots before we first looked, left out")

    def _missed_some(self, ticker: str, hour: float) -> bool:
        """Whether there was a time since it opened when we were not looking."""
        first, last = self._looks.get(ticker, (hour, hour))
        return hour - last > MAX_GAP or first - self.watch[ticker] > MAX_GAP

    def _seen_before(self, tickers: list[str], hour: float) -> set[str]:
        """Those that already were long shots at an earlier full hour, while we were not looking."""
        seen: set[str] = set()
        left = sorted(tickers, key=self.watch.__getitem__)
        while left:
            start = math.floor(self.watch[left[0]])     # the oldest of the batch, so all the others fit too
            batch = left[: max(1, min(100, int(CANDLE_LIMIT / ((hour - start) / HOUR + 2))))]
            left = left[len(batch):]
            answer = self._get("/markets/candlesticks", market_tickers=",".join(batch), start_ts=start,
                               end_ts=int(hour), period_interval=60)
            for market in answer.get("markets", []):
                if any(c["end_period_ts"] < hour and is_long_shot(tuple(
                        cents((c.get(side) or {}).get("close_dollars")) for side in ("yes_bid", "yes_ask")))
                       for c in market.get("candlesticks", [])):
                    seen.add(market["market_ticker"])
        return seen

    def _order(self, market: dict[str, Any]) -> dict[str, Any]:
        price = order_price(quote(market))
        book = self._get(f"/markets/{market['ticker']}/orderbook")
        levels = (book.get("orderbook_fp") or {}).get("no_dollars") or []
        series = self.series[series_of(market["ticker"])]
        fee = series.get("fee_type") == "quadratic_with_maker_fees"
        return {"ticker": market["ticker"], "event": market["event_ticker"], "price": price, "quote": quote(market),
                "ahead": round(sum(float(n) for p, n in levels if abs(cents(p) - price) < 0.05), 2),
                "fee_rate": config.FEE_MAKER_RATE * float(series.get("fee_multiplier") or 1) if fee else 0.0,
                "placed": self._now(), "until": self._now() + WAIT_HOURS * HOUR}

    # ── What happened to our orders ──────────────────────────────────────────

    def follow(self) -> None:
        """After the wait, see whether each order filled. At the end, book the result. Both read
        past data, so nothing is lost if the program was off."""
        if not self.open:
            return
        ended, archived = ended_markets(self._get, self.open)
        for ticker, order in list(self.open.items()):
            until = order["until"]
            if ticker in ended:
                until = min(until, seconds(ended[ticker]["close_time"]))
            if ticker not in self.fills:
                if self._now() < until + TRADES_LATE:
                    continue
                if ticker in archived:
                    self._log("dropped", ticker, why="trades no longer available")
                    del self.open[ticker]
                    continue
                fill = self.fills[ticker] = self._log("wait over", ticker, **self._filled(order, until))
                say(f"wait over  NO {ticker} at {order['price']:g}c: " + (
                    "filled, the price went past our order" if fill["past"] else
                    "probably filled, enough was sold at our price" if fill["reached"] else
                    f"not filled, {fill['sold']:g} sold at our price with {order['ahead']:g} ahead of us"))
            if ticker in ended:
                paid = round(1 - float(ended[ticker]["settlement_value_dollars"]), 4)
                self._log("end", ticker, paid=paid)
                del self.open[ticker]
                say(f"end    NO {ticker} paid {100 * paid:.0f}c")

    def _filled(self, order: dict[str, Any], until: float) -> dict[str, Any]:
        yes_price, sold, past = 100 - order["price"], 0.0, False
        for trade in self._pages("/markets/trades", "trades", ticker=order["ticker"], min_ts=math.ceil(order["placed"]),
                                 max_ts=int(until), limit=1000):
            at = cents(trade["yes_price_dollars"])
            past = past or at > yes_price + 0.05
            # A buyer of YES takes the NO bids, best price first.
            if trade["taker_side"] == "yes" and at > yes_price - 0.05:
                sold += float(trade["count_fp"])
        return {"past": past, "reached": past or sold >= order["ahead"] + CONTRACTS, "sold": round(sold, 2)}

    def _log(self, kind: str, ticker: str, **more: Any) -> dict[str, Any]:
        line = {"type": kind, "ticker": ticker, "at": round(self._now()), **more}
        append_line(self._folder / "orders.jsonl", line)
        return line


def run(minutes: float) -> None:
    folder = practice_dir()
    lock = acquire_instance_lock(folder / "orders")
    if lock is None:
        raise SystemExit("[longshots] Already running in another window.")
    shots = LongShots(folder)
    say(f"Practice only: no real orders. Files in {folder}")
    say("Loading the entertainment markets. This takes a few minutes.")
    stop_at = time.time() + minutes * 60 if minutes else math.inf
    while not attempt(shots.load):
        time.sleep(60)
    say(f"Watching {len(shots.watch)} markets. The first look at prices is at the next full hour.")
    while True:
        attempt(shots.follow)
        hour = (time.time() // HOUR + 1) * HOUR
        if hour >= stop_at:
            time.sleep(max(0.0, stop_at - time.time()))
            return
        time.sleep(max(0.0, hour - 5 * 60 - time.time()))
        attempt(shots.update_series)
        attempt(shots.add_new)
        time.sleep(max(0.0, hour - time.time()))
        looked = False
        while not looked and time.time() < hour + LATE_LIMIT:
            looked = attempt(lambda: shots.look(hour))
            if not looked:
                time.sleep(20)
        say(f"markets watched {len(shots.watch)}, orders and bets open {len(shots.open)}"
            + ("" if looked else ", this hour was missed"))


# ── Report ───────────────────────────────────────────────────────────────────

def margin(values: list[tuple[str, float]]) -> float:
    """95% margin of the mean. Markets of one event win or lose together, so they count as a group."""
    mean = sum(v for _, v in values) / len(values)
    groups: dict[str, float] = defaultdict(float)
    for event, value in values:
        groups[event] += value - mean
    return 1.96 * math.sqrt(sum(g * g for g in groups.values()) * len(groups) / (len(groups) - 1)) / len(values)


def result(name: str, rows: list[tuple[dict[str, Any], float]]) -> str:
    """rows: (our order, what NO paid in dollars)."""
    if not rows:
        return f"{name}: none finished yet"
    n = len(rows)
    profits = [(o["event"], 100 * paid - o["price"] - 100 * o["fee_rate"] * (p := o["price"] / 100) * (1 - p))
               for o, paid in rows]
    mean = sum(v for _, v in profits) / n
    text = (f"{name}: {n} finished in {len({e for e, _ in profits})} events, cost {sum(o['price'] for o, _ in rows) / n:.1f}c, "
            f"won {100 * sum(paid for _, paid in rows) / n:.1f}%, profit {mean:+.1f}c per contract")
    if len({e for e, _ in profits}) >= 10:
        text += f" (+/-{margin(profits):.1f})"
    return text + f", {'-' if mean < 0 else ''}${abs(mean) * n * CONTRACTS / 100:,.2f} at {CONTRACTS} contracts each"


def format_report(folder: Path) -> str:
    checks, lines = read_lines(folder / "checks.jsonl"), read_lines(folder / "orders.jsonl")
    orders = {c["order"]["ticker"]: c["order"] for c in checks if c.get("order")}
    fills = {line["ticker"]: line for line in lines if line["type"] == "wait over"}
    paid = {line["ticker"]: line["paid"] for line in lines if line["type"] == "end"}
    dropped = sum(line["type"] == "dropped" for line in lines)

    def finished(wanted: Callable[[dict[str, Any]], bool]) -> list[tuple[dict[str, Any], float]]:
        return [(orders[t], paid[t]) for t, f in fills.items() if t in paid and wanted(f)]

    past = sum(f["past"] for f in fills.values())
    reached = sum(f["reached"] for f in fills.values())
    held = sum(orders[t]["price"] for t, f in fills.items() if f["reached"] and t not in paid) * CONTRACTS / 100
    certain = finished(lambda f: f["past"])
    return "\n".join([
        f"Orders placed: {len(orders)}   still waiting to fill: {len(orders) - len(fills) - dropped}   "
        f"left out, long shots before we first looked: {sum(bool(c.get('late')) for c in checks)}"
        + (f"   dropped, trades no longer available: {dropped}" if dropped else ""),
        f"Of {len(fills)} orders whose wait is over:",
        f"  {past} filled for certain: the price went past our order",
        f"  {reached - past} more probably filled: everyone ahead of us and our {CONTRACTS} contracts were sold",
        f"  {len(fills) - reached} not filled",
        f"Money a real account would have in open bets now: ${held:,.2f}",
        "",
        result("Certain fills", certain),
        result("Certain and probable fills", finished(lambda f: f["reached"])),
        result("Not filled, had we got them", finished(lambda f: not f["reached"])),
        result("All orders, had every one filled", finished(lambda f: True)),
        "",
        f"{len(certain):,} of {FILLS_NEEDED} certain fills needed. Do not judge the profit before then. "
        "Past markets: +1.9c (+/-2.4) on certain fills, 37% of orders.",
    ])


def main() -> None:
    parser = argparse.ArgumentParser(description="Practice run of NO orders on entertainment long shots. Places nothing.")
    commands = parser.add_subparsers(dest="command", required=True)
    runner = commands.add_parser("run", help="find long shots and follow practice orders")
    runner.add_argument("--minutes", type=float, default=0, help="stop after this long (default: until Ctrl+C)")
    commands.add_parser("report", help="show the results so far")
    args = parser.parse_args()
    if args.command == "report":
        print(format_report(practice_dir()))
        return
    try:
        run(args.minutes)
        say("finished")
    except KeyboardInterrupt:
        say("stopped with Ctrl+C")
    except Exception as exc:
        say(f"CRASHED: {exc!r}")
        raise


if __name__ == "__main__":
    main()
