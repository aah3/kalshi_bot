"""
tools/soccer_red_card.py — practice run of NO on soccer ties after an underdog's red card (places nothing)

Follows every live soccer game on Kalshi. When the underdog has a player sent off, it waits 5
minutes and, if the tie costs under 20c, "buys" NO on the tie.
The rule is in strategy/soccer_red_card.py.

The questions it answers: does the profit seen in past games hold in new ones, and how many
contracts can be bought at that price?

It only reads public data, so it needs no key.

  python tools/soccer_red_card.py run        # until Ctrl+C
  python tools/soccer_red_card.py report

Files go to data/soccer_red_card/ (KALSHI_DATA_DIR). What run says is also in log.txt there.
"""

from __future__ import annotations

import argparse
import contextlib
import http.client
import math
import os
import re
import statistics
import sys
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config
from kalshi_time import parse_time
from orchestration.instance_lock import acquire_instance_lock
from strategy.soccer_red_card import LAST_MINUTE, ODDS_BEFORE, WAIT, no_price, underdog
from tools.entertainment_longshots import cents, margin, quote
from tools.favorite_dips import ended_markets
from tools.favorites_shadow import LIST_EVERY, append_line, get, on_offer, profit, read_lines

CONTRACTS = 10
GAMES_NEEDED = 400          # about enough to tell the past +2.2c from zero
LOOK_EVERY = 30
FOLLOW_EVERY = 15 * 60
SEEN_LIMIT = 3 * 60         # a card that came while we were not looking for longer than this is missed
LATE_LIMIT = 2 * 60         # so is a bet that would be later than this
GAME_LASTS = 3 * 3600
BATCH = 100


def practice_dir() -> Path:
    path = Path(config.DATA_DIR) / "soccer_red_card"
    path.mkdir(parents=True, exist_ok=True)
    return path


def say(text: str) -> None:
    line = f"[red card] {datetime.now():%b %d %H:%M} {text}"
    with contextlib.suppress(OSError):      # a full disk must not stop the recording
        with (practice_dir() / "log.txt").open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    print(line, flush=True)


def attempt(step: Callable[[], Any]) -> bool:
    try:
        step()
        return True
    except (OSError, ValueError, KeyError, http.client.HTTPException) as exc:    # no connection, or an odd answer
        say(f"{exc!r}, will try again")
        return False


def first_card(details: dict[str, Any]) -> tuple[int, str] | None:
    """Minute and team ("home" or "away") of the first red card still standing."""
    cards = []
    for team in ("home", "away"):
        for event in details.get(f"{team}_significant_events") or []:
            clock = re.match(r"(\d+)(?:\+(\d+))?", event.get("time") or "")
            if event.get("event_type") == "red_card" and clock:
                cards.append((int(clock[1]), int(clock[2] or 0), team))
    return (min(cards)[0], min(cards)[2]) if cards else None


