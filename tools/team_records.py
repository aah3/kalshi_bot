"""
tools/team_records.py — each team's season record next to today's Kalshi price (places nothing)

For every team: wins and losses this season, how often it was the favorite before the
game and how often it then won, the same as underdog, and whether it wins more or less
than its prices said. Everything comes from Kalshi's own finished game markets, so it
only reads public data and needs no key.

  python tools/team_records.py update --sport NBA      # fetch finished games (first run takes minutes)
  python tools/team_records.py teams  --sport NBA      # every team's record
  python tools/team_records.py games  --sport NBA      # upcoming games, both teams side by side

Read docs/TEAM_RECORDS.md first: on past games these records did not predict better
than the price. This is for information and research, not a buy signal.

Files go to data/team_records/ (KALSHI_DATA_DIR).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config
from tools.favorites_shadow import get

# First day of the current regular season: set a new date each season. Earlier games (preseason, last season) are left out.
SEASON_START = {
    "NBA": "2026-10-20", "WNBA": "2026-05-08", "NCAAMB": "2026-11-01", "NCAAWB": "2026-11-01",
    "NHL": "2026-09-29", "NFL": "2026-09-09", "NCAAF": "2026-08-20", "MLB": "2026-03-25",
}
MONTHS = {m: i for i, m in enumerate("JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split(), 1)}
# Kalshi lists the expected end, about 3 hours after the start. The price is read 30 minutes before the start.
PRICE_BEFORE_END = int(3.5 * 3600)
PRICE_WINDOW = 4 * 3600
MAX_SPREAD = 10.0
BATCH = 25


def records_dir() -> Path:
    folder = Path(config.DATA_DIR) / "team_records"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def timestamp(text: str) -> int:
    return int(datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp())


def game_day(event: str) -> str:
    """KXNBAGAME-26DEC25DENGSW -> 2026-12-25"""
    code = event.split("-")[1]
    return date(2000 + int(code[:2]), MONTHS[code[2:5]], int(code[5:7])).isoformat()


def home_and_away(markets: list[dict[str, Any]]) -> tuple[dict, dict] | None:
    """The event name lists the visitor first: 26DEC25DENGSW is Denver at Golden State."""
    if len(markets) != 2:
        return None
    teams = re.sub(r"^\d{4}(?=[A-Z])", "", markets[0]["event_ticker"].split("-")[1][7:])   # MLB adds the start time
    for home, away in (markets, markets[::-1]):
        if teams == away["ticker"].rsplit("-", 1)[1] + home["ticker"].rsplit("-", 1)[1]:
            return home, away
    return None


def pages(fetch: Callable[..., dict], path: str, **params: Any) -> Iterable[dict[str, Any]]:
    while True:
        page = fetch(path, limit=1000, **params)
        yield from page.get("markets", [])
        if not page.get("cursor"):
            return
        params["cursor"] = page["cursor"]


def last_quote(candles: list[dict[str, Any]], until: int) -> tuple[float, float] | None:
    """Closing bid and ask in cents of the last minute up to `until`."""
    def close(candle: dict[str, Any], side: str) -> float | None:
        quote = candle.get(side) or {}
        value = quote.get("close_dollars", quote.get("close"))
        return None if value is None else round(float(value) * 100, 1)

    for candle in reversed(candles):
        bid, ask = close(candle, "yes_bid"), close(candle, "yes_ask")
        if candle["end_period_ts"] <= until and bid is not None and ask is not None:
            return (bid, ask) if 0 < bid < ask < 100 and ask - bid <= MAX_SPREAD else None
    return None


def read_games(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    games = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            games.append(json.loads(line))
        except ValueError:      # a line cut off by a stop
            continue
    return games


def update(sport: str, folder: Path, fetch: Callable[..., dict] = get) -> int:
    """Append every finished game of this season that is not on file yet."""
    path = folder / f"{sport}.jsonl"
    known = {game["event"] for game in read_games(path)}
    events: dict[str, dict[str, dict]] = defaultdict(dict)
    old = set()
    for source, params in (("/historical/markets", {}), ("/markets", {"status": "settled"})):
        for market in pages(fetch, source, series_ticker=f"KX{sport}GAME", **params):
            event = market["event_ticker"]
            if event in known or game_day(event) < SEASON_START[sport]:
                continue
            events[event][market["ticker"]] = market
            (old.add if source.startswith("/historical") else old.discard)(event)

    todo = []
    for event, markets in events.items():
        sides = home_and_away(list(markets.values()))
        if not sides or {m["result"] for m in sides} != {"yes", "no"}:     # postponed games pay a fair price
            continue
        end = sides[0].get("occurrence_datetime") or sides[0].get("expected_expiration_time")
        todo.append((timestamp(end) - PRICE_BEFORE_END if end else 0, event, *sides))
    todo.sort(key=lambda item: item[:2])

    with path.open("a", encoding="utf-8") as out:
        def save(until: int, event: str, home: dict, away: dict, candles: list[dict]) -> None:
            quote = last_quote(candles, until)
            out.write(json.dumps({
                "event": event, "day": game_day(event), "home": home["yes_sub_title"], "away": away["yes_sub_title"],
                "home_won": home["result"] == "yes", "bid": quote and quote[0], "ask": quote and quote[1]}) + "\n")
            out.flush()

        recent = [item for item in todo if item[1] not in old]
        while recent:
            batch = [item for item in recent[:BATCH] if item[0] - recent[0][0] < 3600]
            recent = recent[len(batch):]
            reply = fetch("/markets/candlesticks", market_tickers=",".join(item[2]["ticker"] for item in batch),
                          start_ts=batch[0][0] - PRICE_WINDOW, end_ts=batch[-1][0], period_interval=1)
            candles = {m["market_ticker"]: m["candlesticks"] for m in reply.get("markets", [])}
            for item in batch:
                save(*item, candles.get(item[2]["ticker"], []))
        for item in (item for item in todo if item[1] in old):
            try:
                reply = fetch(f"/historical/markets/{item[2]['ticker']}/candlesticks",
                              start_ts=item[0] - PRICE_WINDOW, end_ts=item[0], period_interval=1)
            except urllib.error.HTTPError as exc:
                if exc.code != 404:
                    raise
                reply = {}
            save(*item, reply.get("candlesticks", []))
    return len(todo)


@dataclass
class Record:
    """One team's season, built game by game."""

    results: list[bool] = field(default_factory=list)
    as_favorite: list[bool] = field(default_factory=list)
    as_underdog: list[bool] = field(default_factory=list)
    above_price: list[float] = field(default_factory=list)    # result minus price, in points
    last_day: str = ""

    def add(self, day: str, won: bool, price: float | None) -> None:
        self.results.append(won)
        self.last_day = day
        if price is None:
            return
        self.above_price.append(100 * won - price)
        if price != 50:
            (self.as_favorite if price > 50 else self.as_underdog).append(won)

    def line(self) -> str:
        def score(games: list[bool]) -> str:
            return f"{sum(games)}-{len(games) - sum(games)}"

        gap = f"{sum(self.above_price) / len(self.above_price):+.0f}" if self.above_price else "n/a"
        return (f"{score(self.results):>7} {score(self.as_favorite):>9} {score(self.as_underdog):>9} "
                f"{score(self.results[-5:]):>6} {gap:>9}")


