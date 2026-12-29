"""
tools/favorite_dips_live.py — REAL MONEY: the 70c and 80c favorites orders, one contract each

It answers what practice cannot: do our own waiting orders fill when past prices say they
would, and do the filled ones win as often as in the past-price tests?

Same games, same moment and same rule as tools/favorite_dips.py. For every real order it
also works out whether prices alone would have called it filled, so each order is compared
with itself.

  python tools/favorite_dips_live.py demo-check   # no real money: places and cancels on Kalshi's demo site
  python tools/favorite_dips_live.py cash         # only reads: the cash that these orders can use
  python tools/favorite_dips_live.py run          # REAL MONEY, asks for YES first
  python tools/favorite_dips_live.py report
  python tools/favorite_dips_live.py cancel       # take back every waiting order of this test

It only ever buys one contract per order, never sells, and only cancels its own orders.
Files go to data/favorite_dips_live/ (KALSHI_DATA_DIR). What run says, and why it stopped, is
in log.txt there. See docs/FAVORITE_DIPS_LIVE.md.
"""

from __future__ import annotations

import argparse
import contextlib
import http.client
import json
import math
import os
import sys
import time
import traceback
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterator, TextIO

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import yaml

import config
from credentials.env_credentials import CredentialError
from orchestration.instance_lock import acquire_instance_lock
from risk import push_alert
from strategy.favorite_dips import ORDER_PRICES, Order, choose, order_cost
from tools.favorite_dips import POLL_SECONDS, DipFinder, dollars, ended_markets, timestamp
from tools.favorites_shadow import LIST_EVERY, Recorder, get, pick, read_lines
from trading.order_client import AccessRefused, OrderClient

SETTINGS_FILE = Path(__file__).resolve().parent.parent / "config" / "favorite_dips_live.yaml"
HIGHEST_CAP = 100               # dollars. Going over it takes a code change, not a typo in the settings
LOOKS_BEFORE_MISSING = 3        # an order with no clear answer is given up after this many looks
SECONDS_BEFORE_MISSING = 300    # and this long
EARLY_SECONDS = 300             # canceled this long before the end: not a fair comparison
PAST_WIN_RATE = {70: 73.7, 80: 83.2}    # unused past games since August 2026
LOG_LIMIT = 5_000_000           # bytes. A longer log is set aside at the next start
PARTS = {0: "football, hockey, soccer, fighting, esports, cricket", 3: "basketball, tennis, baseball"}


class Halt(RuntimeError):
    """Something is wrong enough that no more orders may be sent."""


def live_dir() -> Path:
    path = Path(config.DATA_DIR) / "favorite_dips_live"
    path.mkdir(parents=True, exist_ok=True)
    return path


def load_cap_cents(path: str | Path) -> int:
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict) or set(data) != {"max_loss_dollars"}:
        raise ValueError(f"{path} must hold max_loss_dollars and nothing else")
    value = data["max_loss_dollars"]
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 1 <= value <= HIGHEST_CAP:
        raise ValueError(f"max_loss_dollars must be a number from 1 to {HIGHEST_CAP}, not {value!r}")
    return round(value * 100)


@dataclass
class LiveOrder:
    id: str                     # our own id, which Kalshi stores with the order
    event: str
    ticker: str
    side: str
    price: int                  # cents
    start: float                # the favorite's price when we looked, in dollars
    placed: float
    # "sent" (no clear answer yet), "waiting", "filled", "canceled", "refused" or "missing"
    status: str = "sent"
    order_id: str = ""
    why: str = ""
    filled: float = 0.0         # contracts. Kalshi can fill part of one
    fees_cents: float = 0.0
    changed: float = 0.0        # when Kalshi last changed it
    price_fill: float | None = None     # when prices alone say it filled
    end: dict[str, Any] | None = None
    looks: int = 0

    @property
    def live(self) -> bool:
        return self.status in ("sent", "waiting")

    @property
    def cost_cents(self) -> float:
        """The most this order can still lose."""
        if self.live:
            return max(order_cost(1, self.price), self.price + self.fees_cents)
        return self.filled * self.price + self.fees_cents


