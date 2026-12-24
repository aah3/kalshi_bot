"""
ingestion/market_ingestor.py

Maintains a live, in-memory order book for all subscribed Kalshi markets.

Responsibilities:
  - Open and maintain a WebSocket connection to Kalshi's stream endpoint
  - Apply delta updates to a local order book (never trust stale REST snapshots)
  - Compute a real-time fair value (mid-price) for each market
  - Emit normalised tick dicts that the strategy engine consumes
  - Reconnect automatically on disconnect with exponential backoff
"""

import asyncio
import json
import time
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Callable, Coroutine

import websockets
from websockets.exceptions import ConnectionClosedOK

import config
from discovery.orderbook_parse import (
    OrderBookSnapshot,
    _dollars_to_cents,
    _parse_fp_levels,
    _yes_asks_from_no_bids,
)
from ingestion.book_freshness import book_age_seconds, is_book_crossed
from logging_.structured_logger import logger


# ── Data structures ──────────────────────────────────────────────────────────

@dataclass
class Level:
    """A single price level in the order book (in cents, 0–100)."""
    price: int   # cents
    quantity: int


@dataclass
class OrderBook:
    """
    Sparse order book for one Kalshi market (YES side only — NO = 100 - YES).

    Kalshi binary markets have a single YES/NO dimension; the book stores
    YES bid/ask levels. NO prices are the complement.
    """
    ticker: str
    yes_bids: dict[int, int] = field(default_factory=dict)  # price -> qty
    yes_asks: dict[int, int] = field(default_factory=dict)
    last_trade_price: int | None = None
    last_trade_at_us: int = 0
    updated_at_us: int = 0
    # When this book object was first created (≈ when we began watching the
    # market). Used as a grace-window anchor: the WS trade tape only records
    # prints seen *after* connection, so a fresh book legitimately has no trade
    # yet even on an active market. See discovery.live_market.is_tick_live.
    created_at_us: int = field(default_factory=lambda: int(time.time() * 1_000_000))

    @property
    def best_bid(self) -> int | None:
        return max(self.yes_bids) if self.yes_bids else None

    @property
    def best_ask(self) -> int | None:
        return min(self.yes_asks) if self.yes_asks else None

    @property
    def mid_price(self) -> float | None:
        """Fair value estimate: simple mid between best bid and ask."""
        bid, ask = self.best_bid, self.best_ask
        if bid is None or ask is None:
            return None
        return (bid + ask) / 2.0

    @property
    def spread(self) -> int | None:
        bid, ask = self.best_bid, self.best_ask
        if bid is None or ask is None:
            return None
        return ask - bid

    def apply_delta(self, side: str, price: int, delta: int) -> None:
        """
        Apply a quantity delta to a book side.
        delta > 0 → add liquidity   delta < 0 → remove liquidity
        """
        book = self.yes_bids if side == "yes_bid" else self.yes_asks
        new_qty = book.get(price, 0) + delta
        if new_qty <= 0:
            book.pop(price, None)
        else:
            book[price] = new_qty
        self.updated_at_us = int(time.time() * 1_000_000)

    def load_ws_snapshot(self, data: dict[str, Any]) -> bool:
        """
        Populate from a Kalshi ``orderbook_snapshot`` WebSocket payload.

        Supports current ``yes_dollars_fp`` / ``no_dollars_fp`` arrays and the
        legacy nested ``yes`` / ``no`` bid-ask objects.
        """
        self.yes_bids.clear()
        self.yes_asks.clear()

        yes_fp = data.get("yes_dollars_fp")
        no_fp  = data.get("no_dollars_fp")
        if yes_fp is not None or no_fp is not None:
            for price, qty in _parse_fp_levels(yes_fp or []):
                self.yes_bids[price] = qty
            for price, qty in _yes_asks_from_no_bids(_parse_fp_levels(no_fp or [])):
                self.yes_asks[price] = qty
        else:
            yes = data.get("yes")
            if isinstance(yes, dict):
                for level in yes.get("bids", []):
                    self.yes_bids[int(level["price"])] = int(level["quantity"])
                for level in yes.get("asks", []):
                    self.yes_asks[int(level["price"])] = int(level["quantity"])

        self.updated_at_us = int(time.time() * 1_000_000)
        return bool(self.yes_bids or self.yes_asks)

    def load_rest_snapshot(self, snap: OrderBookSnapshot) -> bool:
        """Replace book levels from a REST ``OrderBookSnapshot``."""
        self.yes_bids.clear()
        self.yes_asks.clear()
        for price, qty in snap.yes_bids:
            self.yes_bids[price] = qty
        for price, qty in snap.yes_asks:
            self.yes_asks[price] = qty
        self.updated_at_us = int(snap.fetched_at.timestamp() * 1_000_000)
        return bool(self.yes_bids or self.yes_asks)

    def apply_ws_delta(self, data: dict[str, Any]) -> bool:
        """
        Apply one Kalshi ``orderbook_delta`` message (single-level or legacy batch).
        """
        deltas = data.get("deltas")
        if deltas:
            for delta in deltas:
                self.apply_delta(
                    side=delta["side"],
                    price=int(delta["price"]),
                    delta=int(delta["delta"]),
                )
            return True

        price_dollars = data.get("price_dollars")
        delta_fp      = data.get("delta_fp")
        side          = (data.get("side") or "").lower()
        if price_dollars is None or delta_fp is None or not side:
            return False

        price_c = _dollars_to_cents(price_dollars)
        qty_delta = int(round(float(delta_fp)))

        if side == "yes":
            self.apply_delta("yes_bid", price_c, qty_delta)
        elif side == "no":
            self.apply_delta("yes_ask", 100 - price_c, qty_delta)
        else:
            return False
        return True

    def snapshot(self) -> dict[str, Any]:
        """Return a serialisable point-in-time snapshot of this book."""
        return {
            "ticker":             self.ticker,
            "best_bid":          self.best_bid,
            "best_ask":          self.best_ask,
            "mid_price":         self.mid_price,
            "spread":            self.spread,
            "last_trade_price":  self.last_trade_price,
            "updated_at_us":     self.updated_at_us,
        }


