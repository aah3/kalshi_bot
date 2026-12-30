"""
tools/underdog_bids.py — practice run of the bids against popular favorites (places nothing)

Finds games where a 50 to 70c favorite has won 80% or more of its games as favorite,
"bids" for the underdog in the last 30 minutes before the start, and holds a filled bet
to the end. The rule is in strategy/underdog_bids.py.

The question it answers: would these bids really fill? It writes down how many contracts
wait ahead of ours, then counts how many are sold at our price before the start.

It only reads public data, so it needs no key.

  python tools/underdog_bids.py run        # until Ctrl+C
  python tools/underdog_bids.py report

Files go to data/underdog_bids/ (KALSHI_DATA_DIR). What run says is also in log.txt there.
"""

from __future__ import annotations

import argparse
import contextlib
import http.client
import math
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config
from orchestration.instance_lock import acquire_instance_lock
from strategy.underdog_bids import bid_price, choose
from tools import team_records
from tools.favorite_dips import ended_markets, lowest_price
from tools.favorites_shadow import HOUR, LIST_EVERY, Recorder, append_line, check_time, get, read_lines

SPORTS = ("NBA", "NCAAMB", "NCAAWB", "NHL", "NFL")     # as in the Sunday check
CONTRACTS = 10
BID_FOR = 30 * 60           # from the check to the start
PRICES_LATE = 2 * 60        # give Kalshi this long after the start to publish the last trades
RECORDS_EVERY = 3 * HOUR
RECORDS_TOO_OLD = 24 * HOUR
FILLS_NEEDED = 455          # set with the rule: enough to tell the past +4.5c from zero


def practice_dir() -> Path:
    path = Path(config.DATA_DIR) / "underdog_bids"
    path.mkdir(parents=True, exist_ok=True)
    return path


def say(text: str) -> None:
    line = f"[bids] {datetime.now():%b %d %H:%M} {text}"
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


def quote(market: dict[str, Any]) -> tuple[float, float]:
    return tuple(round(100 * float(market.get(f"yes_{side}_dollars") or 0), 1) for side in ("bid", "ask"))


def sport_of(event: str) -> str:
    return event.split("-")[0][len("KX"):-len("GAME")]


def profit_cents(price: float, paid: float) -> float:
    """Per contract, after the maker fee. paid is in dollars."""
    p = price / 100
    return 100 * (paid - p - config.FEE_MAKER_RATE * p * (1 - p))