@dataclass
class Book:
    """Every order of this test, rebuilt from the saved lines after a restart."""

    folder: Path
    cap_cents: int
    orders: dict[str, LiveOrder] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self._path = self.folder / "orders.jsonl"
        for line in read_lines(self._path):
            self._apply(line)

    def write(self, kind: str, own_id: str, /, **more: Any) -> None:
        """Saved on disk before it counts, so a crash cannot lose an order that was sent."""
        line = {"type": kind, "id": own_id, **more}
        with self._path.open("a+b") as fh:
            if fh.tell():       # finish a line that a crash cut off
                fh.seek(-1, os.SEEK_END)
                if fh.read(1) != b"\n":
                    fh.write(b"\n")
            fh.write(json.dumps(line, separators=(",", ":")).encode() + b"\n")
            fh.flush()
            os.fsync(fh.fileno())
        self._apply(line)

    def _apply(self, line: dict[str, Any]) -> None:
        values = {k: v for k, v in line.items() if k not in ("type", "id")}
        if line["type"] == "send":
            self.orders[line["id"]] = LiveOrder(id=line["id"], **values)
        elif line["type"] == "end":
            self.orders[line["id"]].end = values
        else:       # "state" and "price_fill"
            for key, value in values.items():
                setattr(self.orders[line["id"]], key, value)

    @property
    def open(self) -> list[LiveOrder]:
        """Orders whose game has not paid out yet."""
        return [o for o in self.orders.values() if o.end is None and o.status != "refused"]

    @property
    def net_cents(self) -> float:
        return round(sum(o.end["profit_cents"] for o in self.orders.values() if o.end), 2)

    @property
    def committed_cents(self) -> float:
        return round(sum(o.cost_cents for o in self.open), 2)

    def has_room(self, price: int) -> bool:
        """Even if every open order fills and loses, the test must not lose more than the cap.
        Winnings do not raise the cap."""
        lost = max(0.0, -self.net_cents)
        return lost + self.committed_cents + order_cost(1, price) <= self.cap_cents


