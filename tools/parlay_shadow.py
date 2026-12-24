"""
tools/parlay_shadow.py — practice-only parlay pricer (places nothing)

Bettors ask for a price on a parlay (Kalshi calls them combos) and sellers answer.
This tool watches those requests, records what we would have charged, and later
compares that with the price the bettor paid and how the parlay ended.

It only reads. There is no code here that sends a quote or an order, and
tests/test_parlay_shadow.py checks that.

  # Record live requests. Needs the production key in .env.
  python tools/parlay_shadow.py record
  python tools/parlay_shadow.py record --minutes 60 --per-minute 5

  # Compare with what happened. No key needed. Parlays settle when their last game ends.
  python tools/parlay_shadow.py report
  python tools/parlay_shadow.py report --last-look

Files go to data/parlay_shadow/ (KALSHI_DATA_DIR). The report shares Kalshi's
request limit with a running bot, so it is slow on purpose (2 requests a second).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import aiohttp
import websockets

import config
from credentials.credential_manager import CredentialManager
from credentials.env_credentials import CredentialError
from discovery.parlay_shadow import (
    MARGINS,
    Sale,
    fair_value,
    first_sale,
    parse_time,
    score,
    side_prices,
    skip_reason,
)

# Demo has no real bettors, so this tool always reads production:
# config.PROD_BASE_URL and config.PROD_WS_URL, whatever KALSHI_ENV says.
WS_PATH = "/trade-api/ws/v2"


def shadow_dir() -> Path:
    path = Path(config.DATA_DIR) / "parlay_shadow"
    path.mkdir(parents=True, exist_ok=True)
    return path


class RefusedError(RuntimeError):
    """Kalshi refused something that retrying will not fix."""


class ReadOnlyClient:
    """Public Kalshi data. GET is the only thing it can do."""

    def __init__(self, session: aiohttp.ClientSession, min_interval: float = 0.0) -> None:
        self._session = session
        self._min_interval = min_interval
        self._next_at = 0.0

    async def get(self, path: str, **params: Any) -> dict[str, Any]:
        for attempt in range(8):
            wait = self._next_at - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            self._next_at = time.monotonic() + self._min_interval
            async with self._session.get(config.PROD_BASE_URL + path, params=params) as resp:
                if resp.status == 429 or resp.status >= 500:
                    await asyncio.sleep(min(0.5 * 2**attempt, 15))
                    continue
                resp.raise_for_status()
                return await resp.json()
        raise RuntimeError(f"Kalshi kept refusing {path}")

    async def markets(self, tickers: Iterable[str]) -> list[dict[str, Any]]:
        tickers = list(tickers)
        found: list[dict[str, Any]] = []
        for i in range(0, len(tickers), 50):
            data = await self.get("/markets", tickers=",".join(tickers[i : i + 50]), limit=1000)
            found += data.get("markets", [])
        return found


class PriceBoard:
    """Latest YES bid and ask per market, from the live price stream."""

    def __init__(self) -> None:
        self._prices: dict[str, tuple[float, float, float]] = {}

    def clear(self) -> None:
        self._prices.clear()

    def update(self, msg: dict[str, Any], at: float | None = None) -> None:
        """Store a price unless a newer one is already there."""
        ticker = msg.get("market_ticker") or msg.get("ticker")
        bid, ask = msg.get("yes_bid_dollars"), msg.get("yes_ask_dollars")
        if not ticker or bid is None or ask is None:
            return
        at = time.monotonic() if at is None else at
        old = self._prices.get(ticker)
        if old is None or at >= old[2]:
            self._prices[ticker] = (float(bid), float(ask), at)

    def get(self, ticker: str) -> tuple[float, float] | None:
        price = self._prices.get(ticker)
        return price[:2] if price else None


class Recorder:
    def __init__(
        self,
        client: ReadOnlyClient,
        *,
        per_minute: int = 5,
        recheck_seconds: float = 3.0,
        out_dir: Path | None = None,
    ) -> None:
        self._client = client
        self._per_minute = per_minute
        self._recheck_seconds = recheck_seconds
        self._out_dir = out_dir or shadow_dir()
        self._minute = -1
        self._taken = 0
        self._tasks: set[asyncio.Task] = set()
        self.board = PriceBoard()
        self.counts: Counter[str] = Counter()

    def handle(self, raw: str | bytes) -> None:
        """Process one stream message. Never waits, so prices stay current."""
        message = json.loads(raw)
        kind, msg = message.get("type"), message.get("msg") or {}
        if kind == "ticker":
            self.board.update(msg)
        elif kind == "rfq_created":
            self._on_request(msg)
        elif kind == "error":
            # Without either stream there is nothing worth recording.
            raise RefusedError(f"Kalshi refused a stream (request {message.get('id')}): {msg}")

    def _on_request(self, rfq: dict[str, Any]) -> None:
        self.counts["seen"] += 1
        legs = rfq.get("mve_selected_legs") or []
        reason = "not_parlay" if not legs else skip_reason(legs)
        if reason:
            self.counts[f"skip_{reason}"] += 1
            return
        self.counts["priceable"] += 1
        minute = int(time.time() // 60)
        if minute != self._minute:
            self._minute, self._taken = minute, 0
        if self._taken >= self._per_minute:
            return
        self._taken += 1
        task = asyncio.create_task(self._record(rfq, time.monotonic()))
        self._tasks.add(task)
        task.add_done_callback(self._finished)

    def _finished(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception():
            self.counts["failed"] += 1
            print(f"[parlay] could not record a request: {task.exception()!r}")

    async def _record(self, rfq: dict[str, Any], arrived: float) -> None:
        legs = rfq["mve_selected_legs"]
        missing = [leg["market_ticker"] for leg in legs if self.board.get(leg["market_ticker"]) is None]
        if missing:
            asked = time.monotonic()
            for market in await self._client.markets(missing):
                self.board.update(market, at=asked)
        first = self._leg_prices(legs)
        if first is None:
            self.counts["skip_no_price"] += 1
            return
        priced_ms = round((time.monotonic() - arrived) * 1000)
        await asyncio.sleep(self._recheck_seconds)
        now = datetime.now(timezone.utc)
        self._write(now, {
            "recorded_at": now.isoformat(),
            "rfq_id": rfq["id"],
            "market_ticker": rfq["market_ticker"],
            "requested_at": rfq["created_ts"],
            "contracts": rfq.get("contracts_fp"),
            "target_cost": rfq.get("target_cost_dollars"),
            "legs": [[leg["market_ticker"], leg["side"]] for leg in legs],
            "prices": first,
            "recheck": self._leg_prices(legs),
            "looked_up": len(missing),
            "priced_ms": priced_ms,
        })
        self.counts["recorded"] += 1

    def _leg_prices(self, legs: list[dict[str, Any]]) -> list[list[float]] | None:
        prices = []
        for leg in legs:
            book = self.board.get(leg["market_ticker"])
            side = side_prices(*book, leg["side"]) if book else None
            if side is None:
                return None
            prices.append([round(p, 4) for p in side])
        return prices

    def _write(self, now: datetime, record: dict[str, Any]) -> None:
        path = self._out_dir / f"requests-{now:%Y-%m-%d}.jsonl"
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, separators=(",", ":")) + "\n")

    async def finish(self) -> None:
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)


def subscriptions() -> list[dict[str, Any]]:
    """The only messages this tool ever sends on the stream."""
    return [
        {"id": 1, "cmd": "subscribe", "params": {"channels": ["communications"]}},
        # No market list means every market.
        {"id": 2, "cmd": "subscribe", "params": {"channels": ["ticker"]}},
    ]


async def _connect(headers: dict[str, str]):
    options = {"ping_interval": 20, "ping_timeout": 20, "max_queue": 10_000}
    try:
        return await websockets.connect(config.PROD_WS_URL, additional_headers=headers, **options)
    except TypeError:  # websockets before 14 uses the older name
        return await websockets.connect(config.PROD_WS_URL, extra_headers=headers, **options)


async def _stream(recorder: Recorder, credentials: CredentialManager) -> None:
    ws = await _connect(credentials.sign_request("GET", WS_PATH))
    try:
        recorder.board.clear()  # prices from before a disconnect may be old
        for subscription in subscriptions():
            await ws.send(json.dumps(subscription))
        while True:
            recorder.handle(await asyncio.wait_for(ws.recv(), timeout=60))
    finally:
        await ws.close()


async def _status(recorder: Recorder) -> None:
    while True:
        await asyncio.sleep(60)
        print(f"[parlay] {datetime.now():%H:%M} {_describe(recorder.counts)}", flush=True)


def _describe(counts: Counter[str]) -> str:
    return (
        f"requests seen {counts['seen']}, could price {counts['priceable']}, "
        f"recorded {counts['recorded']}, no leg price {counts['skip_no_price']}, "
        f"same-game {counts['skip_same_game']}"
    )


async def record(minutes: float, per_minute: int) -> None:
    credentials = CredentialManager(env="production")
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
        recorder = Recorder(ReadOnlyClient(session), per_minute=per_minute)
        print(f"[parlay] Recording to {shadow_dir()}. Practice only: nothing is sent to the market.")

        async def run() -> None:
            delay = 1.0
            while True:
                started = time.monotonic()
                try:
                    await _stream(recorder, credentials)
                except RefusedError:
                    raise
                except Exception as exc:
                    if time.monotonic() - started > 60:
                        delay = 1.0
                    print(f"[parlay] disconnected ({exc!r}), retrying in {delay:.0f}s", flush=True)
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, 60)

        status = asyncio.create_task(_status(recorder))
        try:
            await asyncio.wait_for(run(), timeout=minutes * 60 if minutes else None)
        except asyncio.TimeoutError:
            pass
        finally:
            status.cancel()
            await recorder.finish()
            print(f"[parlay] {_describe(recorder.counts)}")


# ── Report ───────────────────────────────────────────────────────────────────

def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    rows = []
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue  # half-written last line after a crash
    return rows


async def fetch_outcomes(client: ReadOnlyClient, requests: list[dict], known: dict[str, dict]) -> list[dict]:
    """Payout and first sale for every settled request not already looked up."""
    todo = [r for r in requests if r["rfq_id"] not in known]
    markets = {m["ticker"]: m for m in await client.markets(sorted({r["market_ticker"] for r in todo}))}
    fresh = []
    for request in todo:
        market = markets.get(request["market_ticker"])
        if not market or market.get("status") != "finalized" or not market.get("settlement_value_dollars"):
            continue
        paid = None
        if float(market.get("volume_fp") or 0) > 0:
            trades = await client.get("/markets/trades", ticker=request["market_ticker"], limit=1000)
            paid = first_sale(trades.get("trades", []), parse_time(request["requested_at"]))
        fresh.append({
            "rfq_id": request["rfq_id"],
            "paid": paid,
            "payout": float(market["settlement_value_dollars"]),
        })
    return fresh


def build_sales(requests: list[dict], outcomes: dict[str, dict]) -> list[Sale]:
    """One Sale per parlay sold. Repeat requests for one sale count once."""
    sales, used = [], set()
    for request in sorted(requests, key=lambda r: r["requested_at"], reverse=True):
        outcome = outcomes.get(request["rfq_id"])
        key = request["market_ticker"]
        if not outcome or outcome["paid"] is None or key in used:
            continue
        used.add(key)
        recheck = request.get("recheck")
        sales.append(Sale(
            # Kalshi's sports day runs past midnight UTC, so group by US Eastern date.
            day=str(parse_time(request["requested_at"]).astimezone(ZoneInfo("America/New_York")).date()),
            fair=fair_value(request["prices"]),
            recheck_fair=fair_value(recheck) if recheck else None,
            paid=outcome["paid"],
            payout=outcome["payout"],
        ))
    return sales


def format_report(requests: list[dict], outcomes: dict[str, dict], *, last_look: bool = False) -> str:
    sales = build_sales(requests, outcomes)
    lines = [
        f"Requests recorded: {len(requests)}   settled: {len(outcomes)}   sold: {len(sales)}"
        f"   days: {len({s.day for s in sales})}",
    ]
    if not sales:
        return "\n".join(lines + ["Nothing to score yet. Parlays settle when their last game ends."])
    speed = sorted(r["priced_ms"] for r in requests)
    n = len(sales)
    lines += [
        f"Time to price a request: median {speed[len(speed) // 2]} ms, slowest 5% over {speed[int(len(speed) * 0.95)]} ms",
        f"Average price: ours before margin {100 * sum(s.fair for s in sales) / n:.1f}c, "
        f"paid {100 * sum(s.paid for s in sales) / n:.1f}c, payout {100 * sum(s.payout for s in sales) / n:.1f}c",
        "",
        "If we had answered each request (per contract, after the maker fee):",
        f"{'margin':>7} {'we win':>12} {'we charge':>10} {'we pay out':>11} {'net':>8} {'+/-':>6} {'on capital':>11}",
    ]
    for margin in MARGINS:
        r = score(sales, margin, last_look=last_look)
        if not r.wins:
            lines.append(f"{margin:>7.0%} {'0':>12}")
            continue
        error = f"{100 * r.error:.1f}" if r.error is not None else "n/a"
        lines.append(
            f"{margin:>7.0%} {f'{r.wins} ({r.wins / r.sales:.0%})':>12} {100 * r.avg_quote:>9.1f}c "
            f"{100 * r.avg_payout:>10.1f}c {100 * r.net_per_contract:>+7.1f}c {error:>6} {r.return_on_capital:>+11.1%}"
        )
    lines += [
        "",
        "+/- is the 95% range and needs 5 days of wins. A result inside it is not evidence of a profit.",
        "This assumes the bettor takes the lowest price and that other sellers would not have undercut us.",
    ]
    return "\n".join(lines)


async def report(last_look: bool) -> None:
    folder = shadow_dir()
    requests = [r for path in sorted(folder.glob("requests-*.jsonl")) for r in _read_jsonl(path)]
    store = folder / "outcomes.jsonl"
    outcomes = {o["rfq_id"]: o for o in _read_jsonl(store)}
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
        fresh = await fetch_outcomes(ReadOnlyClient(session, min_interval=0.5), requests, outcomes)
    with store.open("a", encoding="utf-8") as fh:
        for outcome in fresh:
            fh.write(json.dumps(outcome) + "\n")
    outcomes.update({o["rfq_id"]: o for o in fresh})
    print(format_report(requests, outcomes, last_look=last_look))


def main() -> None:
    parser = argparse.ArgumentParser(description="Practice-only parlay pricer. Places nothing.")
    commands = parser.add_subparsers(dest="command", required=True)
    rec = commands.add_parser("record", help="record live parlay requests and our price")
    rec.add_argument("--minutes", type=float, default=0, help="stop after this long (default: until Ctrl+C)")
    rec.add_argument("--per-minute", type=int, default=5, help="most requests to record each minute")
    rep = commands.add_parser("report", help="compare our prices with what happened")
    rep.add_argument("--last-look", action="store_true", help="drop wins where the legs moved past our price")
    args = parser.parse_args()
    try:
        if args.command == "record":
            asyncio.run(record(args.minutes, args.per_minute))
        else:
            asyncio.run(report(args.last_look))
    except KeyboardInterrupt:
        pass
    except (CredentialError, RefusedError) as exc:
        sys.exit(f"[parlay] {exc}")


if __name__ == "__main__":
    main()
