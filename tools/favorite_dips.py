"""
tools/favorite_dips.py — practice run of the 70c and 80c favorites orders (places nothing)

Finds every game winner favorite at 90c or more, "orders" it at 70c with practice
money, and follows the order on live Kalshi prices until the game ends. A second account
with its own bankroll orders the same games at 80c. The rule and
the money limits are in strategy/favorite_dips.py, the settings in
config/favorite_dips.yaml.

It only reads public data, so it needs no key.

  python tools/favorite_dips.py run        # until Ctrl+C
  python tools/favorite_dips.py report

Files go to data/favorite_dips/ for 70c and data/favorite_dips/80c/ (KALSHI_DATA_DIR).
"""

from __future__ import annotations

import argparse
import http.client
import math
import os
import sys
import time
import urllib.error
from collections import Counter
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config
from kalshi_time import parse_time
from orchestration.instance_lock import acquire_instance_lock
from strategy.favorite_dips import ORDER_PRICES, Account, Order, Settings, choose, load_settings, order_cost
from tools.favorites_shadow import LIST_EVERY, TENNIS, Recorder, append_line, get, pick, read_lines

SETTINGS_FILE = Path(__file__).resolve().parent.parent / "config" / "favorite_dips.yaml"
POLL_SECONDS = 60
# Kalshi allows 100 markets and 10,000 market-minutes in one candlestick call.
BATCH = 50
WINDOW = 190 * 60
OVERLAP = 5 * 60            # read the last minutes again, in case Kalshi was late with them


def practice_dir(price: int = 70) -> Path:
    path = Path(config.DATA_DIR) / "favorite_dips"
    if price != 70:     # the 70c files were here first
        path /= f"{price}c"
    path.mkdir(parents=True, exist_ok=True)
    return path


def timestamp(text: str) -> float:
    return parse_time(text).timestamp()


def lowest_price(candle: dict[str, Any], side: str) -> float:
    """Lowest price in one minute at which our side was offered or traded, in cents."""
    def cents(part: str, key: str) -> float | None:
        value = (candle.get(part) or {}).get(key + "_dollars")
        return None if value is None else round(float(value) * 100, 1)

    if side == "yes":
        offers = [cents("yes_ask", "low") or None, cents("price", "low")]
    else:   # a YES bid at 32c is a NO offer at 68c
        bid, trade = cents("yes_bid", "high"), cents("price", "high")
        offers = [None if bid is None or bid >= 100 else 100 - bid, None if trade is None else 100 - trade]
    return min((p for p in offers if p is not None), default=100.0)


def ended_markets(fetch: Callable[..., dict], wanted: Iterable[str]) -> tuple[dict[str, dict[str, Any]], set[str]]:
    """Those of our markets that have paid out, and those Kalshi has moved to its archive."""
    ended, archived = {}, set()
    tickers = sorted(set(wanted))
    for i in range(0, len(tickers), BATCH):
        batch = tickers[i : i + BATCH]
        markets = fetch("/markets", tickers=",".join(batch), limit=1000).get("markets", [])
        for ticker in set(batch) - {m["ticker"] for m in markets}:
            try:
                markets.append(fetch(f"/historical/markets/{ticker}")["market"])
                archived.add(ticker)
            except urllib.error.HTTPError:
                say(f"no answer about {ticker}, will ask again")
        for market in markets:
            if market.get("status") == "finalized" and market.get("settlement_value_dollars"):
                ended[market["ticker"]] = market
    return ended, archived