HEADER = f"{'record':>7} {'favorite':>9} {'underdog':>9} {'last 5':>6} {'vs price':>9}"


def build(games: Iterable[dict[str, Any]], start: str, before: str = "9999") -> dict[str, Record]:
    """Records from games on days before `before`, so a game never sees its own result."""
    teams: dict[str, Record] = defaultdict(Record)
    for game in sorted(games, key=lambda g: (g["day"], g["event"])):
        if not start <= game["day"] < before:
            continue
        price = None if game["bid"] is None else (game["bid"] + game["ask"]) / 2
        teams[game["home"]].add(game["day"], game["home_won"], price)
        teams[game["away"]].add(game["day"], not game["home_won"], None if price is None else 100 - price)
    return dict(teams)


def format_teams(teams: dict[str, Record]) -> str:
    rows = sorted(teams.items(), key=lambda t: (-sum(t[1].results) / len(t[1].results), t[0]))
    return "\n".join([f"{'team':<24}{HEADER}"] + [f"{name[:23]:<24}{record.line()}" for name, record in rows])


def format_games(markets: list[dict[str, Any]], games: list[dict[str, Any]], start: str) -> str:
    events: dict[str, list[dict]] = defaultdict(list)
    for market in markets:
        events[market["event_ticker"]].append(market)
    lines = [f"{'':<24}{'price':>7} {HEADER}  rest"]
    for event in sorted(events, key=lambda e: (game_day(e), e)):
        sides = home_and_away(events[event])
        if not sides:
            continue
        day = game_day(event)
        teams = build(games, start, before=day)
        lines.append(f"{day}")
        for market, mark in ((sides[1], ""), (sides[0], "at ")):
            record = teams.get(market["yes_sub_title"], Record())
            bid, ask = (float(market.get(f"yes_{side}_dollars") or 0) * 100 for side in ("bid", "ask"))
            price = f"{(bid + ask) / 2:.0f}c" if 0 < bid < ask < 100 else "n/a"
            rest = f"{(date.fromisoformat(day) - date.fromisoformat(record.last_day)).days}d" if record.last_day else "n/a"
            lines.append(f"  {(mark + market['yes_sub_title'])[:21]:<22}{price:>7} {record.line()} {rest:>5}")
    return "\n".join(lines) if len(lines) > 1 else "No upcoming games listed."


def main() -> None:
    parser = argparse.ArgumentParser(description="Season records per team next to Kalshi prices")
    parser.add_argument("command", choices=("update", "teams", "games"))
    parser.add_argument("--sport", choices=sorted(SEASON_START), required=True)
    args = parser.parse_args()
    folder, start = records_dir(), SEASON_START[args.sport]
    if args.command == "update":
        print(f"{update(args.sport, folder)} new {args.sport} games saved.")
        return
    games = read_games(folder / f"{args.sport}.jsonl")
    if not games:
        sys.exit(f"No games on file. Run first: python tools/team_records.py update --sport {args.sport}")
    if args.command == "teams":
        print(format_teams(build(games, start)))
    else:
        today = datetime.now(timezone.utc).date().isoformat()
        markets = [m for m in pages(get, "/markets", series_ticker=f"KX{args.sport}GAME", status="open")
                   if game_day(m["event_ticker"]) >= min(today, max(g["day"] for g in games))]
        print(format_games(markets, games, start))


if __name__ == "__main__":
    main()