class LiveTest(Recorder):
    """Looks at each game once (Recorder does the timing), sends the orders and follows them."""

    def __init__(self, folder: Path, cap_cents: int, client: OrderClient, fetch: Callable[..., dict] = get,
                 now: Callable[[], float] = time.time) -> None:
        super().__init__(folder, fetch, now)
        self.book = Book(folder, cap_cents)
        # After a crash between sending and saving the check, the game must not be ordered again.
        self._done |= {o.event for o in self.book.orders.values()}
        self._client = client
        self._strict = True
        self._dips = {price: DipFinder(fetch, now) for price in ORDER_PRICES}

    # ── Placing ──────────────────────────────────────────────────────────────

    def _decide(self, markets: list[dict[str, Any]]) -> dict[str, Any]:
        choice = choose(pick([m for m in markets if m.get("status") == "active"]))
        if choice is None:
            return {}
        event = markets[0]["event_ticker"]
        ordered = {o.price for o in self.book.orders.values() if o.event == event}
        # We look at a game once, before ordering, so anything held in it is not from this test.
        if not ordered and self._client.positions(event_ticker=event):
            say(f"skip   {event}: you already hold something in this game")
            return {"ticker": choice["ticker"], "skipped": {str(p): "own position" for p in ORDER_PRICES}}
        skipped = {}
        for price in ORDER_PRICES:
            if price in ordered:
                continue
            if self.book.has_room(price):
                self._send(event, choice, price)
            else:
                skipped[str(price)] = "money cap"
                say(f"skip   {choice['ticker']} at {price}c: money cap")
        return {"ticker": choice["ticker"], "side": choice["side"], "start": choice["middle"],
                **({"skipped": skipped} if skipped else {})}

    def _send(self, event: str, choice: dict[str, Any], price: int) -> None:
        order_id = f"dips{price}-{uuid.uuid4()}"
        self.book.write("send", order_id, event=event, ticker=choice["ticker"], side=choice["side"], price=price,
                        start=choice["middle"], placed=self._now())
        sent = self._client.buy(choice["ticker"], choice["side"], price, order_id)
        text = f"{choice['ticker']} {choice['side']} at {price}c"
        if sent.outcome == "placed":
            self.book.write("state", order_id, status="waiting", order_id=sent.order_id)
            say(f"order  {text} x 1, now {100 * choice['middle']:.1f}c")
        elif sent.outcome == "refused":
            self.book.write("state", order_id, status="refused", why=sent.why)
            say(f"REFUSED {text}: {sent.why}" + (" (see 'Cash' in docs/FAVORITE_DIPS_LIVE.md)" if "balance" in sent.why else ""))
        else:
            say(f"no clear answer about {text} ({sent.why}), looking it up")

    # ── Following ────────────────────────────────────────────────────────────

    def follow_orders(self) -> None:
        if not self.book.open:
            return
        self._step_aside()
        # Ended games first: what we then read about their orders is final.
        ended, archived = ended_markets(self._get, [o.ticker for o in self.book.open])
        self.update_orders(ended)
        for price, finder in self._dips.items():
            mine = {o.ticker: o for o in self.book.open
                    if o.price == price and o.price_fill is None and o.status != "missing" and o.ticker not in archived}
            for found, at in finder.find([Order(o.ticker, o.event, o.side, o.start, 1, o.placed, price=price)
                                          for o in mine.values()]):
                self.book.write("price_fill", mine[found.ticker].id, price_fill=at)
        for order in sorted(self.book.open, key=lambda o: (ended.get(o.ticker) or {}).get("close_time", "")):
            if order.ticker in ended and not order.live:
                self._finish(order, ended[order.ticker], order.ticker in archived)

    def _step_aside(self) -> None:
        """Our buy would close a position you opened on the other side, so take our order back."""
        waiting = [o for o in self.book.open if o.status == "waiting"]
        if not waiting:
            return
        held = self._client.positions()
        for order in waiting:
            if held.get(order.ticker, 0) * (1 if order.side == "yes" else -1) < 0:
                say(f"cancel {order.ticker} at {order.price}c: you hold the other side")
                self._client.cancel(order.order_id, order.ticker)

    def update_orders(self, ended: dict[str, Any]) -> None:
        """Ask Kalshi about every open order. Its answer is the only thing that counts as a fill."""
        orders = self.book.open
        if not orders:
            return
        listed = {raw.get("client_order_id"): raw for raw in self._client.orders(sorted({o.event for o in orders}))}
        for order in orders:
            raw = listed.get(order.id)
            if raw is None and order.order_id and order.ticker in ended:     # old orders move to the archive
                raw = {r.get("client_order_id"): r for r in self._client.archived_orders(order.ticker)}.get(order.id)
            if raw is not None:
                self._update(order, raw)
            elif order.order_id:
                say(f"WARNING {order.ticker} at {order.price}c is not in Kalshi's list, will ask again")
            elif order.status == "sent":
                order.looks += 1
                if order.looks >= LOOKS_BEFORE_MISSING and self._now() - order.placed >= SECONDS_BEFORE_MISSING:
                    self.book.write("state", order.id, status="missing")
                    say(f"never placed: {order.ticker} at {order.price}c")

    def _update(self, order: LiveOrder, raw: dict[str, Any]) -> None:
        price = round(100 * float(raw[f"{order.side}_price_dollars"]), 2)
        if self._strict and (raw["ticker"], raw["outcome_side"], price) != (order.ticker, order.side, order.price):
            self._client.cancel(raw["order_id"], raw["ticker"])
            raise Halt(f"Kalshi shows {raw['ticker']} {raw['outcome_side']} at {price}c, "
                       f"but we ordered {order.ticker} {order.side} at {order.price}c")
        status = {"resting": "waiting", "executed": "filled", "canceled": "canceled"}[raw["status"]]
        filled = float(raw["fill_count_fp"])
        if (status, filled) == (order.status, order.filled) and order.order_id:
            return
        if filled > order.filled:
            say(f"FILLED {order.ticker} {order.side} at {order.price}c x {filled:g}")
        elif status == "canceled":
            say(f"closed {order.ticker} at {order.price}c, not filled")
        fees = 100 * sum(float(raw.get(f"{kind}_fees_dollars") or 0) for kind in ("maker", "taker"))
        self.book.write("state", order.id, status=status, order_id=raw["order_id"], filled=filled,
                        fees_cents=round(fees, 2),
                        changed=timestamp(raw["last_update_time"]) if raw.get("last_update_time") else self._now())

    def _finish(self, order: LiveOrder, market: dict[str, Any], archived: bool) -> None:
        at = timestamp(market["close_time"])
        paid = float(market["settlement_value_dollars"])
        paid = paid if order.side == "yes" else round(1 - paid, 4)
        # Same as the practice program: a loser's price passes ours on its way to zero.
        if order.price_fill is None and paid == 0 and order.status != "missing":
            self.book.write("price_fill", order.id, price_fill=at)
        why = ""
        if order.status == "missing":
            why = "never placed"
        elif order.status == "canceled" and order.changed < at - EARLY_SECONDS:
            why = "canceled before the end"
        elif archived and order.price_fill is None:
            why = "prices no longer available"
        profit = round(order.filled * 100 * paid - order.cost_cents, 2)
        self.book.write("end", order.id, at=at, paid=paid, profit_cents=profit, **({"not_compared": why} if why else {}))
        say(f"end    {order.ticker} at {order.price}c " + (
            f"paid {100 * paid:.0f}c, profit {dollars(profit)}, test so far {dollars(self.book.net_cents)}"
            if order.filled else "never filled"))

    def cancel_waiting(self) -> int:
        """Take back every waiting order of this test. Returns how many are still out there."""
        self._strict = False        # one odd order must not keep the others from being canceled
        for attempt in range(3):
            if attempt:
                time.sleep(2)
            self.update_orders({})
            for order in [o for o in self.book.open if o.status == "waiting"]:
                self._client.cancel(order.order_id, order.ticker)
            self.update_orders({})
            left = sum(o.live for o in self.book.open)
            if not left:
                break
        return left


