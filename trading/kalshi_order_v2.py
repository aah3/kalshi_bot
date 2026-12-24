"""
trading/kalshi_order_v2.py

Kalshi REST v2 order-create request/response helpers shared by
``ExecutionManager`` (strategy-driven orders) and ``OrderEntry`` (manual
order placement via ``tools/trade.py``).

Endpoint:  POST /portfolio/events/orders
Signed as: /trade-api/v2/portfolio/events/orders

Kalshi retired POST /portfolio/orders (HTTP 410 deprecated_v1_order_endpoint).
V2 uses a single-book bid/ask side and fixed-point dollar prices.

────────────────────────────────────────────────────────────────────────────
REQUEST BODY (subset actually used by this bot)
────────────────────────────────────────────────────────────────────────────

  ticker                       string   market ticker
  client_order_id              string   our idempotency key (UUID)
  side                         "bid" | "ask"  (YES book: bid=buy YES, ask=sell YES)
  count                        string   contracts, 2dp, e.g. "1.00" / "0.69"
  price                        string   YES price in dollars, e.g. "0.1000"
  time_in_force                "good_till_canceled" | "immediate_or_cancel" | "fill_or_kill"
  self_trade_prevention_type   "taker_at_cross" | "maker"
  post_only                    bool     optional; resting GTC only
  reduce_only                  bool     optional; IOC only

Callers still speak yes/no + buy/sell; ``build_create_order_v2_body`` maps
that onto the V2 wire shape.
"""

from __future__ import annotations

import math
from typing import Any

# ── Endpoint ──────────────────────────────────────────────────────────────────

CREATE_ORDER_V2_PATH: str = "/portfolio/events/orders"
CANCEL_ORDER_V2_PATH: str = "/portfolio/events/orders"


# ── Time-in-force normalisation ──────────────────────────────────────────────

_TIME_IN_FORCE_ALIASES: dict[str, str] = {
    "gtc":                  "good_till_canceled",
    "good_till_canceled":   "good_till_canceled",
    "good_til_canceled":    "good_till_canceled",
    "ioc":                  "immediate_or_cancel",
    "immediate_or_cancel":  "immediate_or_cancel",
    "fok":                  "fill_or_kill",
    "fill_or_kill":         "fill_or_kill",
}


def normalize_time_in_force(value: str | None) -> str:
    """
    Map CLI/legacy aliases (gtc/ioc/fok) to this bot's canonical
    time-in-force values: "good_till_canceled" | "immediate_or_cancel" |
    "fill_or_kill".

    Raises ValueError on an unrecognised value so a typo'd config fails
    loudly at order-build time instead of silently resting as GTC.
    """
    key = (value or "good_till_canceled").strip().lower()
    if key not in _TIME_IN_FORCE_ALIASES:
        raise ValueError(f"Unknown time_in_force {value!r}")
    return _TIME_IN_FORCE_ALIASES[key]


# GTC limits that must take the book (protective stops). post_only on a
# cross-spread sell-at-bid is HTTP 400 ``post only cross`` — Soak 4 T-0038,
# Soak 6 TIE (747 GTC) and BSU (~6k GTC).
_TAKER_PHASES: frozenset[str] = frozenset({"stop_loss"})


def should_post_only(
    order_type: str,
    time_in_force: str,
    meta: dict[str, Any] | None = None,
) -> bool:
    """True for resting GTC limits that must not take; False for stop sells."""
    if str(order_type or "").lower() != "limit":
        return False
    try:
        tif = normalize_time_in_force(time_in_force)
    except ValueError:
        return False
    if tif != "good_till_canceled":
        return False
    meta = meta or {}
    if meta.get("post_only") is False:
        return False
    if str(meta.get("phase") or "") in _TAKER_PHASES:
        return False
    return True


# ── Fractional contract sizing ───────────────────────────────────────────────

def kalshi_order_count_fields(contracts: float) -> tuple[int, str]:
    """
    Kalshi's order API takes a whole-number ``count`` of contracts. This bot
    sizes trades in cents (e.g. $1 sleeves), which can land on a fractional
    number of contracts at some prices, so callers pre-round to 2dp and get
    back both:
      - the whole-contract count to submit (floored, never rounded up —
        never buy more than the sized amount)
      - the exact fractional value as a fixed 2dp string, for logging /
        audit / any endpoint that accepts ``count_fp``

    >>> kalshi_order_count_fields(3)
    (3, '3.00')
    >>> kalshi_order_count_fields(0.69)
    (0, '0.69')
    >>> kalshi_order_count_fields(27.31)
    (27, '27.31')
    """
    count_fp = round(float(contracts), 2)
    whole = int(math.floor(count_fp + 1e-9))
    return whole, f"{count_fp:.2f}"


# ── Legacy yes/no → V2 bid/ask + dollar price ────────────────────────────────