# ── Ingestor ─────────────────────────────────────────────────────────────────

TickCallback = Callable[[dict[str, Any]], Coroutine[Any, Any, None]]
FillCallback = Callable[[dict[str, Any]], None]


def normalize_fill_message(data: dict[str, Any]) -> dict[str, Any]:
    """
    Convert a Kalshi ``fill`` payload to the internal fill dict consumed by
    strategies, the circuit breaker, and the blotter hooks.

    Handles both the WebSocket ``fill`` channel (``market_ticker``) and the REST
    ``/portfolio/fills`` payload (``ticker``) so the same normaliser can be used
    by the fill-reconciliation safety net.
    """
    ticker = data.get("market_ticker") or data.get("ticker") or ""
    side   = (data.get("purchased_side") or data.get("side") or "yes").lower()

    if data.get("yes_price_dollars") is not None:
        yes_price_cents = int(round(float(data["yes_price_dollars"]) * 100))
    elif data.get("yes_price") is not None:
        yes_price_cents = int(data["yes_price"])
    else:
        yes_price_cents = 0

    price_cents = yes_price_cents if side == "yes" else max(100 - yes_price_cents, 0)

    count = int(data.get("count") or 0)
    if data.get("count_fp") is not None:
        try:
            fp_contracts = int(float(data["count_fp"]))
        except (TypeError, ValueError):
            fp_contracts = 0
        # Prefer a positive count_fp, but do not let a 0.00 fp wipe a real count
        # (T-0021 fill stream logged contracts: 0 while Kalshi still held YES).
        contracts = fp_contracts if fp_contracts > 0 else count
    else:
        contracts = count

    size_cents = contracts * price_cents

    return {
        "ticker":     ticker,
        "side":       side,
        "price":      price_cents,
        "yes_price":  yes_price_cents,
        "contracts":  contracts,
        "size_cents": size_cents,
        "order_id":   data.get("order_id", ""),
        "trade_id":   data.get("trade_id", ""),
        "is_taker":   data.get("is_taker"),
        "action":     data.get("action"),
    }