# ── Commands ─────────────────────────────────────────────────────────────────

def say(text: str) -> None:
    print(f"[REAL] {datetime.now():%b %d %H:%M} {text}", flush=True)


class SavedOutput:
    """Writes to log.txt first and then to the window, so the file has the line even if the window is stuck."""

    def __init__(self, path: Path, window: TextIO) -> None:
        self._path, self._window = path, window

    def save(self, text: str) -> None:
        with contextlib.suppress(OSError):      # a full disk or a locked file must not stop the orders
            with self._path.open("a", encoding="utf-8") as fh:
                fh.write(text)

    def write(self, text: str) -> int:
        self.save(text)
        return self._window.write(text)

    def flush(self) -> None:
        self._window.flush()


@contextlib.contextmanager
def saved_output(folder: Path) -> Iterator[None]:
    """Keep everything printed inside, and the reason it ended. A closed window or a PC that
    went off leaves no reason: then the log just ends."""
    path = folder / "log.txt"
    with contextlib.suppress(OSError):
        if path.stat().st_size > LOG_LIMIT:
            path.replace(folder / "log.old.txt")
    out = SavedOutput(path, sys.stdout)
    with contextlib.redirect_stdout(out):
        say("started")
        try:
            yield
        except KeyboardInterrupt:
            say("stopped with Ctrl+C")
            raise
        except SystemExit as exc:       # Python shows this one and the next in the window itself
            out.save(f"{datetime.now():%b %d %H:%M} {exc}\n")
            raise
        except BaseException:
            out.save(f"{datetime.now():%b %d %H:%M} CRASHED\n{traceback.format_exc()}")
            raise
        say("finished")


def attempt(step: Callable[[], None]) -> bool:
    try:
        step()
        return True
    # No connection, or an answer cut short. HTTPException is not an OSError.
    except (OSError, ValueError, KeyError, http.client.HTTPException) as exc:
        say(f"{exc!r}, trying again in a minute")
        return False


def status(book: Book) -> str:
    waiting, held = sum(o.live for o in book.open), sum(o.filled > 0 and not o.live for o in book.open)
    return (f"orders waiting {waiting}, bets held {held}, money in them {dollars(book.committed_cents)}, "
            f"result so far {dollars(book.net_cents)}, most this test can lose {dollars(book.cap_cents)}")


def cash_lines(client: OrderClient, cap_cents: int) -> str:
    cash = client.cash()
    lines = ["Cash these orders can use (Kalshi keeps it in separate parts):"]
    for part, sports in PARTS.items():
        have = cash.get(part, 0.0)
        note = f"   <- under the {dollars(cap_cents)} cap: some orders may be refused" if 100 * have < cap_cents else ""
        lines.append(f"  part {part}, {sports}: {dollars(100 * have)}{note}")
    return "\n".join(lines)