class Bidder(Recorder):
    """Looks at each game once (Recorder does the timing), then follows the practice bids."""

    series = tuple(f"KX{sport}GAME" for sport in SPORTS)

    def __init__(self, folder: Path, fetch: Callable[..., dict] = get, now: Callable[[], float] = time.time) -> None:
        super().__init__(folder, fetch, now)
        self.records_at: dict[str, float] = {}      # sport -> when its finished games were last fetched
        self.open = {line["bid"]["ticker"]: line["bid"] for line in read_lines(folder / "checks.jsonl") if line.get("bid")}
        self.fills: dict[str, dict[str, Any]] = {}
        for line in read_lines(folder / "bids.jsonl"):
            if line["type"] == "start":
                self.fills[line["ticker"]] = line
            else:
                self.open.pop(line["ticker"], None)

    def update_records(self, sport: str) -> None:
        new = team_records.update(sport, self._folder, self._get)
        self.records_at[sport] = self._now()
        if new:
            say(f"{sport}: {new} finished games added to the team records")

    # Recorder calls these two for each game that is due.
    def _decide(self, markets: list[dict[str, Any]]) -> dict[str, Any]:
        sides = team_records.home_and_away(markets)
        if not sides or any(m.get("status") != "active" for m in sides):
            return {}
        event, sport = markets[0]["event_ticker"], sport_of(markets[0]["event_ticker"])
        if self._now() - self.records_at.get(sport, 0) > RECORDS_TOO_OLD:
            raise OSError(f"{sport} team records are not up to date yet")
        games = team_records.read_games(self._folder / f"{sport}.jsonl")
        records = team_records.build(games, team_records.SEASON_START[sport], before=team_records.game_day(event))
        home, away = sides
        teams = choose(home["yes_sub_title"], away["yes_sub_title"], quote(home), records)
        if not teams:
            return {}
        market = next(m for m in sides if m["yes_sub_title"] == teams[1])
        price = bid_price(quote(market))
        if price is None:
            return {}
        book = self._get(f"/markets/{market['ticker']}/orderbook")
        levels = (book.get("orderbook_fp") or {}).get("yes_dollars") or []
        ahead = sum(float(n) for p, n in levels if abs(100 * float(p) - price) < 0.05)
        bid, ask = quote(market)
        return {"bid": {"ticker": market["ticker"], "underdog": teams[1], "favorite": teams[0], "price": price,
                        "best_bid": bid, "ask": ask, "ahead": round(ahead, 2), "placed": self._now(),
                        "start": check_time(market) + BID_FOR}}

    def _save(self, line: dict[str, Any]) -> None:
        super()._save(line)
        if bid := line.get("bid"):
            self.open[bid["ticker"]] = bid
            say(f"bid    {bid['underdog']} against {bid['favorite']} at {bid['price']:g}c, {bid['ahead']:g} contracts ahead of us")

    def _log(self, kind: str, ticker: str, **more: Any) -> dict[str, Any]:
        line = {"type": kind, "ticker": ticker, "at": round(self._now()), **more}
        append_line(self._folder / "bids.jsonl", line)
        return line

    def follow_bids(self) -> None:
        """At the start, see whether each bid filled. At the end, book the result. Both read
        past prices, so nothing is lost if the program was off."""
        started = [b for b in self.open.values() if self._now() >= b["start"] + PRICES_LATE]
        if not started:
            return
        ended, archived = ended_markets(self._get, [b["ticker"] for b in started])
        for bid in started:
            ticker = bid["ticker"]
            if ticker not in self.fills:
                if ticker in archived:
                    self._log("dropped", ticker, why="prices no longer available")
                    del self.open[ticker]
                    continue
                self.fills[ticker] = self._log("start", ticker, **self._filled(bid))
                fill = self.fills[ticker]
                say(f"start  {bid['underdog']} at {bid['price']:g}c: " + (
                    "filled, the price went below our bid" if fill["below"] else
                    "probably filled, enough was sold at our price" if fill["reached"] else
                    f"not filled, {fill['sold']:g} sold at our price with {bid['ahead']:g} ahead of us"))
            if ticker in ended:
                paid = float(ended[ticker]["settlement_value_dollars"])
                self._log("end", ticker, paid=paid)
                del self.open[ticker]
                say(f"end    {bid['underdog']} paid {100 * paid:.0f}c")

    def _filled(self, bid: dict[str, Any]) -> dict[str, Any]:
        begin, end = math.ceil(bid["placed"]), int(bid["start"])
        reply = self._get("/markets/candlesticks", market_tickers=bid["ticker"], start_ts=begin, end_ts=end, period_interval=1)
        # Skip the minute we bid in: its low may be from before the bid.
        below = any(lowest_price(c, "yes") < bid["price"] for m in reply.get("markets", []) for c in m.get("candlesticks", [])
                    if c["end_period_ts"] - 60 >= bid["placed"] and c["end_period_ts"] <= end)
        sold, cursor = 0.0, ""
        while True:
            page = self._get("/markets/trades", ticker=bid["ticker"], min_ts=begin, max_ts=end, limit=1000,
                             **({"cursor": cursor} if cursor else {}))
            # A buyer of NO takes the YES bids, best price first.
            sold += sum(float(t["count_fp"]) for t in page.get("trades", [])
                        if t["taker_side"] == "no" and 100 * float(t["yes_price_dollars"]) < bid["price"] + 0.05)
            cursor = page.get("cursor") or ""
            if not cursor or not page.get("trades"):
                break
        return {"below": below, "reached": below or sold >= bid["ahead"] + CONTRACTS, "sold": round(sold, 2)}


