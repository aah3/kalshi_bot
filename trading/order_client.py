"""
trading/order_client.py — signed Kalshi requests, one at a time

For small tools that place a few resting orders. The live strategies use
execution/execution_manager.py instead.

A create request is never repeated after an unclear answer: it may already have worked.
The caller looks the order up by its client id.
"""

from __future__ import annotations

import http.client
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable

import config
from credentials.clock_skew import offset_ms_from_http_date
from credentials.credential_manager import CredentialManager
from trading.kalshi_order_v2 import CREATE_ORDER_V2_PATH, build_create_order_v2_body

API = "/trade-api/v2"
TIMEOUT_SECONDS = 20
BUSY_TRIES = 8
# These 409 answers mean the order was turned down. Any other 409 says our id is already in use.
REFUSED_409 = {"market_inactive", "trading_is_paused", "exchange_is_paused", "decrease_position_only", "trading_blocked"}


class AccessRefused(RuntimeError):
    """Kalshi does not accept the key, or does not let this account trade."""


@dataclass(frozen=True)
class Answer:
    status: int
    data: dict[str, Any]

    @property
    def error(self) -> str:
        """Kalshi's error code, with its details if there are any."""
        error = self.data.get("error")
        error = error if isinstance(error, dict) else self.data
        parts = [str(error[key]) for key in ("code", "details") if error.get(key)]
        return ": ".join(parts) or f"HTTP {self.status}"


@dataclass(frozen=True)
class Sent:
    outcome: str            # "placed", "refused" or "unclear"
    order_id: str = ""
    why: str = ""


class OrderClient:
    def __init__(self, env: str, credentials: CredentialManager | None = None,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self._creds = credentials or CredentialManager(env)
        self._base = config.PROD_BASE_URL if self._creds.env == "production" else config.DEMO_BASE_URL
        self._sleep = sleep

    # ── Requests ─────────────────────────────────────────────────────────────

    def _once(self, method: str, path: str, params: dict[str, Any], body: str) -> Answer:
        """One request. Raises OSError if no full answer came back."""
        for attempt in range(2):
            headers = {**self._creds.sign_request(method, API + path, body=body), "Content-Type": "application/json"}
            url = self._base + path + ("?" + urllib.parse.urlencode(params) if params else "")
            request = urllib.request.Request(url, data=body.encode() or None, method=method, headers=headers)
            try:
                with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as resp:
                    status, text, date = resp.status, resp.read(), None
            except urllib.error.HTTPError as exc:
                status, text, date = exc.code, exc.read(), exc.headers.get("Date")
            except http.client.HTTPException as exc:
                raise OSError(f"answer cut short: {exc!r}") from exc
            if status == 401 and date and attempt == 0:     # most often a PC clock that is off
                self._creds.set_clock_offset_ms(offset_ms_from_http_date(date))
                continue
            break
        try:
            data = json.loads(text or b"{}")
        except ValueError:
            data = {}
        return Answer(status, data if isinstance(data, dict) else {})

    def _request(self, method: str, path: str, params: dict[str, Any], body: str = "",
                 busy: Callable[[int], bool] = lambda status: status == 429 or status >= 500) -> Answer:
        for attempt in range(BUSY_TRIES):
            if attempt:
                self._sleep(min(0.5 * 2**attempt, 8))
            answer = self._once(method, path, params, body)
            if not busy(answer.status):
                break
        if answer.status in (401, 403):
            raise AccessRefused(answer.error)
        return answer

    def get(self, path: str, **params: Any) -> dict[str, Any]:
        answer = self._request("GET", path, params)
        if answer.status != 200:
            raise OSError(f"{path}: {answer.error}")
        return answer.data

    def pages(self, path: str, key: str, **params: Any) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        cursor = ""
        while True:
            page = self.get(path, **params, **({"cursor": cursor} if cursor else {}))
            rows += page.get(key) or []
            cursor = page.get("cursor") or ""
            if not cursor:
                return rows

    # ── Orders ───────────────────────────────────────────────────────────────

    def buy(self, ticker: str, side: str, price: int, client_order_id: str) -> Sent:
        """A resting buy order for ONE contract. post_only: refused if it would fill at once."""
        body = json.dumps(build_create_order_v2_body(
            ticker=ticker, client_order_id=client_order_id, action="buy", side=side, contracts=1,
            yes_price=price if side == "yes" else 100 - price, post_only=True), separators=(",", ":"))
        try:
            # 429 means it was not handled. Nothing else is safe to repeat.
            answer = self._request("POST", CREATE_ORDER_V2_PATH, {}, body, busy=lambda status: status == 429)
        except OSError as exc:
            return Sent("unclear", why=repr(exc))
        if answer.status in (200, 201):
            return Sent("placed", order_id=str(answer.data.get("order_id") or ""))
        code = answer.error.split(":")[0].lower()
        if answer.status in (408, 409) or answer.status >= 500:
            if not (answer.status == 409 and code in REFUSED_409):
                return Sent("unclear", why=answer.error)
        return Sent("refused", why=answer.error)

    def cancel(self, order_id: str, ticker: str) -> bool:
        """True if Kalshi took the cancel. An order that already ended gives False."""
        answer = self._request("DELETE", f"{CREATE_ORDER_V2_PATH}/{order_id}",
                               {"market_ticker": ticker, "exchange_index": -1})
        return answer.status in (200, 204)

    def orders(self, events: list[str]) -> list[dict[str, Any]]:
        """All our orders in these games, open or not."""
        rows: list[dict[str, Any]] = []
        for i in range(0, len(events), 50):
            rows += self.pages("/portfolio/orders", "orders", event_ticker=",".join(events[i : i + 50]), limit=1000)
        return rows

    def archived_orders(self, ticker: str) -> list[dict[str, Any]]:
        return self.pages("/historical/orders", "orders", ticker=ticker, limit=1000)

    def positions(self, **params: Any) -> dict[str, float]:
        """Contracts held per market: above 0 is YES, below 0 is NO."""
        rows = self.pages("/portfolio/positions", "market_positions", count_filter="position", limit=1000, **params)
        held = {row["ticker"]: float(row["position_fp"]) for row in rows}
        return {ticker: count for ticker, count in held.items() if count}

    def cash(self) -> dict[int, float]:
        """Dollars available in each part of the exchange. An order can only use the cash in its own part."""
        data = self.get("/portfolio/balance")
        return {int(row["exchange_index"]): float(row["balance"]) for row in data.get("balance_breakdown") or []}