def confirm(book: Book, cash: str, ask: Callable[[str], str] = input) -> bool:
    print("\n=== REAL MONEY ===\n"
          "Buys game winner favorites priced at 90c or more, with one waiting order at 70c and one at 80c per game.\n"
          "  size:            1 contract per order\n"
          f"  one order costs: at most {max(ORDER_PRICES)}c, plus a fee of up to 1c\n"
          f"  whole test:      can lose at most {dollars(book.cap_cents)} (config/favorite_dips_live.yaml)\n"
          f"  now:             {status(book)}\n{cash}\n"
          "Orders stay at Kalshi when this window closes. To take them back: python tools/favorite_dips_live.py cancel\n")
    try:
        return ask("Type YES to trade with real money: ").strip() == "YES"
    except EOFError:
        return False


def run(cap_cents: int, client: OrderClient, minutes: float) -> None:
    test = LiveTest(live_dir(), cap_cents, client)
    if not confirm(test.book, cash_lines(client, cap_cents)):
        raise SystemExit("[REAL] Not started. No order was sent.")
    with saved_output(live_dir()):
        follow(test, minutes)


def follow(test: LiveTest, minutes: float) -> None:
    stop_at = time.monotonic() + minutes * 60 if minutes else math.inf
    next_list = 0.0
    try:
        while time.monotonic() < stop_at:
            began = time.monotonic()
            # New orders only after a good look at the open ones, so the cap is counted on fresh numbers.
            fresh = attempt(test.follow_orders)
            if fresh:
                attempt(test.check_due)
            if began >= next_list and attempt(test.list_games):
                next_list = began + LIST_EVERY
                say(f"games ahead {len(test.waiting)}, {status(test.book)}")
            if fresh:
                attempt(test.check_due)
            time.sleep(max(0.0, min(POLL_SECONDS - (time.monotonic() - began), stop_at - time.monotonic())))
    except (Halt, AccessRefused) as exc:
        push_alert.send_in_background("Favorites test stopped", "It will not place more orders. See the window on the PC.")
        raise SystemExit(f"[REAL] STOPPED: {exc}. No more orders will be sent. Waiting orders are still at Kalshi.")
    finally:
        waiting = sum(o.live for o in test.book.open)
        if waiting:
            say(f"{waiting} orders are still waiting at Kalshi and can fill. To take them back, use the cancel command.")


def cancel(cap_cents: int, client: OrderClient) -> None:
    left = LiveTest(live_dir(), cap_cents, client).cancel_waiting()
    if left:
        raise SystemExit(f"[REAL] {left} orders could not be confirmed as canceled. Try again, or cancel them in the Kalshi app.")
    say("No order of this test is waiting any more. Bets already filled are held to the end.")


def demo_check(client: OrderClient) -> None:
    """Send, find and cancel one order per side on Kalshi's demo site, at 1c so that it cannot fill."""
    cash = client.cash()
    page = client.get("/markets", status="open", limit=1000, mve_filter="exclude")
    market = next((m for m in page.get("markets", [])
                   if float(m.get("yes_ask_dollars") or 0) > 0.05 and 0 < float(m.get("yes_bid_dollars") or 0) < 0.95
                   and cash.get(int(m.get("exchange_index") or 0), 0) >= 1), None)
    if market is None:
        raise SystemExit("[demo] No market to try with. The demo account may have no cash.")
    for side in ("yes", "no"):
        order_id = f"demo-{uuid.uuid4()}"
        sent = client.buy(market["ticker"], side, 1, order_id)
        if sent.outcome != "placed":
            raise SystemExit(f"[demo] {side}: order {sent.outcome}: {sent.why}")

        def look() -> dict[str, Any]:
            for _ in range(10):
                for raw in client.orders([market["event_ticker"]]):
                    if raw.get("client_order_id") == order_id:
                        return raw
                time.sleep(1)
            raise SystemExit(f"[demo] {side}: the order is not in Kalshi's list")

        raw = look()
        seen = (raw["outcome_side"], round(100 * float(raw[f"{side}_price_dollars"]), 2), raw["status"],
                float(raw["remaining_count_fp"]))
        canceled = client.cancel(sent.order_id, market["ticker"])
        if seen != (side, 1, "resting", 1):
            raise SystemExit(f"[demo] {side}: Kalshi shows a different order than we sent: {seen}")
        for _ in range(10):
            if not canceled or look()["status"] == "canceled":
                break
            time.sleep(1)
        else:
            canceled = False
        if not canceled:
            raise SystemExit(f"[demo] {side}: the order could not be canceled")
        print(f"[demo] {side}: placed, found with the right side and price, canceled")
    client.positions()
    print("[demo] All good. No real money was used.")


