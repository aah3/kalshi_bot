"""
execution/execution_manager.py

Handles the full order lifecycle:
  - Submitting limit orders to Kalshi's REST API
  - Auto-refreshing the auth token every TOKEN_REFRESH_INTERVAL_SECONDS
  - Cancelling all resting orders on graceful shutdown (SIGINT)
  - Logging every ORDER_SENT and FILL_RECEIVED event
"""

import asyncio
import json
import uuid
from typing import Any

import aiohttp

import config
from credentials.credential_manager import CredentialManager
from execution.rate_limiter import BucketType, RateLimiter
from logging_.structured_logger import logger
from strategy.base_strategy import Signal
from trading.kalshi_order_v2 import (
    CANCEL_ORDER_V2_PATH,
    CREATE_ORDER_V2_PATH,
    build_create_order_v2_body,
    normalize_time_in_force,
    parse_create_order_v2_response,
    should_post_only,
    should_track_as_open_order,
)
from trading.kalshi_order_v2 import kalshi_order_count_fields


class ExecutionError(Exception):
    """Raised when an order cannot be placed or confirmed."""


class ExecutionManager:
    """
    Submits orders, manages the session token lifecycle, and provides
    a cancel-all method for graceful shutdown.

    Args:
        credentials: CredentialManager instance.
        rate_limiter: Shared RateLimiter instance.
    """

    def __init__(
        self,
        credentials: CredentialManager,
        rate_limiter: RateLimiter,
    ) -> None:
        self._creds        = credentials
        self._limiter      = rate_limiter
        self._session: aiohttp.ClientSession | None = None
        self._open_orders: dict[str, dict] = {}   # order_id -> order metadata
        self._token_task: asyncio.Task | None = None
        self.jurisdiction_blocked = False
        self.missing_orders: set[str] = set()     # cancels answered 404
        self._filled: dict[str, float] = {}       # order_id -> contracts filled so far
        # order_id -> contracts still unfilled when the cancel took effect
        self.cancel_reduced_by: dict[str, float] = {}

    # ── Lifecycle ─────────────────────────────────────────────────────────────

    async def start(self) -> None:
        """Open the HTTP session and start the background token refresh loop."""
        self._session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=config.ORDER_TIMEOUT_SECONDS)
        )
        self._token_task = asyncio.create_task(self._token_refresh_loop())
        logger.info("ExecutionManager started", env=config.ENV)

    async def stop(self) -> None:
        """Cancel all resting orders then close the session. Call on SIGINT."""
        logger.shutdown(open_orders=list(self._open_orders.keys()))
        await self.cancel_all_orders()

        if self._token_task:
            self._token_task.cancel()
            try:
                await self._token_task
            except asyncio.CancelledError:
                pass

        if self._session:
            await self._session.close()

        logger.info("ExecutionManager stopped cleanly")

    # ── Order management ──────────────────────────────────────────────────────

    async def submit_order(self, signal: Signal) -> dict[str, Any] | None:
        """
        Place an order derived from a Signal.

        Reads optional execution hints from ``signal.meta``:
          - order_type:    "limit" | "market"  (default "limit")
          - action:        "buy" | "sell"      (default "buy")
          - time_in_force: "gtc" | "ioc" | "fok" (default "gtc")

        Returns the exchange order dict on success, or None on failure.
        """
        if self._session is None or self._session.closed:
            logger.warning(
                "Skipping order submit — HTTP session closed",
                ticker=signal.ticker,
            )
            return None

        meta          = signal.meta or {}
        order_type    = meta.get("order_type", "limit")
        action        = meta.get("action", "buy")
        time_in_force = normalize_time_in_force(
            meta.get("time_in_force", "good_till_canceled")
        )
        if order_type == "market" and time_in_force == "good_till_canceled":
            time_in_force = "immediate_or_cancel"

        contracts = max(signal.size_cents // max(signal.limit_price or 1, 1), 1)
        _, count_fp = kalshi_order_count_fields(float(contracts))
        contracts = float(count_fp)

        client_order_id = str(uuid.uuid4())
        yes_price: int | None = None
        no_price: int | None = None

        if order_type == "limit":
            yes_price = meta.get("yes_price")
            if yes_price is None:
                yes_price = (
                    signal.limit_price
                    if signal.side.value == "yes"
                    else 100 - signal.limit_price
                )
        elif order_type == "market":
            cap = meta.get("yes_price") if signal.side.value == "yes" else meta.get("no_price")
            if cap is None and signal.limit_price is not None:
                cap = (
                    signal.limit_price
                    if signal.side.value == "yes"
                    else 100 - signal.limit_price
                )
            if cap is None:
                cap = 99
            if signal.side.value == "yes":
                yes_price = cap
            else:
                no_price = cap

        body = build_create_order_v2_body(
            ticker=signal.ticker,
            client_order_id=client_order_id,
            action=action,
            side=signal.side.value,
            contracts=contracts,
            time_in_force=time_in_force,
            yes_price=yes_price,
            no_price=no_price,
            post_only=should_post_only(order_type, time_in_force, meta),
            reduce_only=bool(meta.get("reduce_only")),
        )
        body_str  = json.dumps(body, separators=(",", ":"))
        path      = CREATE_ORDER_V2_PATH
        sign_path = f"/trade-api/v2{path}"
        headers   = self._creds.sign_request("POST", sign_path, body=body_str)

        logger.order_sent(
            ticker=signal.ticker,
            side=signal.side.value,
            size_cents=signal.size_cents,
            limit_price=signal.limit_price,
            client_order_id=client_order_id,
            strategy=signal.strategy,
            edge=signal.edge,
            edge_to_vig=signal.edge_to_vig,
            order_type=order_type,
            action=action,
            time_in_force=time_in_force,
        )

        max_attempts = max(config.ORDER_SUBMIT_MAX_RETRIES, 1)
        for attempt in range(max_attempts):
            async with self._limiter.throttle(BucketType.WRITE):
                try:
                    resp = await self._session.post(
                        f"{config.BASE_URL}{path}",
                        data=body_str,
                        headers=headers,
                    )

                    if resp.status == 429:
                        await self._limiter.on_429(BucketType.WRITE)
                        if attempt < max_attempts - 1:
                            logger.warning(
                                "Order rate-limited (429), retrying",
                                ticker=signal.ticker,
                                attempt=attempt + 1,
                                max_attempts=max_attempts,
                            )
                            continue
                        return None

                    if resp.status not in (200, 201):
                        text = await resp.text()
                        logger.error(
                            f"Order rejected: HTTP {resp.status}",
                            ticker=signal.ticker,
                            response=text[:300],
                        )
                        if resp.status == 403 and "residents_are_not_currently_allowed" in text:
                            self.jurisdiction_blocked = True
                            logger.error(
                                "Jurisdiction block — pausing new orders for this process",
                                ticker=signal.ticker,
                            )
                        return None

                    self._limiter.reset_backoff(BucketType.WRITE)
                    raw = await resp.json()
                    order = parse_create_order_v2_response(raw)
                    order["ticker"] = signal.ticker
                    if should_track_as_open_order(order):
                        order_id = order.get("order_id", client_order_id)
                        self._open_orders[order_id] = order
                        self._drop_if_filled(order_id)
                    return order

                except (aiohttp.ClientError, RuntimeError) as exc:
                    logger.error(
                        f"HTTP error placing order: {exc}",
                        ticker=signal.ticker,
                        attempt=attempt + 1,
                    )
                    if attempt < max_attempts - 1:
                        continue
                    return None
        return None

    async def cancel_order(self, order_id: str, ticker: str | None = None) -> bool:
        """Cancel a single resting order by ID. Returns True on success."""
        if self._session is None or self._session.closed:
            return False

        path      = f"{CANCEL_ORDER_V2_PATH}/{order_id}"
        sign_path = f"/trade-api/v2{path}"
        headers   = self._creds.sign_request("DELETE", sign_path)
        market    = ticker or (self._open_orders.get(order_id) or {}).get("ticker")
        params: dict[str, Any] = {}
        if market:
            params["market_ticker"] = market
            params["exchange_index"] = -1

        async with self._limiter.throttle(BucketType.WRITE):
            try:
                resp = await self._session.delete(
                    f"{config.BASE_URL}{path}",
                    params=params or None,
                    headers=headers,
                )

                if resp.status == 429:
                    await self._limiter.on_429(BucketType.WRITE)
                    return False

                success = resp.status in (200, 204)
                if success:
                    self._open_orders.pop(order_id, None)
                    await self._note_reduced_by(order_id, resp)
                    logger.info("Order cancelled", order_id=order_id)
                else:
                    if resp.status == 404:
                        self.missing_orders.add(order_id)
                    text = await resp.text()
                    logger.warning(
                        f"Cancel failed: HTTP {resp.status}",
                        order_id=order_id,
                        response=text[:200],
                    )
                return success

            except aiohttp.ClientError as exc:
                logger.error(f"HTTP error cancelling order: {exc}", order_id=order_id)
                return False

    async def cancel_all_orders(self) -> None:
        """Cancel every tracked resting order. Used by the kill switch and shutdown."""
        if not self._open_orders:
            logger.info("No open orders to cancel")
            return

        order_ids = list(self._open_orders.keys())
        logger.info(f"Cancelling {len(order_ids)} open orders", order_ids=order_ids)
        results = await asyncio.gather(
            *[self.cancel_order(oid) for oid in order_ids],
            return_exceptions=True,
        )
        failed = [oid for oid, ok in zip(order_ids, results) if ok is not True]
        if failed:
            logger.error(f"Failed to cancel {len(failed)} orders", failed_ids=failed)

    def record_fill(self, fill_event: dict[str, Any]) -> None:
        """
        Call when a fill is received from the WebSocket ``fill`` channel.
        Removes the order from open_orders tracking once it is filled in full;
        until then the rest is still on the book and must stay cancellable.
        """
        order_id   = fill_event.get("order_id", "")
        contracts  = fill_event.get("contracts", fill_event.get("count", 0))
        price      = fill_event.get("price", fill_event.get("yes_price", 0))

        self._filled[order_id] = self._filled.get(order_id, 0.0) + float(contracts or 0)
        self._drop_if_filled(order_id)

        logger.fill_received(
            order_id=order_id,
            contracts=contracts,
            price=price,
            ticker=fill_event.get("ticker", ""),
            side=fill_event.get("side", ""),
        )

    def _drop_if_filled(self, order_id: str) -> None:
        """Stop tracking an order that has nothing left on the book."""
        order = self._open_orders.get(order_id)
        if order is None:
            return
        try:
            size = float(order.get("fill_count") or 0) + float(order["remaining_count"])
        except (KeyError, TypeError, ValueError):
            size = 0.0  # size unknown: the first fill ends tracking
        filled = self._filled.get(order_id, 0.0)
        if filled > 0 and filled >= size:
            self._open_orders.pop(order_id, None)

    async def _note_reduced_by(self, order_id: str, resp: Any) -> None:
        try:
            self.cancel_reduced_by[order_id] = float((await resp.json())["reduced_by"])
        except (aiohttp.ClientError, KeyError, TypeError, ValueError):
            pass  # the cancel worked; only the size is unknown

    @property
    def open_orders(self) -> dict[str, dict]:
        return dict(self._open_orders)

    # ── Token refresh loop ────────────────────────────────────────────────────

    async def _token_refresh_loop(self) -> None:
        """
        Background task: refresh the auth token every 25 minutes.
        Kalshi tokens expire after 30 minutes; we refresh with 5 min to spare.
        """
        while True:
            await asyncio.sleep(config.TOKEN_REFRESH_INTERVAL_SECONDS)
            try:
                await self._refresh_token()
            except Exception as exc:
                logger.error(f"Token refresh failed: {exc}")

    async def _refresh_token(self) -> None:
        path    = "/trade-api/v2/auth/refresh"
        headers = self._creds.sign_request("POST", path)

        async with self._limiter.throttle(BucketType.WRITE):
            resp = await self._session.post(f"{config.BASE_URL}{path}", headers=headers)

            if resp.status == 200:
                logger.token_refresh(status="ok")
            else:
                text = await resp.text()
                logger.warning("Token refresh non-200", status=resp.status, body=text[:200])