class DipFinder:
    """Finds when the price went below our orders, one order per market."""

    def __init__(self, fetch: Callable[..., dict], now: Callable[[], float]) -> None:
        self._get, self._now = fetch, now
        self._read_to: dict[str, float] = {}    # ticker -> prices already read up to here

    def find(self, orders: list[Order]) -> list[tuple[Order, float]]:
        """An order fills only when the price goes below it. At our exact price, others may be ahead of us."""
        now, fills = self._now(), []
        orders = sorted(orders, key=lambda o: self._read_to.get(o.ticker, o.placed))
        for i in range(0, len(orders), BATCH):
            left = {o.ticker: o for o in orders[i : i + BATCH]}
            begin = min(self._read_to.get(t, o.placed) for t, o in left.items())
            while left and begin < now:
                end = min(begin + WINDOW, now)
                answer = self._get("/markets/candlesticks", market_tickers=",".join(left), start_ts=int(begin),
                                   end_ts=math.ceil(end), period_interval=1)
                for market in answer.get("markets", []):
                    order = left.get(market["market_ticker"])
                    if order is None:
                        continue
                    for candle in market.get("candlesticks", []):
                        at = candle["end_period_ts"]
                        # Skip the minute we ordered in: its low may be from before the order.
                        if at - 60 >= order.placed and lowest_price(candle, order.side) < order.price:
                            fills.append((order, at))
                            del left[order.ticker]
                            break
                begin = end
            for ticker, order in left.items():
                self._read_to[ticker] = max(order.placed, now - OVERLAP)
        return fills


def load_account(folder: Path, settings: Settings, price: int = 70) -> Account:
    """Rebuild the open orders and the bankroll from the saved lines."""
    account = Account(settings, price)
    for line in read_lines(folder / "checks.jsonl"):
        if line.get("order"):
            account.open[line["order"]["ticker"]] = Order(**line["order"])
    for line in read_lines(folder / "orders.jsonl"):
        if line["ticker"] not in account.open:
            continue
        if line["type"] == "fill":
            account.open[line["ticker"]].filled = line["at"]
        elif line["type"] == "cancel":
            del account.open[line["ticker"]]
        elif line["type"] == "end":
            account.close(line["ticker"], line["paid"], line["at"])
    return account


class Trader(Recorder):
    """Looks at each game once (Recorder does the timing), then follows the practice orders."""

    def __init__(self, folder: Path, settings: Settings, fetch: Callable[..., dict] = get,
                 now: Callable[[], float] = time.time, price: int = 70) -> None:
        super().__init__(folder, fetch, now)
        self.account = load_account(folder, settings, price)
        self._dips = DipFinder(fetch, now)

    # Recorder calls these two for each game that is due.
    def _decide(self, markets: list[dict[str, Any]]) -> dict[str, Any]:
        choice = choose(pick([m for m in markets if m.get("status") == "active"]))
        if choice is None:
            return {}
        now = self._now()
        times = self.account.settings.times(choice["middle"], bool(TENNIS.match(choice["ticker"])))
        contracts, skipped = self.account.size(now, times)
        if skipped:
            return {"skipped": skipped, "ticker": choice["ticker"]}
        return {"order": asdict(Order(choice["ticker"], markets[0]["event_ticker"], choice["side"],
                                      choice["middle"], contracts, now, price=self.account.price,
                                      base=self.account.contracts()))}

    def _save(self, line: dict[str, Any]) -> None:
        super()._save(line)
        if line.get("order"):
            order = Order(**line["order"])
            self.account.open[order.ticker] = order
            say(f"order  {order.ticker} {order.side} at {order.price}c x {order.contracts}, now {100 * order.start:.1f}c")
        elif line.get("skipped"):
            say(f"skip   {line['ticker']} at {self.account.price}c: {line['skipped']}")

    def _log(self, kind: str, ticker: str, at: float, **more: Any) -> None:
        append_line(self._folder / "orders.jsonl", {"type": kind, "ticker": ticker, "at": at, **more})

    def follow_orders(self) -> None:
        """Fill, settle and cancel. Prices come from one-minute candles, so a dip is
        found even if the program was off when it happened."""
        ended, archived = ended_markets(self._get, self.account.open)
        waiting = [o for o in self.account.open.values() if o.filled is None and o.ticker not in archived]
        for order, at in self._dips.find(waiting):
            self._fill(order, at)
        # Oldest first, so the bankroll grows in the order the games ended.
        for ticker, market in sorted(ended.items(), key=lambda item: item[1]["close_time"]):
            order = self.account.open[ticker]
            at = timestamp(market["close_time"])
            paid = float(market["settlement_value_dollars"])
            paid = paid if order.side == "yes" else round(1 - paid, 4)
            if order.filled is None and ticker in archived:
                self._cancel(order, "prices no longer available")
                continue
            if order.filled is None and paid == 0:      # a loser's price passes ours on its way to zero
                self._fill(order, at)
            filled = order.filled is not None
            profit = self.account.close(ticker, paid, at)
            self._log("end", ticker, at, paid=paid, profit_cents=profit)
            say(f"end    {ticker} at {order.price}c " + (f"paid {100 * paid:.0f}c, profit {dollars(profit)}, "
                                       f"bankroll {dollars(self.account.bankroll_cents)}" if filled else "never filled"))
        if self.account.daily_loss_reached(self._now()):
            for order in [o for o in self.account.open.values() if o.filled is None]:
                self._cancel(order, "daily loss limit")

    def _fill(self, order: Order, at: float) -> None:
        self._log("fill", order.ticker, at)
        order.filled = at
        say(f"filled {order.ticker} {order.side} at {order.price}c x {order.contracts}")

    def _cancel(self, order: Order, why: str) -> None:
        self._log("cancel", order.ticker, self._now(), why=why)
        del self.account.open[order.ticker]
        say(f"cancel {order.ticker} at {order.price}c: {why}")


