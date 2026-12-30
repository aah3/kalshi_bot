"""
tools/favorites_shadow.py — practice record of buying heavy favorites (places nothing)

Question it answers: do game winner favorites at 90c or more really win more often
than their price says, by enough to pay the spread and the fee?

The rule is fixed here, before any result is known. Do not change it while recording:
  1. Look once per game, before it starts (see CHECK_BEFORE).
  2. Take the side of a game winner market whose bid-ask middle is 90c or more,
     if the spread is 10c or less.
  3. Buy at the ask, pay the fee, hold to the end.
Tennis at 95c or more is also reported on its own.

It only reads public data, so it needs no key.

  python tools/favorites_shadow.py record                 # until Ctrl+C
  python tools/favorites_shadow.py report

Files go to data/favorites/ (KALSHI_DATA_DIR).
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config
from kalshi_time import parse_time

MIN_MIDDLE = 0.90
TENNIS_MIDDLE = 0.95
MAX_SPREAD = 0.10
FEE_RATE = 0.07
# About how many trades it takes to tell the past profit (+0.6c, tennis +2.3c) from zero.
GAMES_NEEDED = 4500
TENNIS_NEEDED = 500

# Every game winner series in the past data.
SERIES = (
    "KXNBAGAME KXWNBAGAME KXNCAAMBGAME KXNCAAWBGAME KXEUROLEAGUEGAME KXCBAGAME KXNFLGAME KXNCAAFGAME "
    "KXNHLGAME KXMLBGAME KXATPMATCH KXWTAMATCH KXATPCHALLENGERMATCH KXWTACHALLENGERMATCH KXITFMATCH "
    "KXITFWMATCH KXUFCFIGHT KXBOXING KXCS2GAME KXLOLGAME KXVALORANTGAME KXDOTA2GAME KXT20MATCH KXWT20MATCH "
    "KXODIMATCH KXEPLGAME KXLALIGAGAME KXSERIEAGAME KXBUNDESLIGAGAME KXLIGUE1GAME KXUCLGAME KXUELGAME "
    "KXUECLGAME KXMLSGAME KXLIGAMXGAME KXBRASILEIROGAME KXARGPREMDIVGAME KXEFLCHAMPIONSHIPGAME "
    "KXLIGAPORTUGALGAME KXSUPERLIGGAME KXSAUDIPLGAME"
).split()
TENNIS = re.compile(r"KX(ATP|WTA|ITF)")
# Kalshi gives an expected end, not a start. For these sports it is only a rough guess.
NO_START_TIME = re.compile(r"KX(ATP|WTA|ITF|UFC|BOX|CS2|LOL|VALO|DOTA|T20|WT20|ODI)")
HOUR = 3600.0

LIST_EVERY = 15 * 60.0
SETTLE_EVERY = HOUR
LATE_LIMIT = 10 * 60.0      # a check later than this is skipped, so every price is from the same moment


def shadow_dir() -> Path:
    path = Path(config.DATA_DIR) / "favorites"
    path.mkdir(parents=True, exist_ok=True)
    return path


def get(path: str, **params: Any) -> dict[str, Any]:
    """Public Kalshi data. GET is the only thing this file can do."""
    url = config.PROD_BASE_URL + path + ("?" + urllib.parse.urlencode(params) if params else "")
    for attempt in range(40):      # up to two minutes: Kalshi limits requests per connection
        try:
            with urllib.request.urlopen(url, timeout=20) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as exc:
            if exc.code != 429 and exc.code < 500:
                raise
            time.sleep(min(0.3 * 1.3**attempt, 3))
    raise OSError(f"Kalshi kept refusing {path}")


# ── The rule ─────────────────────────────────────────────────────────────────

def series_of(ticker: str) -> str:
    return ticker.split("-")[0]


def check_time(market: dict[str, Any]) -> float | None:
    """When to look: about 30 minutes before the start, or 9 hours before the
    expected end where the start is unknown. Same moments as in the past data."""
    end = market.get("occurrence_datetime") or market.get("expected_expiration_time")
    if not end:
        return None
    hours = 9.0 if NO_START_TIME.match(market["ticker"]) else 3.5
    return parse_time(end).timestamp() - hours * HOUR


def pick(markets: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The practice trades in one game, from that game's winner markets."""
    picks = []
    for market in markets:
        bid, ask = float(market.get("yes_bid_dollars") or 0), float(market.get("yes_ask_dollars") or 0)
        if not 0 < bid < ask < 1 or round(ask - bid, 4) > MAX_SPREAD:
            continue
        middle = round((bid + ask) / 2, 4)
        if middle >= MIN_MIDDLE:
            picks.append({"ticker": market["ticker"], "side": "yes", "middle": middle, "price": ask})
        elif round(1 - middle, 4) >= MIN_MIDDLE:
            picks.append({"ticker": market["ticker"], "side": "no", "middle": round(1 - middle, 4),
                          "price": round(1 - bid, 4)})
    if len(markets) == 2:   # YES on one team and NO on the other are the same bet
        picks = sorted(picks, key=lambda p: p["side"] != "yes")[:1]
    return picks