def yes_exit_cents_from_fill(fill: dict[str, Any]) -> int:
    """
    YES-book cents for a closing fill.

    Kalshi sell-YES @ P ≡ buy-NO @ (100-P). The fill stream often reports the
    complementary buy-NO (``side=no``, ``price`` in NO cents after this
    normaliser). The YES exit is ``yes_price`` when present, otherwise
    ``100 - price`` for a NO-side fill.
    """
    yes_price = fill.get("yes_price")
    if yes_price is not None:
        try:
            yp = int(yes_price)
        except (TypeError, ValueError):
            yp = 0
        if yp > 0:
            return yp

    price = int(fill.get("price") or 0)
    side = (fill.get("side") or "yes").lower()
    if side == "no" and 0 < price < 100:
        return 100 - price
    return price


def as_yes_sell_flatten_fill(fill: dict[str, Any]) -> dict[str, Any]:
    """Rewrite a complementary buy-NO stop fill as a YES sell at P cents."""
    yes_px = yes_exit_cents_from_fill(fill)
    contracts = int(fill.get("contracts") or 0)
    out = dict(fill)
    out["side"] = "yes"
    out["action"] = "sell"
    out["price"] = yes_px
    out["yes_price"] = yes_px
    if yes_px > 0 and contracts > 0:
        out["size_cents"] = contracts * yes_px
    return out