def say(text: str) -> None:
    print(f"[dips] {datetime.now():%b %d %H:%M} {text}", flush=True)


def dollars(cents: float) -> str:
    return f"{'-' if cents < 0 else ''}${abs(cents) / 100:,.2f}"


def attempt(step: Callable[[], None]) -> bool:
    try:
        step()
        return True
    except (OSError, ValueError, http.client.HTTPException) as exc:    # no connection, or an answer cut short
        say(f"{exc!r}, trying again in a minute")
        return False


def run(settings: Settings, minutes: float) -> None:
    folder = practice_dir()
    lock = acquire_instance_lock(folder / "orders")
    if lock is None:
        raise SystemExit("[dips] Already running in another window.")
    traders = [Trader(practice_dir(price), settings, price=price) for price in ORDER_PRICES]
    say(f"Practice only: no real orders. Files in {folder}")
    stop_at = time.monotonic() + minutes * 60 if minutes else math.inf
    next_list = dict.fromkeys(ORDER_PRICES, 0.0)
    while time.monotonic() < stop_at:
        began = time.monotonic()
        # In this order, so new orders see today's losses and the freed money. Each step gets
        # its own try: a failed listing must not make us late for a game we already know.
        for trader in traders:
            attempt(trader.follow_orders)
            attempt(trader.check_due)
        for trader in traders:
            price = trader.account.price
            if began >= next_list[price] and attempt(trader.list_games):
                next_list[price] = began + LIST_EVERY
                say(status(trader))
            attempt(trader.check_due)
        time.sleep(max(0.0, min(POLL_SECONDS - (time.monotonic() - began), stop_at - time.monotonic())))


def status(trader: Trader) -> str:
    account = trader.account
    held = sum(o.filled is not None for o in account.open.values())
    upcoming = min(trader.waiting.values(), default=None)
    return (f"{account.price}c: games ahead {len(trader.waiting)}, orders waiting {len(account.open) - held}, bets held {held}, "
            f"money committed {dollars(account.committed_cents)} of {dollars(account.bankroll_cents)}"
            + (f", next game check {datetime.fromtimestamp(upcoming):%b %d %H:%M}" if upcoming else ""))