class RedCards:
    def __init__(self, folder: Path, fetch: Callable[..., dict] = get, now: Callable[[], float] = time.time) -> None:
        self._folder, self._get, self._now = folder, fetch, now
        checks = read_lines(folder / "checks.jsonl")
        self._done = {line["event"] for line in checks}
        self.open = {line["bet"]["ticker"]: line["bet"] for line in checks if line.get("bet")}
        for line in read_lines(folder / "results.jsonl"):
            self.open.pop(line["ticker"], None)
        self.games: dict[str, dict[str, Any]] = {}      # Kalshi's id of the game -> the game

    def list_games(self) -> None:
        now, cursor = self._now(), ""
        since = datetime.fromtimestamp(now - GAME_LASTS, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        while True:
            page = self._get("/milestones", category="Sports", type="soccer_tournament_multi_leg", limit=500,
                             minimum_start_date=since, **({"cursor": cursor} if cursor else {}))
            for game in page.get("milestones", []):
                events = [e for e in (game.get("primary_event_tickers") or []) if re.match(r"KX\w+GAME-", e)]
                if events and events[0] not in self._done:
                    self.games.setdefault(game["id"], {"quiet_at": None, "card": None}).update(
                        event=events[0], start=parse_time(game["start_date"]).timestamp(), title=game.get("title", ""),
                        home=game["details"].get("home_team_id"), away=game["details"].get("away_team_id"))
            cursor = page.get("cursor") or ""
            if not cursor:
                return

    def live(self) -> list[str]:
        now = self._now()
        for key in [k for k, g in self.games.items() if now > g["start"] + GAME_LASTS]:
            del self.games[key]
        return [k for k, g in self.games.items() if g["start"] <= now]

    def look(self) -> None:
        """Read the cards of every live game, and bet where the wait is over."""
        live = self.live()
        for i in range(0, len(live), BATCH):
            query = urllib.parse.urlencode([("milestone_ids", key) for key in live[i : i + BATCH]])
            for answer in self._get(f"/live_data/batch?{query}").get("live_datas", []):
                if answer["milestone_id"] in self.games:
                    attempt(lambda a=answer: self._game(a["milestone_id"], a["details"]))   # one bad game must not hold up the rest

    def _game(self, key: str, details: dict[str, Any]) -> None:
        game, now, card = self.games[key], self._now(), first_card(details)
        if details.get("widget_status") == "finished" and game["card"] is None and (card is None or game["quiet_at"] is None):
            del self.games[key]     # no card, or over before we ever looked
            return
        if card is None:
            if game["card"]:
                say(f"card   {game['title']}: taken back")
            game.update(quiet_at=now, card=None)
            return
        line = {"event": game["event"], "game": game["title"], "at": round(now), "minute": card[0], "team": card[1]}
        if game["card"] is None:
            if card[0] > LAST_MINUTE:
                return self._save(key, line)
            if game["quiet_at"] is None or now - game["quiet_at"] > SEEN_LIMIT:
                return self._save(key, {**line, "missed": True})
            game["card"] = {"seen": now}
            say(f"card   {game['title']}: {card[1]} team, minute {card[0]}")
        due = game["card"]["seen"] + WAIT
        if now > due + LATE_LIMIT:
            self._save(key, {**line, "missed": True})
        elif now >= due:
            score = [details.get("home_same_game_score"), details.get("away_same_game_score")]
            self._save(key, {**line, "seen": round(game["card"]["seen"]), "score": score, **self._decide(game, card[1])})

    def _decide(self, game: dict[str, Any], team: str) -> dict[str, Any]:
        markets = self._get("/markets", event_ticker=game["event"], limit=100).get("markets", [])
        tie = next((m for m in markets if m["ticker"].endswith("-TIE")), None)
        teams = {(m.get("custom_strike") or {}).get("soccer_team"): m["ticker"] for m in markets if m is not tie}
        if tie is None or game["home"] not in teams or game["away"] not in teams:
            return {"why": "no tie market or teams unknown"}
        start = self.start_prices(game["start"], teams[game["home"]], teams[game["away"]])
        weaker = underdog(*start) if start else None
        found: dict[str, Any] = {"start": start, "underdog": weaker, "tie": quote(tie)}
        price = no_price(quote(tie))
        if weaker != team or price is None or tie.get("status") != "active":
            return found
        book = self._get(f"/markets/{tie['ticker']}/orderbook")
        return {**found, "bet": {"ticker": tie["ticker"], "event": game["event"], "price": price,
                                 "on_offer": on_offer(book, "no", price / 100)}}

    def start_prices(self, start: float, *tickers: str) -> list[tuple[float, float]] | None:
        """YES bid and ask of each market 2 minutes before kickoff."""
        end = int(start - ODDS_BEFORE)
        reply = self._get("/markets/candlesticks", market_tickers=",".join(tickers), start_ts=end - 3600, end_ts=end,
                          period_interval=1, include_latest_before_start="true")
        last = {m["market_ticker"]: m["candlesticks"][-1] for m in reply.get("markets", []) if m.get("candlesticks")}
        if set(last) != set(tickers):
            return None
        return [(cents(last[t]["yes_bid"].get("close_dollars")), cents(last[t]["yes_ask"].get("close_dollars"))) for t in tickers]

    def _save(self, key: str, line: dict[str, Any]) -> None:
        append_line(self._folder / "checks.jsonl", line)
        self._done.add(line["event"])
        del self.games[key]
        if line.get("missed"):
            say(f"missed {line['game']}: the program was off or late")
        elif bet := line.get("bet"):
            self.open[bet["ticker"]] = bet
            say(f"bet    {line['game']}: NO on the tie at {bet['price']:g}c, {bet['on_offer'][0]:,.0f} on offer")
        elif "tie" in line:
            say(f"no bet {line['game']}: " + ("not the underdog" if line["underdog"] != line["team"]
                                             else f"the tie is at {sum(line['tie']) / 2:g}c, or hardly traded"))

    def follow(self) -> None:
        """Book the bets Kalshi has paid out. Nothing is lost if the program was off."""
        if not self.open:
            return
        for ticker, market in sorted(ended_markets(self._get, self.open)[0].items()):
            paid = round(1 - float(market["settlement_value_dollars"]), 4)
            append_line(self._folder / "results.jsonl", {"ticker": ticker, "at": round(self._now()), "paid": paid})
            bet = self.open.pop(ticker)
            say(f"end    NO {ticker} at {bet['price']:g}c paid {100 * paid:.0f}c")


def run(minutes: float) -> None:
    folder = practice_dir()
    lock = acquire_instance_lock(folder / "bets")
    if lock is None:
        raise SystemExit("[red card] Already running in another window.")
    recorder = RedCards(folder)
    say(f"Practice only: no real orders. Files in {folder}")
    stop_at = time.monotonic() + minutes * 60 if minutes else math.inf
    next_list = next_follow = 0.0
    while time.monotonic() < stop_at:
        began = time.monotonic()
        if began >= next_list and attempt(recorder.list_games):
            next_list = began + LIST_EVERY
            say(f"games live {len(recorder.live())}, ahead {len(recorder.games) - len(recorder.live())}, bets open {len(recorder.open)}")
        attempt(recorder.look)
        if began >= next_follow and attempt(recorder.follow):
            next_follow = began + FOLLOW_EVERY
        time.sleep(max(0.0, min(LOOK_EVERY - (time.monotonic() - began), stop_at - time.monotonic())))


# ── Report ───────────────────────────────────────────────────────────────────

def format_report(folder: Path) -> str:
    checks = read_lines(folder / "checks.jsonl")
    paid = {line["ticker"]: line["paid"] for line in read_lines(folder / "results.jsonl")}
    bets = [c["bet"] for c in checks if c.get("bet")]
    done = [b for b in bets if b["ticker"] in paid]
    text = [
        f"Games with a red card: {len(checks)}   missed because the program was off or late: {sum(bool(c.get('missed')) for c in checks)}",
        f"Practice bets: {len(bets)}, {len(bets) - len(done)} not finished",
    ]
    if bets:
        sizes = [b["on_offer"] for b in bets]
        text.append(f"Contracts on offer: median {statistics.median(s[0] for s in sizes):,.0f} at our price, "
                    f"{statistics.median(s[1] for s in sizes):,.0f} up to 1c more. "
                    f"{sum(s[0] >= CONTRACTS for s in sizes)} of {len(bets)} bets had {CONTRACTS} or more at our price")
    if done:
        n, gains = len(done), [(b["event"], 100 * profit(b["price"] / 100, paid[b["ticker"]])) for b in done]
        mean = sum(g for _, g in gains) / n
        text += ["", f"NO on the tie: {n} finished, cost {sum(b['price'] for b in done) / n:.1f}c, "
                     f"won {100 * sum(paid[b['ticker']] for b in done) / n:.1f}%, lost {sum(paid[b['ticker']] < 0.5 for b in done)}, "
                     f"profit {mean:+.1f}c per contract" + (f" (+/-{margin(gains):.1f})" if n >= 10 else "")
                     + f", {'-' if mean < 0 else ''}${abs(mean) * n * CONTRACTS / 100:,.2f} at {CONTRACTS} contracts each"]
    text += ["", f"{len(done)} of {GAMES_NEEDED} finished bets needed. Do not judge the profit before then. "
                 "Past games: +2.2c (+/-2.2) in 426 games, 24 of them lost."]
    return "\n".join(text)


def main() -> None:
    parser = argparse.ArgumentParser(description="Practice run of NO on soccer ties after an underdog's red card. Places nothing.")
    commands = parser.add_subparsers(dest="command", required=True)
    runner = commands.add_parser("run", help="follow live games and practice bets")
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