def format_report(book: Book, checks: list[dict[str, Any]]) -> str:
    text = [f"REAL MONEY: {status(book)}",
            f"Games checked: {sum(not c.get('missed') for c in checks)}   "
            f"missed because the program was off or late: {sum(bool(c.get('missed')) for c in checks)}"]
    for price in ORDER_PRICES:
        orders = [o for o in book.orders.values() if o.price == price]
        done = [o for o in orders if o.end]
        fair = [o for o in done if not o.end.get("not_compared")]
        left_out = Counter(o.end["not_compared"] for o in done if o.end.get("not_compared"))
        skipped = Counter(c["skipped"][str(price)] for c in checks if (c.get("skipped") or {}).get(str(price)))
        refused = Counter(o.why for o in orders if o.status == "refused")
        text += ["", f"Orders at {price}c: {len(orders) - sum(refused.values())} sent, {len(done)} finished",
                 *(f"  skipped, {why}: {n}" for why, n in skipped.items()),
                 *(f"  refused by Kalshi, {why}: {n}" for why, n in refused.items()),
                 *(f"  not compared, {why}: {n}" for why, n in left_out.items())]
        if fair:
            said = [o for o in fair if o.price_fill is not None]
            both = [o for o in said if o.filled]
            only_price, only_real = [o for o in said if not o.filled], [o for o in fair if o.filled and o.price_fill is None]
            text += [f"  Do our orders fill? Past-price method says {len(said)} filled, ours really did in {len(both)} of those.",
                     f"    {won(only_price, 'filled by price only')}; {won(only_real, 'filled for real only')}"]
        real = [o for o in done if o.filled]
        if real:
            size = sum(o.filled for o in real)
            rate = 100 * sum(o.filled * o.end["paid"] for o in real) / size
            profit = sum(o.end["profit_cents"] for o in real) / size
            text += [f"  Do the filled ones win? {rate:.1f}% of {len(real)}, against {PAST_WIN_RATE[price]}% in past games.",
                     f"  Profit after fees: {profit:+.1f}c per contract"]
    text += ["", "The 70c and 80c orders are on the same games, so do not add up their results.",
             "The fill answer needs about 50 fills by price. The win rate needs several hundred."]
    return "\n".join(text)


def won(orders: list[LiveOrder], name: str) -> str:
    return f"{name}: {len(orders)}" + (f", won {sum(o.end['paid'] > 0.5 for o in orders)}" if orders else "")


def main() -> None:
    parser = argparse.ArgumentParser(description="REAL MONEY: 70c and 80c favorites orders, one contract each.")
    parser.add_argument("--settings", default=SETTINGS_FILE, help="default: config/favorite_dips_live.yaml")
    commands = parser.add_subparsers(dest="command", required=True)
    runner = commands.add_parser("run", help="REAL MONEY: place and follow orders, asks for YES first")
    runner.add_argument("--minutes", type=float, default=0, help="stop after this long (default: until Ctrl+C)")
    commands.add_parser("cancel", help="take back every waiting order of this test")
    commands.add_parser("report", help="show the results so far")
    commands.add_parser("cash", help="show the cash these orders can use (only reads)")
    commands.add_parser("demo-check", help="try placing and canceling on Kalshi's demo site, no real money")
    args = parser.parse_args()
    try:
        cap_cents = load_cap_cents(args.settings)
        if args.command == "report":
            folder = live_dir()
            print(format_report(Book(folder, cap_cents), read_lines(folder / "checks.jsonl")))
        elif args.command == "demo-check":
            demo_check(OrderClient("demo"))
        elif args.command == "cash":
            print(cash_lines(OrderClient("production"), cap_cents))
        else:
            lock = acquire_instance_lock(live_dir() / "orders")
            if lock is None:
                raise SystemExit("[REAL] Already running in another window. Stop it there first with Ctrl+C.")
            client = OrderClient("production")
            run(cap_cents, client, args.minutes) if args.command == "run" else cancel(cap_cents, client)
    except (OSError, ValueError, CredentialError, AccessRefused) as exc:
        raise SystemExit(f"[REAL] {exc}")
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
