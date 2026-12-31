"""
tools/football_first_half.py — practice run of NO on football underdogs leading the first half (places nothing)

Finds NFL and college football games where the underdog costs under 20c, and 30 minutes before
the start "buys" NO on every market "underdog leads the first half by more than X".
The rule is in strategy/football_first_half.py.

The questions it answers: does the profit seen in past games hold in new ones, and how many
contracts can be bought at that price?

It only reads public data, so it needs no key.

  python tools/football_first_half.py run        # until Ctrl+C
  python tools/football_first_half.py report

Files go to data/football_first_half/ (KALSHI_DATA_DIR). What run says is also in log.txt there.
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
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config
from kalshi_time import parse_time
from orchestration.instance_lock import acquire_instance_lock
from strategy.football_first_half import WAIT_PRICE, no_price, order_waits, underdog
from tools.entertainment_longshots import margin, quote
from tools.favorite_dips import ended_markets, lowest_price
from tools.favorites_shadow import LIST_EVERY, Recorder, append_line, get, on_offer, profit, read_lines

LEAGUES = ("NFL", "NCAAF")
CONTRACTS = 10
FOLLOW_EVERY = 15 * 60
GAMES_NEEDED = 200          # about enough to tell the past +2.8c from zero


def practice_dir() -> Path:
    path = Path(config.DATA_DIR) / "football_first_half"
    path.mkdir(parents=True, exist_ok=True)
    return path


def say(text: str) -> None:
    line = f"[first half] {datetime.now():%b %d %H:%M} {text}"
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


class FirstHalf(Recorder):
    """Looks at each game once (Recorder does the timing), then follows the practice bets."""

    series = tuple(f"KX{league}GAME" for league in LEAGUES)

    def __init__(self, folder: Path, fetch: Callable[..., dict] = get, now: Callable[[], float] = time.time) -> None:
        super().__init__(folder, fetch, now)
        self.open = {b["ticker"]: b for line in read_lines(folder / "checks.jsonl") for b in line.get("bets", [])}
        for line in read_lines(folder / "results.jsonl"):
            self.open.pop(line["ticker"], None)

    # Recorder calls these two for each game that is due.
    def _decide(self, markets: list[dict[str, Any]]) -> dict[str, Any]:
        teams = [m for m in markets if not m["ticker"].endswith("-TIE")]
        if len(teams) != 2 or any(m.get("status") != "active" for m in teams):
            return {}
        side = underdog(quote(teams[0]), quote(teams[1]))
        if side is None:
            return {}
        event, code = teams[side]["ticker"].rsplit("-", 1)
        lines = self._get("/markets", event_ticker=event.replace("GAME-", "1HSPREAD-", 1), limit=1000).get("markets", [])
        bets = []
        for market in lines:
            price = no_price(quote(market))
            if (price is None or market.get("status") != "active"
                    or not re.fullmatch(re.escape(code) + r"\d+", market["ticker"].rsplit("-", 1)[1])):
                continue
            book = self._get(f"/markets/{market['ticker']}/orderbook")
            bets.append({"ticker": market["ticker"], "event": event, "price": price, "quote": quote(market),
                         "on_offer": on_offer(book, "no", price / 100), "waits": order_waits(quote(market)),
                         "placed": self._now()})
        return {"underdog": teams[side].get("yes_sub_title") or code, "winner_quote": quote(teams[side]),
                "lines": len(lines), "bets": bets}

    def _save(self, line: dict[str, Any]) -> None:
        super()._save(line)
        if line.get("missed"):
            say(f"missed {line['event']}")
        elif "underdog" in line:
            bets = line["bets"]
            self.open.update({b["ticker"]: b for b in bets})
            say(f"bets   {line['event']}, underdog {line['underdog']} at {sum(line['winner_quote']) / 2:g}c: "
                + (f"NO on {len(bets)} first-half leads at {min(b['price'] for b in bets):g} to "
                   f"{max(b['price'] for b in bets):g}c" if bets else "no first-half market fits"))

    def follow(self) -> None:
        """Book the bets Kalshi has paid out. It reads past prices, so nothing is lost if the program was off."""
        if not self.open:
            return
        ended, archived = ended_markets(self._get, self.open)
        for ticker, market in sorted(ended.items()):
            bet = self.open[ticker]
            line = {"ticker": ticker, "at": round(self._now()),
                    "paid": round(1 - float(market["settlement_value_dollars"]), 4)}
            if bet["waits"] and ticker not in archived:     # minute prices are gone from the fast source after some weeks
                line["filled"] = self._filled(bet, parse_time(market["close_time"]).timestamp())
            append_line(self._folder / "results.jsonl", line)
            del self.open[ticker]
            say(f"end    NO {ticker} at {bet['price']:g}c paid {100 * line['paid']:.0f}c"
                + (f", the order at {WAIT_PRICE}c filled" if line.get("filled") else ""))

    def _filled(self, bet: dict[str, Any], end: float) -> bool:
        reply = self._get("/markets/candlesticks", market_tickers=bet["ticker"], start_ts=math.ceil(bet["placed"]),
                          end_ts=math.ceil(end) + 60, period_interval=1)
        # Skip the minute we order in: its low may be from before the order.
        return any(lowest_price(c, "no") < WAIT_PRICE for m in reply.get("markets", []) for c in m.get("candlesticks", [])
                   if c["end_period_ts"] - 60 >= bet["placed"])


def run(minutes: float) -> None:
    folder = practice_dir()
    lock = acquire_instance_lock(folder / "bets")
    if lock is None:
        raise SystemExit("[first half] Already running in another window.")
    recorder = FirstHalf(folder)
    say(f"Practice only: no real orders. Files in {folder}")
    stop_at = time.monotonic() + minutes * 60 if minutes else math.inf
    next_list = next_follow = 0.0
    while time.monotonic() < stop_at:
        began = time.monotonic()
        attempt(recorder.check_due)
        if began >= next_list and attempt(recorder.list_games):
            next_list = began + LIST_EVERY
            upcoming = min(recorder.waiting.values(), default=None)
            say(f"games ahead {len(recorder.waiting)}, bets open {len(recorder.open)}"
                + (f", next game check {datetime.fromtimestamp(upcoming):%b %d %H:%M}" if upcoming else ""))
        if began >= next_follow and attempt(recorder.follow):
            next_follow = began + FOLLOW_EVERY
        time.sleep(max(0.0, min(60 - (time.monotonic() - began), stop_at - time.monotonic())))


# ── Report ───────────────────────────────────────────────────────────────────

def result(name: str, rows: list[tuple[str, float, float, float]]) -> str:
    """rows: (game, our price in cents, what NO paid in dollars, profit in cents)."""
    if not rows:
        return f"{name}: none finished yet"
    n, games = len(rows), {game for game, *_ in rows}
    mean = sum(gain for *_, gain in rows) / n
    text = (f"{name}: {n} finished in {len(games)} games, cost {sum(r[1] for r in rows) / n:.1f}c, "
            f"won {100 * sum(r[2] for r in rows) / n:.1f}%, profit {mean:+.1f}c per contract")
    if len(games) >= 10:
        text += f" (+/-{margin([(game, gain) for game, _, _, gain in rows]):.1f})"
    return text + f", {'-' if mean < 0 else ''}${abs(mean) * n * CONTRACTS / 100:,.2f} at {CONTRACTS} contracts each"


def format_report(folder: Path) -> str:
    checks = read_lines(folder / "checks.jsonl")
    results = {line["ticker"]: line for line in read_lines(folder / "results.jsonl")}
    bets = [b for c in checks for b in c.get("bets", [])]
    missed = sum(bool(c.get("missed")) for c in checks)
    done = [(b, results[b["ticker"]]) for b in bets if b["ticker"] in results]
    main_bets = [(b["event"], b["price"], r["paid"], 100 * profit(b["price"] / 100, r["paid"])) for b, r in done]
    # No fee: these markets charge nothing for orders that wait.
    waiting = [(b["event"], WAIT_PRICE, r["paid"], 100 * r["paid"] - WAIT_PRICE) for b, r in done if r.get("filled")]
    placed = sum("filled" in r for _, r in done)
    games = {game for game, *_ in main_bets}
    lost = {game for game, _, paid, _ in main_bets if paid < 1}
    text = [
        f"Games checked: {len(checks) - missed}   with an underdog under 20c: {sum('underdog' in c for c in checks)}   "
        f"missed because the program was off or late: {missed}",
        f"Practice bets: {len(bets)} in {len({b['event'] for b in bets})} games, {len(bets) - len(done)} not finished",
    ]
    if bets:
        text.append(
            f"Contracts on offer: median {statistics.median(b['on_offer'][0] for b in bets):,.0f} at our price, "
            f"{statistics.median(b['on_offer'][1] for b in bets):,.0f} up to 1c more. "
            f"{sum(b['on_offer'][0] >= CONTRACTS for b in bets)} of {len(bets)} bets had {CONTRACTS} or more at our price")
    text += ["", result("NO at the ask", main_bets)]
    for league in LEAGUES:
        text.append("  " + result(league, [r for r in main_bets if r[0].startswith(f"KX{league}GAME-")]))
    text += [
        f"  Games with a losing bet: {len(lost)} of {len(games)}",
        result(f"NO order waiting at {WAIT_PRICE}c, filled for certain", waiting)
        + (f" ({len(waiting)} of {placed} orders)" if placed else ""),
        "",
        f"{len(games)} of {GAMES_NEEDED} games needed. Do not judge the profit before then. "
        "Past games: +2.8c (+/-1.7) at the ask in 217 games, 16 of them with a losing bet.",
    ]
    return "\n".join(text)


def main() -> None:
    parser = argparse.ArgumentParser(description="Practice run of NO on football underdogs leading the first half. Places nothing.")
    commands = parser.add_subparsers(dest="command", required=True)
    runner = commands.add_parser("run", help="find games and follow practice bets")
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