def run(minutes: float) -> None:
    folder = practice_dir()
    lock = acquire_instance_lock(folder / "bids")
    if lock is None:
        raise SystemExit("[bids] Already running in another window.")
    bidder = Bidder(folder)
    say(f"Practice only: no real orders. Files in {folder}")
    say("Loading this season's finished games. The first time takes 10 to 20 minutes.")
    stop_at = time.monotonic() + minutes * 60 if minutes else math.inf
    next_records = dict.fromkeys(SPORTS, 0.0)
    next_list = 0.0
    while time.monotonic() < stop_at:
        began = time.monotonic()
        attempt(bidder.follow_bids)
        attempt(bidder.check_due)
        for sport in SPORTS:
            if time.monotonic() >= next_records[sport]:
                done = attempt(lambda: bidder.update_records(sport))
                next_records[sport] = time.monotonic() + (RECORDS_EVERY if done else 60)
                attempt(bidder.check_due)       # a long update must not make us late for a game
        if began >= next_list and attempt(bidder.list_games):
            next_list = began + LIST_EVERY
            upcoming = min(bidder.waiting.values(), default=None)
            say(f"games ahead {len(bidder.waiting)}, bids and bets open {len(bidder.open)}"
                + (f", next game check {datetime.fromtimestamp(upcoming):%b %d %H:%M}" if upcoming else ""))
        time.sleep(max(0.0, min(60 - (time.monotonic() - began), stop_at - time.monotonic())))


def result(name: str, rows: list[tuple[float, float]]) -> str:
    """rows: (our price in cents, what the underdog paid in dollars)."""
    if not rows:
        return f"{name}: none finished yet"
    profits = [profit_cents(*row) for row in rows]
    n, mean = len(rows), sum(profits) / len(rows)
    text = (f"{name}: {n} finished, paid {sum(p for p, _ in rows) / n:.1f}c on average, won {100 * sum(w for _, w in rows) / n:.0f}%, "
            f"profit {mean:+.1f}c per contract")
    if n >= 10:
        text += f" (+/-{1.96 * math.sqrt(sum((x - mean) ** 2 for x in profits) / (n - 1) / n):.1f})"
    return text + f", {'-' if mean < 0 else ''}${abs(sum(profits)) * CONTRACTS / 100:,.2f} at {CONTRACTS} contracts each"


def format_report(folder: Path) -> str:
    checks, lines = read_lines(folder / "checks.jsonl"), read_lines(folder / "bids.jsonl")
    bids = {c["bid"]["ticker"]: c["bid"] for c in checks if c.get("bid")}
    starts = {line["ticker"]: line for line in lines if line["type"] == "start"}
    paid = {line["ticker"]: line["paid"] for line in lines if line["type"] == "end"}
    dropped = sum(line["type"] == "dropped" for line in lines)
    missed = sum(bool(c.get("missed")) for c in checks)

    def finished(wanted: Callable[[dict[str, Any]], bool]) -> list[tuple[float, float]]:
        return [(bids[t]["price"], paid[t]) for t, s in starts.items() if t in paid and wanted(s)]

    below = sum(s["below"] for s in starts.values())
    reached = sum(s["reached"] for s in starts.values())
    text = [
        f"Games checked: {len(checks) - missed}   missed because the program was off or late: {missed}",
        f"Bids placed: {len(bids)}   waiting for the start: {len(bids) - len(starts) - dropped}"
        + (f"   dropped, prices no longer available: {dropped}" if dropped else ""),
        f"Of {len(starts)} bids that reached the start:",
        f"  {below} filled for certain: the price went below our bid",
        f"  {reached - below} more probably filled: everyone ahead of us and our {CONTRACTS} contracts were sold",
        f"  {len(starts) - reached} not filled",
        "",
        result("Certain fills", finished(lambda s: s["below"])),
        result("Certain and probable fills", finished(lambda s: s["reached"])),
        result("Not filled, had we got them", finished(lambda s: not s["reached"])),
        "",
        f"{len(finished(lambda s: s['below'])):,} of {FILLS_NEEDED} certain fills needed. Do not judge the profit before then. "
        "Past games: +4.7c (+/-4.7).",
    ]
    return "\n".join(text)


def main() -> None:
    parser = argparse.ArgumentParser(description="Practice run of the bids against popular favorites. Places nothing.")
    commands = parser.add_subparsers(dest="command", required=True)
    runner = commands.add_parser("run", help="find games and follow practice bids")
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