def size_report(orders: dict[str, Order], bets: list[dict[str, Any]]) -> list[str]:
    """Do the bigger and smaller bets help? Only orders placed since bets have different sizes."""
    rows = [(orders[b["ticker"]], b["paid"]) for b in bets if orders[b["ticker"]].base]
    if not any(o.base for o in orders.values()):
        return []

    def result(rows: list[tuple[Order, float]], normal: bool = False) -> str:
        if not rows:
            return "nothing to compare yet"
        sizes = [o.base if normal else o.contracts for o, _ in rows]
        spent = sum(order_cost(n, o.price) for n, (o, _) in zip(sizes, rows))
        profit = sum(round(n * paid * 100) for n, (_, paid) in zip(sizes, rows)) - spent
        return f"profit {dollars(profit)} on {dollars(spent)} spent ({100 * profit / spent:+.1f}%)"

    def group(name: str, wanted: Callable[[Order], bool]) -> str:
        some = [(o, paid) for o, paid in rows if wanted(o)]
        return f"  {name}: {len(some)} finished, {sum(paid > 0.5 for _, paid in some)} won, " + result(some, normal=True)

    def tennis(o: Order) -> bool:
        return bool(TENNIS.match(o.ticker))

    return [
        f"Bet sizes, {len(rows)} finished bets since they differ by game:",
        f"  Our sizes: {result(rows)}",
        f"  Same size on all: {result(rows, normal=True)}",
        "  Compare the percentages. The groups below count every bet at the same size:",
        group("Started at 95c or more", lambda o: round(100 * o.start, 2) >= 95),
        group("Started at 96c or more (also in the line above)", lambda o: round(100 * o.start, 2) >= 96),
        group("Started below 95c", lambda o: round(100 * o.start, 2) < 95),
        group("Tennis", tennis),
        group("Other sports", lambda o: not tennis(o)),
    ]


def format_report(folder: Path, settings: Settings, price: int = 70) -> str:
    checks, lines = read_lines(folder / "checks.jsonl"), read_lines(folder / "orders.jsonl")
    account = load_account(folder, settings, price)
    filled = {line["ticker"] for line in lines if line["type"] == "fill"}
    ends = [line for line in lines if line["type"] == "end"]
    bets = [line for line in ends if line["ticker"] in filled]
    skipped = Counter(line["skipped"] for line in checks if line.get("skipped"))
    canceled = Counter(line["why"] for line in lines if line["type"] == "cancel")
    held = sum(o.filled is not None for o in account.open.values())
    text = [
        f"Orders at {price}c",
        f"Games checked: {sum(not c.get('missed') for c in checks)}   "
        f"missed because the program was off or late: {sum(bool(c.get('missed')) for c in checks)}",
        f"Orders placed: {sum(bool(c.get('order')) for c in checks)}   filled: {len(filled)}   "
        f"never filled: {len(ends) - len(bets)}   still waiting: {len(account.open) - held}",
        *(f"  skipped, {why}: {n}" for why, n in skipped.items()),
        *(f"  canceled, {why}: {n}" for why, n in canceled.items()),
        f"Bets held now: {held}   finished: {len(bets)}   won: {sum(b['paid'] > 0.5 for b in bets)}",
        f"Money committed: {dollars(account.committed_cents)} "
        f"(limit {dollars(account.bankroll_cents * settings.max_committed_pct / 100)})",
        f"Bankroll: {dollars(settings.bankroll_dollars * 100)} -> {dollars(account.bankroll_cents)}",
    ]
    if bets:
        need = price + 100 * config.FEE_MAKER_RATE * price / 100 * (1 - price / 100)
        text.append(f"Won {100 * sum(b['paid'] for b in bets) / len(bets):.1f}% of finished bets, "
                    f"needs {need:.1f}% to break even. Do not judge it before 600 bets.")
    orders = {c["order"]["ticker"]: Order(**c["order"]) for c in checks if c.get("order")}
    text += size_report(orders, bets)
    return "\n".join(text)


def main() -> None:
    parser = argparse.ArgumentParser(description="Practice run of the 70c and 80c favorites orders. Places nothing.")
    parser.add_argument("--settings", default=SETTINGS_FILE, help="money settings (default: config/favorite_dips.yaml)")
    commands = parser.add_subparsers(dest="command", required=True)
    runner = commands.add_parser("run", help="find games and follow practice orders")
    runner.add_argument("--minutes", type=float, default=0, help="stop after this long (default: until Ctrl+C)")
    commands.add_parser("report", help="show the results so far")
    args = parser.parse_args()
    try:
        settings = load_settings(args.settings)
    except (OSError, ValueError) as exc:
        raise SystemExit(f"[dips] {exc}")
    try:
        run(settings, args.minutes) if args.command == "run" else print(
            "\n\n".join(format_report(practice_dir(price), settings, price) for price in ORDER_PRICES))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