def on_offer(book: dict[str, Any], side: str, price: float) -> list[float]:
    """Contracts for sale at our price, and up to 1c and 2c above it."""
    # Buying YES at 93c is matched with a NO bid at 7c, and the other way round.
    levels = (book.get("orderbook_fp") or {}).get("no_dollars" if side == "yes" else "yes_dollars") or []
    return [round(sum(float(q) for p, q in levels if 1 - float(p) <= price + extra + 1e-6), 2)
            for extra in (0.0, 0.01, 0.02)]


def profit(price: float, payout: float) -> float:
    return payout - price - FEE_RATE * price * (1 - price)


# ── Recording ────────────────────────────────────────────────────────────────

def read_lines(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    lines = []
    for text in path.read_text(encoding="utf-8").splitlines():
        try:
            lines.append(json.loads(text))
        except json.JSONDecodeError:
            continue    # half-written line after a crash
    return lines


def append_line(path: Path, line: dict[str, Any]) -> None:
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(line, separators=(",", ":")) + "\n")


class Recorder:
    series = SERIES

    def __init__(self, folder: Path, fetch: Callable[..., dict] = get, now: Callable[[], float] = time.time) -> None:
        self._folder, self._get, self._now = folder, fetch, now
        self._done = {line["event"] for line in read_lines(folder / "checks.jsonl")}
        self.waiting: dict[str, float] = {}     # event -> when to look at it
        self.checked = self.picked = self.missed = 0

    def list_games(self) -> None:
        for series in self.series:
            cursor = ""
            while True:
                page = self._get("/markets", status="open", series_ticker=series, limit=1000,
                                 **({"cursor": cursor} if cursor else {}))
                for market in page.get("markets", []):
                    event, due = market["event_ticker"], check_time(market)
                    if due is None or event in self._done:
                        continue
                    # A game whose moment passed before we first saw it was never ours to check.
                    if event in self.waiting or self._now() <= due + LATE_LIMIT:
                        self.waiting[event] = due
                cursor = page.get("cursor") or ""
                if not cursor:
                    break

    def check_due(self) -> None:
        for event, due in sorted(self.waiting.items(), key=lambda item: item[1]):
            if due > self._now():
                return
            try:
                self._check(event)
            except (OSError, ValueError) as exc:    # one bad game must not hold up the rest
                print(f"[favorites] {event}: {exc!r}", flush=True)
                if self._now() > due + LATE_LIMIT:
                    self._save({"event": event, "at": round(self._now()), "missed": True})

    def _check(self, event: str) -> None:
        markets = self._get("/markets", event_ticker=event, limit=1000).get("markets", [])
        times = [t for t in map(check_time, markets) if t is not None]
        if times and min(times) > self._now() + 60:     # the game was moved later
            self.waiting[event] = min(times)
            return
        line: dict[str, Any] = {"event": event, "at": round(self._now())}
        if not times or self._now() > min(times) + LATE_LIMIT:
            line["missed"] = True
        else:
            line.update(self._decide(markets))
        self._save(line)

    def _decide(self, markets: list[dict[str, Any]]) -> dict[str, Any]:
        """What to save about a game we looked at on time."""
        picks = pick([m for m in markets if m.get("status") == "active"])
        for trade in picks:
            book = self._get(f"/markets/{trade['ticker']}/orderbook")
            trade["on_offer"] = on_offer(book, trade["side"], trade["price"])
        return {"quotes": {m["ticker"]: [float(m.get("yes_bid_dollars") or 0), float(m.get("yes_ask_dollars") or 0)]
                           for m in markets}, "picks": picks}

    def _save(self, line: dict[str, Any]) -> None:
        append_line(self._folder / "checks.jsonl", line)
        self._done.add(line["event"])
        del self.waiting[line["event"]]
        self.missed += bool(line.get("missed"))
        self.checked += not line.get("missed")
        self.picked += len(line.get("picks", []))


def settle(folder: Path, fetch: Callable[..., dict] = get) -> None:
    """Save the result of each practice trade once Kalshi has paid it out."""
    known = {line["ticker"] for line in read_lines(folder / "results.jsonl")}
    open_trades = sorted({t["ticker"] for line in read_lines(folder / "checks.jsonl") for t in line.get("picks", [])} - known)
    for i in range(0, len(open_trades), 50):
        batch = open_trades[i : i + 50]
        markets = fetch("/markets", tickers=",".join(batch), limit=1000).get("markets", [])
        for ticker in set(batch) - {m["ticker"] for m in markets}:     # Kalshi archives games after some weeks
            try:
                markets.append(fetch(f"/historical/markets/{ticker}")["market"])
            except urllib.error.HTTPError:
                print(f"[favorites] no result found for {ticker}")
        for market in markets:
            if market.get("status") == "finalized" and market.get("settlement_value_dollars"):
                append_line(folder / "results.jsonl",
                            {"ticker": market["ticker"], "yes_paid": float(market["settlement_value_dollars"])})


