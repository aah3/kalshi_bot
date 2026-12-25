"""
tools/live_score_shadow.py — records live basketball scores and prices (places nothing)

Question it answers: does Kalshi's own live score reach us before the price moves?
It saves scores and prices side by side, then replays them through a simple
win-chance rule to log practice trades.

It only reads public data, so it needs no key. There is no code here that sends an
order, and tests/test_live_score_shadow.py checks that.

  python tools/live_score_shadow.py record                 # until Ctrl+C
  python tools/live_score_shadow.py record --minutes 180
  python tools/live_score_shadow.py report

Files go to data/live_score/ (KALSHI_DATA_DIR).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import aiohttp

import config
from discovery.live_score_shadow import (
    LEAGUES,
    Replay,
    average_with_range,
    best_prices,
    profit,
    series_of,
    share_already_priced,
    split_teams,
)
from tools.parlay_shadow import ReadOnlyClient

FIND_GAMES_EVERY = 300.0        # seconds
START_EARLY = timedelta(minutes=5)
LONGEST_GAME = timedelta(hours=4)
PER_CALL = 100                  # Kalshi's limit for scores and for order books

# Everything the win-chance rule and the delay report read. The rest is dropped.
SCORE_FIELDS = (
    "away_points", "home_points", "period", "period_remaining_time", "status",
    "score_last_updated_ts", "last_event_created_ts", "live_data_delayed", "provider",
)


def shadow_dir() -> Path:
    path = Path(config.DATA_DIR) / "live_score"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _start(milestone: dict[str, Any]) -> datetime:
    return datetime.fromisoformat(milestone["start_date"].replace("Z", "+00:00"))


async def clock_error(session: aiohttp.ClientSession, samples: int = 5) -> float:
    """Seconds this computer's clock is ahead of Kalshi's, good to about half a second.

    The Date header has whole seconds, so the true server time is up to a second later.
    """
    lowest, highest = float("-inf"), float("inf")
    for _ in range(samples):
        sent = time.time()
        # A made-up value keeps caches from answering with an old Date.
        async with session.get(f"{config.PROD_BASE_URL}/exchange/status", params={"t": str(sent)}) as resp:
            got = time.time()
            stamp = parsedate_to_datetime(resp.headers["Date"]).timestamp()
        lowest, highest = max(lowest, sent - stamp - 1), min(highest, got - stamp)
        await asyncio.sleep(0.37)
    return (lowest + highest) / 2


class Recorder:
    def __init__(self, client: ReadOnlyClient, *, clock_ahead: float = 0.0, out_dir: Path | None = None) -> None:
        self._client = client
        self._clock_ahead = clock_ahead
        self._out_dir = out_dir or shadow_dir()
        self._games: dict[str, dict[str, Any]] = {}     # milestone id -> game
        self._finished: set[str] = set()
        self._last_scores: dict[str, dict] = {}
        self._last_prices: dict[str, list[float]] = {}
        self.looks = 0
        self.score_changes = 0

    def now(self) -> float:
        return time.time() - self._clock_ahead

    @property
    def games(self) -> int:
        return len(self._games)

    async def find_games(self) -> None:
        now = datetime.fromtimestamp(self.now(), timezone.utc)
        cursor = ""
        while True:
            params = {
                "limit": 200, "type": "basketball_game",
                "minimum_start_date": (now - LONGEST_GAME).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
            if cursor:
                params["cursor"] = cursor
            page = await self._client.get("/milestones", **params)
            milestones = page.get("milestones", [])
            for milestone in milestones:
                await self._add(milestone, now)
            cursor = page.get("cursor") or ""
            # Milestones come in start order, so later pages are further away.
            if not cursor or not milestones or _start(milestones[-1]) > now + START_EARLY:
                return

    async def _add(self, milestone: dict[str, Any], now: datetime) -> None:
        mid = milestone["id"]
        if mid in self._games or mid in self._finished or _start(milestone) > now + START_EARLY:
            return
        event = next((e for e in milestone.get("primary_event_tickers") or [] if series_of(e) in LEAGUES), None)
        if event is None:
            return
        data = await self._client.get("/markets", event_ticker=event)
        teams = split_teams(event, [m["ticker"] for m in data.get("markets", [])])
        if teams is None:
            print(f"[score] cannot tell home from away in {event}, skipping")
            self._finished.add(mid)
            return
        self._games[mid] = {"event": event, "teams": teams, "start": _start(milestone).timestamp(), "pregame": {}}
        self._write({"k": "game", "event": event, "away": teams[0], "home": teams[1]})

    async def add_pregame(self) -> None:
        """Save each team's price at the scheduled start, once that has passed."""
        for game in self._games.values():
            if game["pregame"] or self.now() < game["start"] + 60:
                continue
            for ticker in game["teams"]:
                start = int(game["start"])
                data = await self._client.get(
                    f"/series/{series_of(ticker)}/markets/{ticker}/candlesticks",
                    start_ts=start - 6 * 3600, end_ts=start, period_interval=1,
                )
                for candle in reversed(data.get("candlesticks", [])):
                    bid = float((candle.get("yes_bid") or {}).get("close_dollars") or 0)
                    ask = float((candle.get("yes_ask") or {}).get("close_dollars") or 0)
                    if 0 < bid < ask < 1 and ask - bid <= 0.2:
                        game["pregame"][ticker] = round((bid + ask) / 2, 4)
                        break
            if not game["pregame"]:
                print(f"[score] no price before the start for {game['event']}, so no practice trades on it")
                game["pregame"] = {"none": 0.0}     # do not ask again
                continue
            self._write({"k": "game", "event": game["event"], "away": game["teams"][0], "home": game["teams"][1],
                         "pregame": game["pregame"]})

    async def _scores(self) -> tuple[float, dict[str, dict]]:
        ids, found = list(self._games), {}
        for i in range(0, len(ids), PER_CALL):
            data = await self._client.get("/live_data/batch", milestone_ids=ids[i : i + PER_CALL])
            for item in data.get("live_datas", []):
                found[item["milestone_id"]] = {f: item["details"].get(f) for f in SCORE_FIELDS}
        return self.now(), found

    async def _prices(self) -> dict[str, list[float]]:
        """[bid, ask, contracts at the ask] per team.

        Read from the order books because /markets is cached for up to 15 seconds,
        which makes the price look slower than the score.
        """
        tickers, found = [t for g in self._games.values() for t in g["teams"]], {}
        for i in range(0, len(tickers), PER_CALL):
            data = await self._client.get("/markets/orderbooks", tickers=tickers[i : i + PER_CALL])
            for item in data.get("orderbooks", []):
                found[item["ticker"]] = best_prices(item.get("orderbook_fp") or {})
        return found

    async def look(self) -> None:
        """Read every score and price once and save what changed."""
        if not self._games:
            return
        (score_at, scores), books = await asyncio.gather(self._scores(), self._prices())
        line: dict[str, Any] = {"k": "look", "t": round(self.now(), 2), "st": round(score_at, 2)}
        changed = {}
        for mid, details in scores.items():
            if mid in self._games and details != self._last_scores.get(mid):
                self._last_scores[mid] = details
                changed[self._games[mid]["event"]] = details
        prices = {}
        for ticker, price in books.items():
            if price != self._last_prices.get(ticker):
                self._last_prices[ticker] = price
                prices[ticker] = price
        if changed:
            line["s"] = changed
            self.score_changes += len(changed)
        if prices:
            line["p"] = prices
        self._write(line)   # also when nothing changed, so holes in the recording show
        self.looks += 1
        self._drop_finished(scores)

    def _drop_finished(self, scores: dict[str, dict]) -> None:
        for mid, game in list(self._games.items()):
            closed = (scores.get(mid) or {}).get("status") == "closed"
            if closed or self.now() > game["start"] + LONGEST_GAME.total_seconds():
                del self._games[mid]
                self._finished.add(mid)

    def _write(self, line: dict[str, Any]) -> None:
        # Days change at noon UTC (early morning in the US), when no games are on.
        day = datetime.fromtimestamp(self.now(), timezone.utc) - timedelta(hours=12)
        with (self._out_dir / f"looks-{day:%Y-%m-%d}.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(line, separators=(",", ":")) + "\n")


async def record(minutes: float, every: float) -> None:
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
        ahead = await clock_error(session)
        print(f"[score] This computer's clock is {ahead:+.1f}s from Kalshi's. Times are corrected for that.")
        recorder = Recorder(ReadOnlyClient(session), clock_ahead=ahead)
        print(f"[score] Recording to {shadow_dir()}. Practice only: no orders.", flush=True)
        stop_at = time.monotonic() + minutes * 60 if minutes else float("inf")
        next_find = next_status = 0.0
        while time.monotonic() < stop_at:
            began = time.monotonic()
            try:
                if began >= next_find:
                    await recorder.find_games()
                    next_find = began + FIND_GAMES_EVERY
                await recorder.add_pregame()
                await recorder.look()
            except (aiohttp.ClientError, asyncio.TimeoutError, RuntimeError) as exc:
                print(f"[score] {exc!r}, trying again", flush=True)
                await asyncio.sleep(5)
            if began >= next_status:
                next_status = began + 60
                print(f"[score] {datetime.now():%H:%M} games {recorder.games}, looks {recorder.looks}, "
                      f"feed updates {recorder.score_changes}", flush=True)
            idle = 30.0 if not recorder.games else every
            await asyncio.sleep(max(0.0, min(idle - (time.monotonic() - began), stop_at - time.monotonic())))


# ── Report ───────────────────────────────────────────────────────────────────

def load(folder: Path, min_edge: float) -> Replay:
    replay = Replay(min_edge)
    for path in sorted(folder.glob("looks-*.jsonl")):
        for text in path.read_text(encoding="utf-8").splitlines():
            try:
                line = json.loads(text)
            except json.JSONDecodeError:
                continue    # half-written last line after a crash
            replay.feed(line)
    return replay


async def fetch_payouts(client: ReadOnlyClient, tickers: list[str]) -> dict[str, float]:
    return {
        m["ticker"]: float(m["settlement_value_dollars"])
        for m in await client.markets(sorted(set(tickers)))
        if m.get("status") == "finalized" and m.get("settlement_value_dollars")
    }


def _middle(values: list[float], share: float) -> float:
    return sorted(values)[min(int(len(values) * share), len(values) - 1)]


def format_report(replay: Replay, payouts: dict[str, float]) -> str:
    reactions = replay.reactions()
    lines = [f"Games recorded: {len(replay.games)}   score changes timed: {len(reactions)}"]
    if reactions:
        lines += ["", f"{'league':<16} {'changes':>8} {'usual delay':>12} {'slowest 10%':>12} {'already in price':>17}"]
        groups = defaultdict(list)
        for r in reactions:
            groups["All"].append(r)
            groups[LEAGUES[series_of(r.event)].name].append(r)
        for name, group in groups.items():
            delays = [r.delay for r in group]
            share = share_already_priced(group)
            lines.append(f"{name:<16} {len(group):>8} {_middle(delays, 0.5):>11.1f}s {_middle(delays, 0.9):>11.1f}s "
                         f"{'n/a' if share is None else format(share, '.0%'):>17}")
        lines += [
            "Delay runs from the feed's own time for the points to when we saw them.",
            "Past games: the edge was gone once the score was about 20 seconds old.",
        ]
    filled = [t for t in replay.trades if t.filled]
    lines += ["", f"Practice trades: {len(filled)} filled, {len(replay.trades) - len(filled)} missed (price gone by the next look)"]
    by_game = defaultdict(list)
    for trade in filled:
        if trade.ticker in payouts:
            by_game[trade.event].append(profit(trade, payouts[trade.ticker]))
    if not by_game:
        return "\n".join(lines + ["None settled yet."])
    mean, error = average_with_range(by_game)
    settled = [t for t in filled if t.ticker in payouts]
    n = len(settled)
    lines += [
        f"Settled: {n}   paid {100 * sum(t.price for t in settled) / n:.1f}c   "
        f"model said {100 * sum(t.chance for t in settled) / n:.1f}%   won {100 * sum(payouts[t.ticker] for t in settled) / n:.1f}%",
        f"Average after the taker fee: {100 * mean:+.1f}c per contract, +/- {'n/a (needs 10 games)' if error is None else f'{100 * error:.1f}c'}",
        "A result inside the +/- range is not evidence of a profit. Expect to need several hundred trades.",
    ]
    return "\n".join(lines)


async def report(min_edge: float) -> None:
    replay = load(shadow_dir(), min_edge)
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
        tickers = [t.ticker for t in replay.trades if t.filled]
        payouts = await fetch_payouts(ReadOnlyClient(session, min_interval=0.5), tickers)
    print(format_report(replay, payouts))


def main() -> None:
    parser = argparse.ArgumentParser(description="Records live scores and prices. Places nothing.")
    commands = parser.add_subparsers(dest="command", required=True)
    rec = commands.add_parser("record", help="record scores and prices while games are on")
    rec.add_argument("--minutes", type=float, default=0, help="stop after this long (default: until Ctrl+C)")
    rec.add_argument("--every", type=float, default=2.0, help="seconds between looks (default 2)")
    rep = commands.add_parser("report", help="show the delay and the practice trades")
    rep.add_argument("--min-edge", type=float, default=7.0, help="cents a price must be too cheap, after the fee")
    args = parser.parse_args()
    try:
        if args.command == "record":
            asyncio.run(record(args.minutes, args.every))
        else:
            asyncio.run(report(args.min_edge / 100))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