class MarketIngestor:
    """
    WebSocket-based market data ingestor.

    Args:
        tickers:      List of Kalshi market tickers to subscribe to.
        on_tick:      Async callback invoked on every normalised tick event.
        credentials:  CredentialManager instance for authenticated WS handshake.
        on_fill:      Sync callback for authenticated user fill notifications
                      (subscribes to the ``fill`` channel when provided).

    Usage:
        ingestor = MarketIngestor(tickers=["PRES-2024-DEM"], on_tick=my_handler)
        await ingestor.run()   # runs until cancelled
    """

    _RECONNECT_BASE_DELAY = 1.0    # seconds
    _RECONNECT_MAX_DELAY  = 60.0   # seconds

    def __init__(
        self,
        tickers: list[str],
        on_tick: TickCallback,
        credentials=None,
        on_fill: FillCallback | None = None,
    ) -> None:
        self._tickers     = tickers
        self._on_tick     = on_tick
        self._on_fill     = on_fill
        self._credentials = credentials
        self._books: dict[str, OrderBook] = {t: OrderBook(ticker=t) for t in tickers}
        self._running     = False
        self._reconnect_delay = self._RECONNECT_BASE_DELAY
        # Liveness watchdog state. A silently-stalled subscription keeps the socket
        # open (pings still answered) but stops delivering deltas AND fills; we
        # detect that by the absence of any inbound message and force a reconnect.
        self._max_silence_seconds = config.WS_MAX_SILENCE_SECONDS
        self._last_msg_monotonic: float = 0.0
        self._ws: Any = None

    # ── Public ───────────────────────────────────────────────────────────────

    @property
    def tickers(self) -> list[str]:
        return list(self._tickers)

    @property
    def last_message_at(self) -> float:
        """``time.monotonic()`` of the last WebSocket message, 0.0 before the first."""
        return self._last_msg_monotonic

    def get_book(self, ticker: str) -> OrderBook | None:
        return self._books.get(ticker)

    def book_age_seconds(self, ticker: str) -> float | None:
        return book_age_seconds(self.get_book(ticker))

    def apply_rest_snapshot(self, snap: OrderBookSnapshot) -> bool:
        """Merge a REST snapshot into the in-memory book for ``snap.ticker``."""
        book = self._books.get(snap.ticker)
        if book is None:
            return False
        return book.load_rest_snapshot(snap)

    def push_tick(self, ticker: str, event_type: str = "rest_refresh") -> None:
        """Re-emit a normalised tick (e.g. after REST refresh) to the strategy."""
        book = self._books.get(ticker)
        if book is not None:
            self._emit_tick(book, event_type=event_type)

    def get_all_snapshots(self) -> list[dict[str, Any]]:
        return [b.snapshot() for b in self._books.values()]

    def add_tickers(self, tickers: list[str]) -> list[str]:
        """
        Add markets to the local book map and live subscription.

        Returns the tickers that were newly added. If a WebSocket is connected,
        sends an incremental subscribe; otherwise they are included on next connect.
        """
        added: list[str] = []
        for ticker in tickers:
            t = (ticker or "").strip()
            if not t or t in self._books:
                continue
            self._books[t] = OrderBook(ticker=t)
            self._tickers.append(t)
            added.append(t)
        if added and self._ws is not None:
            try:
                asyncio.get_running_loop().create_task(
                    self._subscribe_tickers(self._ws, added),
                    name="ws_subscribe_add",
                )
            except RuntimeError:
                pass
        return added

    def remove_tickers(self, tickers: list[str]) -> list[str]:
        """
        Remove flat markets from the local book map.

        Does not send an unsubscribe command (Kalshi WS may not support it
        reliably); books simply stop being updated after removal. A forced
        reconnect will resubscribe only to the remaining ticker set.
        """
        removed: list[str] = []
        for ticker in tickers:
            t = (ticker or "").strip()
            if not t or t not in self._books:
                continue
            del self._books[t]
            if t in self._tickers:
                self._tickers.remove(t)
            removed.append(t)
        return removed

    async def run(self) -> None:
        """Connect to the WebSocket and process messages until cancelled."""
        self._running = True
        while self._running:
            if not self._tickers:
                await asyncio.sleep(1.0)  # nothing to stream until discovery adds one
                continue
            try:
                await self._connect_and_stream()
                self._reconnect_delay = self._RECONNECT_BASE_DELAY  # reset on clean exit
            except Exception as exc:
                # Includes a refused handshake (HTTP 401/429/5xx), which is not an
                # OSError: whatever broke, the only safe move is to reconnect.
                logger.warning(
                    f"WS disconnected: {exc!r} — reconnecting in {self._reconnect_delay:.1f}s",
                    reconnect_delay=self._reconnect_delay,
                )
                await asyncio.sleep(self._reconnect_delay)
                self._reconnect_delay = min(
                    self._reconnect_delay * 2, self._RECONNECT_MAX_DELAY
                )
            except asyncio.CancelledError:
                logger.info("MarketIngestor cancelled — stopping")
                self._running = False
                return

    async def stop(self) -> None:
        self._running = False
        await self._safe_close(self._ws)

    async def force_reconnect(self, reason: str) -> None:
        """
        Tear down the current WebSocket so ``run()`` re-establishes it.

        Called by external health checks (e.g. the REST book fallback) when the
        socket appears alive but the subscription has gone silent. Closing the
        socket ends the receive loop and triggers a fresh connect + re-subscribe,
        which restores the ``fill`` channel.
        """
        if self._ws is None:
            return
        logger.warning("Forcing WebSocket reconnect", reason=reason, tickers=self._tickers)
        await self._safe_close(self._ws)

    # ── Private ──────────────────────────────────────────────────────────────

    def _mark_message(self) -> None:
        self._last_msg_monotonic = time.monotonic()

    @staticmethod
    async def _safe_close(ws) -> None:
        if ws is None:
            return
        try:
            await ws.close()
        except Exception:
            pass

    async def _connect_and_stream(self) -> None:
        extra_headers: dict[str, str] = {}
        if self._credentials:
            extra_headers = self._credentials.sign_request("GET", "/trade-api/ws/v2")

        logger.info(f"Connecting to WebSocket: {config.WS_URL}", tickers=self._tickers)

        ping_kw = {
            "ping_interval": config.WS_PING_INTERVAL_SECONDS,
            "ping_timeout":  config.WS_PING_TIMEOUT_SECONDS,
        }
        header_attempts: list[dict[str, dict[str, str]]] = []
        if extra_headers:
            header_attempts.append({"additional_headers": extra_headers})
            header_attempts.append({"extra_headers": extra_headers})
        header_attempts.append({})

        last_type_error: TypeError | None = None
        for header_kw in header_attempts:
            try:
                async with websockets.connect(
                    config.WS_URL,
                    **ping_kw,
                    **header_kw,
                ) as ws:
                    self._ws = ws
                    self._mark_message()
                    await self._subscribe(ws)
                    logger.info(
                        "WebSocket connected and subscribed",
                        tickers=self._tickers,
                        auth=bool(extra_headers),
                    )
                    await self._stream_until_silent(ws)
                    return
            except TypeError as exc:
                last_type_error = exc
                continue
            finally:
                self._ws = None

        if last_type_error is not None:
            raise last_type_error

    async def _stream_until_silent(self, ws) -> None:
        """
        Consume messages until the socket closes or goes silent past the watchdog
        threshold. A silence timeout returns normally so ``run()`` reconnects
        immediately (no backoff); a hard close propagates to ``run()``'s handler.
        """
        watchdog = self._max_silence_seconds
        while self._running:
            try:
                if watchdog and watchdog > 0:
                    raw_message = await asyncio.wait_for(ws.recv(), timeout=watchdog)
                else:
                    raw_message = await ws.recv()
            except asyncio.TimeoutError:
                silent_for = time.monotonic() - self._last_msg_monotonic
                logger.warning(
                    "WebSocket silent past watchdog threshold — forcing reconnect",
                    silent_seconds=round(silent_for, 1),
                    threshold_seconds=watchdog,
                    tickers=self._tickers,
                )
                await self._safe_close(ws)
                return
            except ConnectionClosedOK:
                return
            self._mark_message()
            self._reconnect_delay = self._RECONNECT_BASE_DELAY
            try:
                await self._handle_message(raw_message)
            except Exception as exc:
                logger.error(
                    f"Could not process WebSocket message: {exc!r}",
                    raw=str(raw_message)[:200],
                )

    async def _subscribe(self, ws) -> None:
        """Send subscription commands for all tickers."""
        await self._subscribe_tickers(ws, self._tickers)

    async def _subscribe_tickers(self, ws, tickers: list[str]) -> None:
        if not tickers:
            return
        channels = ["orderbook_delta", "trade"]
        if self._on_fill:
            if self._credentials:
                channels.append("fill")
            else:
                logger.warning(
                    "on_fill provided but no credentials — fill channel not subscribed"
                )

        sub_msg = {
            "id":     1,
            "cmd":    "subscribe",
            "params": {
                "channels":       channels,
                "market_tickers": list(tickers),
            },
        }
        await ws.send(json.dumps(sub_msg))
        logger.info("WebSocket subscribe", tickers=list(tickers), channels=channels)

    async def _handle_message(self, raw: str) -> None:
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            logger.warning("Received non-JSON WebSocket message", raw=raw[:200])
            return

        msg_type = msg.get("type") or msg.get("msg")
        data      = msg.get("msg", msg)

        if msg_type == "orderbook_snapshot":
            self._apply_snapshot(data)
        elif msg_type == "orderbook_delta":
            self._apply_delta(data)
        elif msg_type == "trade":
            self._apply_trade(data)
        elif msg_type == "fill":
            self._apply_fill(data)
        # Ignore heartbeats and subscription confirmations

    def _apply_snapshot(self, data: dict) -> None:
        ticker = data.get("market_ticker", "")
        book   = self._books.get(ticker)
        if not book:
            return

        if not book.load_ws_snapshot(data):
            return

        self._emit_tick(book, event_type="snapshot")

    def _apply_delta(self, data: dict) -> None:
        ticker = data.get("market_ticker", "")
        book   = self._books.get(ticker)
        if not book:
            return

        if not book.apply_ws_delta(data):
            return

        self._emit_tick(book, event_type="delta")

    def _apply_trade(self, data: dict) -> None:
        ticker = data.get("market_ticker", "")
        book   = self._books.get(ticker)
        if not book:
            return

        book.last_trade_price = data.get("yes_price")
        book.last_trade_at_us = int(time.time() * 1_000_000)
        self._emit_tick(book, event_type="trade")

    def _apply_fill(self, data: dict) -> None:
        """User order fill from the authenticated ``fill`` channel."""
        if not self._on_fill:
            return

        fill = normalize_fill_message(data)
        if not fill.get("ticker"):
            return

        self._on_fill(fill)

    def _emit_tick(self, book: OrderBook, event_type: str) -> None:
        if is_book_crossed(book):
            logger.warning(
                "WS order book crossed — bid >= ask; REST fallback should resync",
                ticker=book.ticker,
                best_bid=book.best_bid,
                best_ask=book.best_ask,
                spread=book.spread,
            )

        snap = book.snapshot()
        snap["event_type"] = event_type

        logger.market_price_update(**snap)

        # Fire the strategy callback (non-blocking — schedule as task)
        asyncio.create_task(self._on_tick(snap))