def record(minutes: float) -> None:
    folder = shadow_dir()
    recorder = Recorder(folder)
    print(f"[favorites] Recording to {folder}. Practice only: no orders.", flush=True)
    stop_at = time.monotonic() + minutes * 60 if minutes else math.inf
    next_list = next_settle = 0.0
    while time.monotonic() < stop_at:
        began = time.monotonic()
        try:
            if began >= next_list:
                recorder.list_games()
                next_list = began + LIST_EVERY
                upcoming = min(recorder.waiting.values(), default=None)
                print(f"[favorites] {datetime.now():%b %d %H:%M} games waiting {len(recorder.waiting)}, "
                      f"checked {recorder.checked}, practice trades {recorder.picked}, missed {recorder.missed}"
                      + (f", next check {datetime.fromtimestamp(upcoming):%b %d %H:%M}" if upcoming else ""), flush=True)
            recorder.check_due()
            if began >= next_settle:
                settle(folder)
                next_settle = began + SETTLE_EVERY
        except (OSError, ValueError) as exc:    # no connection, or an answer cut short
            print(f"[favorites] {exc!r}, trying again in a minute", flush=True)
        time.sleep(max(0.0, min(60 - (time.monotonic() - began), stop_at - time.monotonic())))


# ── Report ───────────────────────────────────────────────────────────────────

def average_with_range(by_game: dict[str, list[float]]) -> tuple[float, float | None]:
    """Average per trade and its 95% range. Trades in one game count as one draw."""
    n, games = sum(map(len, by_game.values())), len(by_game)
    mean = sum(map(sum, by_game.values())) / n
    if games < 10:
        return mean, None
    spread = sum((sum(v) - mean * len(v)) ** 2 for v in by_game.values()) * games / (games - 1)
    return mean, 1.96 * math.sqrt(spread) / n


def describe(name: str, trades: list[dict[str, Any]], paid: dict[str, float], needed: int) -> list[str]:
    lines = ["", f"{name}: {len(trades)} practice trades"]
    if not trades:
        return lines
    for text, i in (("at our price", 0), ("up to 1c more", 1), ("up to 2c more", 2)):
        sizes = sorted(t["on_offer"][i] for t in trades)
        lines.append(f"  contracts on offer {text}: usually {sizes[len(sizes) // 2]:,.0f}, "
                     f"a quarter of the time under {sizes[len(sizes) // 4]:,.0f}")
    settled = [t for t in trades if t["ticker"] in paid]
    if not settled:
        return lines + ["  none settled yet"]
    by_game = defaultdict(list)
    payouts = []
    for t in settled:
        payouts.append(paid[t["ticker"]] if t["side"] == "yes" else 1 - paid[t["ticker"]])
        by_game[t["event"]].append(profit(t["price"], payouts[-1]))
    mean, error = average_with_range(by_game)
    n = len(settled)
    shown = "too few games for a range" if not error else f"+/- {100 * error:.1f}c"
    return lines + [
        f"  settled {n}: middle price {100 * sum(t['middle'] for t in settled) / n:.1f}c, "
        f"paid {100 * sum(t['price'] for t in settled) / n:.1f}c, won {100 * sum(payouts) / n:.1f}%, "
        f"lost {sum(p < 0.5 for p in payouts)}",
        f"  profit after the fee: {100 * mean:+.1f}c per contract, {shown}",
        f"  {n:,} of about {needed:,} trades needed. Do not judge it before then.",
    ]


def format_report(checks: list[dict[str, Any]], results: list[dict[str, Any]]) -> str:
    games = {line["event"]: line for line in checks}
    paid = {line["ticker"]: line["yes_paid"] for line in results}
    trades = [{**t, "event": e} for e, line in games.items() for t in line.get("picks", [])]
    missed = sum(1 for line in games.values() if line.get("missed"))
    lines = [f"Games checked: {len(games) - missed}   missed because the recorder was off or late: {missed}"]
    lines += describe("All game winner favorites at 90c or more", trades, paid, GAMES_NEEDED)
    tennis = [t for t in trades if TENNIS.match(t["ticker"]) and t["middle"] >= TENNIS_MIDDLE]
    lines += describe("Tennis favorites at 95c or more (also counted above)", tennis, paid, TENNIS_NEEDED)
    return "\n".join(lines)


def report() -> None:
    folder = shadow_dir()
    settle(folder)
    print(format_report(read_lines(folder / "checks.jsonl"), read_lines(folder / "results.jsonl")))


def main() -> None:
    parser = argparse.ArgumentParser(description="Practice record of buying heavy favorites. Places nothing.")
    commands = parser.add_subparsers(dest="command", required=True)
    rec = commands.add_parser("record", help="check each game once before it starts")
    rec.add_argument("--minutes", type=float, default=0, help="stop after this long (default: until Ctrl+C)")
    commands.add_parser("report", help="show the practice trades so far")
    args = parser.parse_args()
    try:
        record(args.minutes) if args.command == "record" else report()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