def legacy_book_side(action: str, side: str) -> str:
    """
    Map buy/sell × yes/no onto the V2 YES-only book.

    bid = buy YES; ask = sell YES (economically equivalent to buy NO at 1-price).
    """
    action_key = (action or "").strip().lower()
    side_key = (side or "").strip().lower()
    if side_key not in ("yes", "no"):
        raise ValueError(f"side must be 'yes' or 'no', got {side!r}")
    if action_key not in ("buy", "sell"):
        raise ValueError(f"action must be 'buy' or 'sell', got {action!r}")
    if side_key == "yes":
        return "bid" if action_key == "buy" else "ask"
    return "ask" if action_key == "buy" else "bid"


def yes_price_cents_from_legacy(
    side: str,
    yes_price: int | None = None,
    no_price: int | None = None,
) -> int:
    """Convert a legacy yes_price / no_price pair into YES cents (1-99)."""
    side_key = (side or "").strip().lower()
    if side_key == "yes":
        if yes_price is not None:
            return int(yes_price)
        if no_price is not None:
            return 100 - int(no_price)
        raise ValueError("yes_price_cents_from_legacy requires yes_price for YES side")
    if side_key == "no":
        if no_price is not None:
            return 100 - int(no_price)
        if yes_price is not None:
            # ExecutionManager limit-NO path already converted to YES cents.
            return int(yes_price)
        raise ValueError("yes_price_cents_from_legacy requires no_price for NO side")
    raise ValueError(f"side must be 'yes' or 'no', got {side!r}")


def _dollars_from_cents(cents: int) -> str:
    return f"{int(cents) / 100.0:.4f}"


# ── Request body ──────────────────────────────────────────────────────────────

def build_create_order_v2_body(
    ticker:          str,
    client_order_id: str,
    action:          str,             # "buy" | "sell"
    side:            str,             # "yes" | "no"
    contracts:       float,
    time_in_force:   str        = "good_till_canceled",
    yes_price:       int | None = None,
    no_price:        int | None = None,
    post_only:       bool       = False,
    reduce_only:     bool       = False,
) -> dict[str, Any]:
    """
    Build the JSON body for ``POST /portfolio/events/orders``.

    Callers still pass yes/no + buy/sell and integer-cent prices; this helper
    emits the V2 wire shape (bid/ask, dollar ``price``, string ``count``).
    """
    if side not in ("yes", "no"):
        raise ValueError(f"side must be 'yes' or 'no', got {side!r}")
    if action not in ("buy", "sell"):
        raise ValueError(f"action must be 'buy' or 'sell', got {action!r}")
    if yes_price is None and no_price is None:
        raise ValueError("build_create_order_v2_body requires yes_price or no_price")

    tif = normalize_time_in_force(time_in_force)
    _, count_fp = kalshi_order_count_fields(contracts)
    yes_cents = yes_price_cents_from_legacy(
        side=side, yes_price=yes_price, no_price=no_price
    )

    body: dict[str, Any] = {
        "ticker": ticker,
        "client_order_id": client_order_id,
        "side": legacy_book_side(action, side),
        "count": count_fp,
        "price": _dollars_from_cents(yes_cents),
        "time_in_force": tif,
        "self_trade_prevention_type": "taker_at_cross",
    }

    if post_only and tif == "good_till_canceled":
        body["post_only"] = True
    # Kalshi caps the order at the position held, and rejects the flag on
    # anything but IOC.
    if reduce_only and tif == "immediate_or_cancel":
        body["reduce_only"] = True

    return body


# ── Response parsing ──────────────────────────────────────────────────────────

def parse_create_order_v2_response(raw: dict[str, Any]) -> dict[str, Any]:
    """
    Normalise create-order responses.

    V2 returns ``{order_id, fill_count, remaining_count, ...}`` at the top
    level. Legacy wrappers used ``{"order": {...}}``. Always returns a flat
    dict so callers can do ``order.get("order_id")``. When the V2 fill/remain
    counts are present and ``status`` is missing, synthesise ``executed`` /
    ``resting`` / ``canceled`` so existing blotter/status code keeps working.
    """
    if not isinstance(raw, dict):
        return {}
    wrapped = raw.get("order")
    if isinstance(wrapped, dict):
        return dict(wrapped)

    order = dict(raw)
    if "status" in order:
        return order

    if "fill_count" in order or "remaining_count" in order:
        try:
            fill = float(order.get("fill_count") or 0)
        except (TypeError, ValueError):
            fill = 0.0
        try:
            remaining = float(order.get("remaining_count") or 0)
        except (TypeError, ValueError):
            remaining = 0.0
        if fill > 0 and remaining <= 0:
            order["status"] = "executed"
        elif remaining > 0:
            order["status"] = "resting"
        else:
            order["status"] = "canceled"
    return order


def should_track_as_open_order(order: dict[str, Any]) -> bool:
    """False when create-order already closed (IOC miss or fully filled)."""
    if not isinstance(order, dict):
        return False
    status = str(order.get("status") or "").lower()
    if status in ("canceled", "cancelled", "executed"):
        return False
    if "remaining_count" in order:
        try:
            remaining = float(order.get("remaining_count") or 0)
        except (TypeError, ValueError):
            remaining = 0.0
        return remaining > 0
    return True
