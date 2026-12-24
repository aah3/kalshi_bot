"""
main.py — entry point

Wires all modules together and manages the top-level event loop.

Startup sequence:
    1. Load config (ENV flag, credentials from env vars)
    2. Initialise blotter, metrics store, structured logger
    3. Instantiate strategy engine and risk layer (CircuitBreaker)
    4. Start ExecutionManager (opens HTTP session, starts token refresh loop)
    5. Start SettlementWatcher background task (polls every 5 min)
    6. Start AlertManager background task (evaluates alerts every 30 s)
    7. Start MarketIngestor (WebSocket → order book → strategy callbacks)
    8. Register SIGINT / SIGTERM handler for graceful shutdown

Shutdown sequence (on SIGINT / SIGTERM):
    1. Stop MarketIngestor (close WebSocket)
    2. Stop SettlementWatcher and AlertManager
    3. Log all open positions from blotter
    4. Cancel all resting limit orders via ExecutionManager
    5. Run one final settlement check
    6. Close HTTP session and flush logs
    7. Print session summary from blotter
"""

import argparse
import asyncio
import logging
import os
import signal
import sqlite3
import sys
import time
import uuid
from typing import Any, Awaitable, Callable

import config
from credentials.credential_manager import CredentialManager
from execution.execution_manager import ExecutionManager
from execution.rate_limiter import RateLimiter
from ingestion.market_ingestor import (
    MarketIngestor,
    as_yes_sell_flatten_fill,
    normalize_fill_message,
)
from logging_.structured_logger import logger
from metrics.blotter import Blotter
from metrics.calculator import MetricsCalculator
from metrics.metrics_store import MetricsStore
from metrics.settlement import SettlementWatcher
from risk import push_alert
from risk.alert_manager import AlertManager
from risk.circuit_breaker import CircuitBreaker
from orchestration.instance_lock import acquire_instance_lock
from orchestration.portfolio_gate import portfolio_halt_reason
from risk.entry_gates import check_entry_allowed, check_stop_loss_allowed
from discovery.discovery_presets import (
    STRATEGY_DISCOVERY_PRESETS,
    apply_preset,
    preset_for_strategy,
)
from discovery.ticker_selector import (
    DEFAULT_DISCOVER_CATEGORY,
    resolve_discover_category,
    TickerCriteria,
    criteria_from_env,
    discover_tickers,
    discover_with_details,
    format_discovery_table,
    summarize_filter_rejections,
)
from strategy.base_strategy import BaseStrategy
from strategy.factory import VALID_STRATEGIES, _parse_comp_pairs, _parse_model_probs, build_strategy
from monitoring.session_table import SessionMonitor
from ingestion.rest_book_fallback import make_market_client_from_session, run_rest_book_fallback_loop
from trading.auth_check import calibrate_clock_offset, verify_portfolio_credentials
from trading.fill_reconciler import run_fill_reconciliation_loop
from trading.kalshi_order_v2 import should_track_as_open_order
from trading.order_journal import OrderJournal
from trading.portfolio_monitor import PortfolioMonitor


# ── Tickers to trade ──────────────────────────────────────────────────────────
# Override via env var: KALSHI_TICKERS="TICK1,TICK2,TICK3"

def _load_tickers() -> list[str]:
    raw = os.getenv("KALSHI_TICKERS", "PRES-2024-DEM,INXD-23DEC29-B4700")
    return [t.strip() for t in raw.split(",") if t.strip()]

# Alert evaluation interval (seconds)
ALERT_INTERVAL_SECONDS: float = 30.0

# Live terminal table refresh (seconds); 0 = disabled
MONITOR_INTERVAL_SECONDS: float = float(
    os.getenv("KALSHI_MONITOR_INTERVAL", "15")
)


# ── Module-level handles ──────────────────────────────────────────────────────
# Set during startup; used by signal handler and kill_switch.

_ingestor:           MarketIngestor    | None = None
_execution:          ExecutionManager  | None = None
_settlement_watcher: SettlementWatcher | None = None
_portfolio_monitor:  PortfolioMonitor  | None = None
_alert_manager:      AlertManager      | None = None
_session_monitor:    SessionMonitor    | None = None
_blotter:            Blotter           | None = None
_circuit_breaker:    CircuitBreaker    | None = None
_strategy:           BaseStrategy      | None = None
_store:              MetricsStore      | None = None
_shutdown_event = asyncio.Event()
_instance_lock = None  # held for the life of the process
_auto_take_profit: bool = False
_instance_id: str | None = None
_universe_manager = None  # orchestration.universe_manager.UniverseManager | None
_session_tickers: list[str] = []  # mutable watchlist for session exit / monitor

# Active trade tracking: ticker -> parent_trade_id
# Maps each market to its currently open logical trade so every fill
# is linked to the correct blotter parent row.
_active_trades: dict[str, str] = {}
_pending_orders: dict[str, dict[str, Any]] = {}  # order_id -> submit context for blotter
_inflight_submits: dict[str, dict[str, Any]] = {}  # ticker -> submit ctx (pre-order_id race)
_order_fills: dict[str, int] = {}  # order_id -> contracts filled so far
# Fill ids already applied, so the WebSocket and REST-reconciliation paths never
# double-count the same fill.
_processed_fill_ids: set[str] = set()
_max_concurrent_positions: int = 0
_live_rules = None
_order_journal = None  # trading.order_journal.OrderJournal | None
_portfolio_snapshot = None  # latest exchange-backed snapshot (risk sync)
_CONCURRENT_SKIP_LOG_INTERVAL_S = 60.0
_concurrent_skip_log_at: dict[str, float] = {}
# Consecutive "not found" answers when a stop cancels its resting take-profit.
MAX_EXIT_CANCEL_FAILURES = 3
_exit_cancel_failures: dict[str, int] = {}  # order_id -> count


def _rollback_pending_entry(ticker: str) -> None:
    """
    If an entry signal was generated but never submitted, allow retry.

    Green-up sets WATCHING inside evaluate() before gates/circuit breaker run.
    """
    if not _strategy:
        return
    from strategy.green_up_strategy import GreenUpStrategy, PositionState

    if isinstance(_strategy, GreenUpStrategy):
        pos = _strategy.get_position(ticker)
        if pos and pos.state == PositionState.WATCHING:
            pos.state = PositionState.SCANNING

    from strategy.high_prob_strategy import HighProbStrategy, PositionState as HPState
    from strategy.mean_reversion_strategy import (
        MeanReversionStrategy,
        PositionState as MRState,
    )

    if isinstance(_strategy, HighProbStrategy):
        pos = _strategy.get_position(ticker)
        if pos and pos.state == HPState.WATCHING:
            pos.state = HPState.SCANNING

    if isinstance(_strategy, MeanReversionStrategy):
        pos = _strategy.get_position(ticker)
        if pos and pos.state == MRState.WATCHING:
            pos.state = MRState.SCANNING


def _is_immediate_or_cancel(meta: dict[str, Any] | None) -> bool:
    meta = meta or {}
    order_type = str(meta.get("order_type") or "").lower()
    tif = str(meta.get("time_in_force") or "").lower()
    return order_type == "market" or tif in ("ioc", "immediate_or_cancel")


def _order_count_field(order: dict[str, Any], key: str) -> float:
    try:
        return float(order.get(key) or 0)
    except (TypeError, ValueError):
        return 0.0


def _is_unfilled_ioc_entry(
    order: dict[str, Any] | None,
    phase: str,
    meta: dict[str, Any] | None,
) -> bool:
    """True when an IOC/market entry was accepted but filled nothing.

    Those orders never emit a fill, so WATCHING + _pending_orders would
    otherwise pin the concurrent slot until restart.
    """
    if phase not in ("entry", "leg_1") or not order:
        return False
    if not _is_immediate_or_cancel(meta):
        return False
    if _order_count_field(order, "fill_count") > 0:
        return False
    status = str(order.get("status") or "").lower()
    remaining = _order_count_field(order, "remaining_count")
    return remaining <= 0 or status in ("canceled", "cancelled")


def _is_unfilled_ioc_stop(
    order: dict[str, Any],
    phase: str,
    meta: dict[str, Any] | None,
) -> bool:
    """
    True when the exchange confirms a high_prob IOC stop sold nothing.

    Needs an explicit zero fill count: guessing wrong would sell twice.
    """
    from strategy.high_prob_strategy import HighProbStrategy

    return (
        phase == "stop_loss"
        and isinstance(_strategy, HighProbStrategy)
        and _is_immediate_or_cancel(meta)
        and order.get("fill_count") is not None
        and _order_count_field(order, "fill_count") == 0
        and str(order.get("status") or "").lower() in ("canceled", "cancelled")
    )


def _is_unfilled_ioc_hedge(
    order: dict[str, Any],
    phase: str,
    meta: dict[str, Any] | None,
) -> bool:
    """
    True when an IOC hedge bought nothing. Left in HEDGING, the position would
    get neither another hedge nor a stop.
    """
    return (
        phase == "hedge"
        and _is_immediate_or_cancel(meta)
        and order.get("fill_count") is not None
        and _order_count_field(order, "fill_count") == 0
        and _order_count_field(order, "remaining_count") == 0
    )


def _expected_fills(order: dict[str, Any]) -> float | None:
    """Contracts filled by an order that is already off the book, else None."""
    if should_track_as_open_order(order) or order.get("fill_count") is None:
        return None
    return _order_count_field(order, "fill_count")


def _is_order_done(order_id: str) -> bool:
    """True when no more fills can arrive for this order."""
    if _execution is not None and order_id in _execution.open_orders:
        return False
    expected = (_pending_orders.get(order_id) or {}).get("expected_fills")
    return expected is None or _order_fills.get(order_id, 0) >= expected


def _journal(action: str, *args: Any) -> None:
    """Write to the order journal. A failed write must not stop trading."""
    if _order_journal is None:
        return
    try:
        getattr(_order_journal, action)(*args)
    except sqlite3.Error as exc:
        logger.error(f"Order journal write failed: {exc!r}", action=action)


def _forget_order(order_id: str) -> None:
    """Stop waiting for an order whose outcome is fully known."""
    _pending_orders.pop(order_id, None)
    _journal("done", order_id)


async def _order_left_the_book(order_id: str) -> None:
    """
    An order was cancelled or is gone. Work out how much of it filled, and keep
    waiting only for fills that have not reached us. Without this its market
    would hold the position slot until a restart.
    """
    ctx = _pending_orders.get(order_id)
    if ctx is None or _execution is None:
        return
    reduced_by = getattr(_execution, "cancel_reduced_by", {}).get(order_id)
    if reduced_by is not None and ctx.get("size"):
        ctx["expected_fills"] = ctx["size"] - reduced_by
    else:
        try:
            order = await _execution.fetch_order(order_id)
        except Exception as exc:
            logger.warning(f"Could not check a finished order: {exc!r}", order_id=order_id)
            return
        if order is not None and should_track_as_open_order(order):
            return
        ctx["expected_fills"] = _order_count_field(order or {}, "fill_count")
    _execution._open_orders.pop(order_id, None)
    if _is_order_done(order_id):
        _forget_order(order_id)


def _on_market_settled(ticker: str) -> None:
    """Free the position slot: a settled market sends no more ticks or fills."""
    _active_trades.pop(ticker, None)
    for order_id in [o for o, c in _pending_orders.items() if c.get("ticker") == ticker]:
        _forget_order(order_id)
    if _execution is not None:
        for order_id, order in _execution.open_orders.items():
            if order.get("ticker") == ticker:
                _execution._open_orders.pop(order_id, None)
    pos = _strategy.get_position(ticker) if _strategy else None
    if pos is not None:
        pos.state = type(pos.state)("closed")


def _release_unfilled_ioc_entry(order_id: str, ticker: str) -> None:
    """Drop pending/open tracking and roll WATCHING back so the slot is free."""
    _forget_order(order_id)
    _inflight_submits.pop(ticker, None)
    if _execution is not None:
        _execution._open_orders.pop(order_id, None)
    _rollback_pending_entry(ticker)
    logger.info(
        "IOC entry unfilled — released concurrent slot",
        ticker=ticker,
        order_id=order_id,
        reason="ioc_unfilled",
    )


def _track_submitted_order(
    order: dict[str, Any],
    *,
    ticker: str,
    phase: str,
    meta: dict[str, Any],
    signal_obj: Any,
    submit_ctx: dict[str, Any],
) -> None:
    """Record a successful submit; release the slot on IOC 0-fill entries."""
    order_id = order.get("order_id", "")
    ctx = _inflight_submits.pop(ticker, submit_ctx)
    ctx["expected_fills"] = _expected_fills(order)
    ctx["size"] = (
        _order_count_field(order, "fill_count")
        + _order_count_field(order, "remaining_count")
    )
    _pending_orders[order_id] = ctx
    # Every fill can beat the order response; nothing else would clear this.
    if order_id in _order_fills and _is_order_done(order_id):
        _forget_order(order_id)

    if _is_unfilled_ioc_entry(order, phase, meta):
        _release_unfilled_ioc_entry(order_id, ticker)
        return

    if _is_unfilled_ioc_stop(order, phase, meta):
        _forget_order(order_id)
        _rollback_pending_exit(ticker, phase)
        logger.warning(
            "Stop-loss found no buyer — will resend",
            ticker=ticker,
            order_id=order_id,
            limit_price=signal_obj.limit_price,
        )
        return

    if _is_unfilled_ioc_hedge(order, phase, meta):
        _forget_order(order_id)
        _rollback_pending_hedge(ticker)
        logger.warning("Hedge found no seller — will resend", ticker=ticker, order_id=order_id)
        return

    if phase == "stop_loss":
        from strategy.green_up_strategy import GreenUpStrategy
        from strategy.high_prob_strategy import HighProbStrategy
        from strategy.mean_reversion_strategy import MeanReversionStrategy

        if isinstance(_strategy, GreenUpStrategy):
            tif = str(meta.get("time_in_force") or "").lower()
            _strategy.register_stop_order(
                ticker,
                order_id,
                signal_obj.limit_price,
                ioc=(
                    meta.get("order_type") == "market"
                    or tif in ("ioc", "immediate_or_cancel")
                ),
            )
        elif isinstance(_strategy, (HighProbStrategy, MeanReversionStrategy)):
            _strategy.register_stop_order(ticker, order_id)

    if phase == "exit":
        from strategy.high_prob_strategy import HighProbStrategy
        from strategy.mean_reversion_strategy import MeanReversionStrategy

        if isinstance(_strategy, (HighProbStrategy, MeanReversionStrategy)):
            _strategy.register_tp_order(
                ticker, order_id, signal_obj.limit_price
            )

    if phase == "hedge":
        from strategy.green_up_strategy import GreenUpStrategy

        if isinstance(_strategy, GreenUpStrategy):
            _strategy.register_hedge_order(
                ticker, order_id, signal_obj.limit_price
            )

    if _alert_manager:
        _alert_manager.register_order(order_id, ticker)


def _log_concurrent_skip(ticker: str, open_count: int) -> None:
    """Log max-concurrent skips at most once per ticker per interval."""
    now = time.monotonic()
    last = _concurrent_skip_log_at.get(ticker)
    # Missing key means never logged. Defaulting to 0.0 falsely throttles
    # for the first interval after process start (Linux CI / fresh hosts
    # have monotonic() under 60s).
    if last is not None and now - last < _CONCURRENT_SKIP_LOG_INTERVAL_S:
        return
    _concurrent_skip_log_at[ticker] = now
    logger.info(
        "Skipping entry — max concurrent positions reached",
        ticker=ticker,
        open_count=open_count,
        max_concurrent=_max_concurrent_positions,
        reason="max_concurrent",
    )


def _is_round_trip_strategy() -> bool:
    from strategy.high_prob_strategy import HighProbStrategy
    from strategy.mean_reversion_strategy import MeanReversionStrategy

    return isinstance(_strategy, (HighProbStrategy, MeanReversionStrategy))


def _cap_at_unsold(signal_obj: Any, cancelled_id: str) -> bool:
    """
    Shrink a replacement stop to what the cancelled one had left to sell, in
    case it partly filled just before. False when nothing is left.
    """
    left = getattr(_execution, "cancel_reduced_by", {}).pop(cancelled_id, None)
    if left is None:
        return True
    signal_obj.size_cents = min(
        signal_obj.size_cents, int(left) * signal_obj.limit_price
    )
    return signal_obj.size_cents > 0


def _exit_cancel_should_retry(order_id: str) -> bool:
    """
    After a failed take-profit cancel, return False once the order must be gone.

    Kalshi answers 404 when an order already filled, expired, or was cancelled,
    so waiting for a successful cancel would block the stop-loss forever. A few
    tries leave time for a late fill to arrive. Other failures (rate limit,
    network) always retry, because the order may still be live.
    """
    if order_id not in getattr(_execution, "missing_orders", ()):
        return True
    failures = _exit_cancel_failures.pop(order_id, 0) + 1
    if failures >= MAX_EXIT_CANCEL_FAILURES:
        return False
    _exit_cancel_failures[order_id] = failures
    return True


def _rollback_pending_exit(ticker: str, phase: str) -> None:
    """If a round-trip TP/stop order was not accepted, allow retry on the next tick."""
    if not _strategy:
        return
    from strategy.high_prob_strategy import HighProbStrategy
    from strategy.mean_reversion_strategy import MeanReversionStrategy

    if isinstance(_strategy, (HighProbStrategy, MeanReversionStrategy)):
        _strategy.rollback_exit(ticker, phase)


def _rollback_pending_stop(ticker: str) -> None:
    """If a stop-loss order was not accepted, allow retry on the next tick."""
    if not _strategy:
        return
    from strategy.green_up_strategy import GreenUpStrategy

    if isinstance(_strategy, GreenUpStrategy):
        _strategy.rollback_stop(ticker)


def _restore_suppressed_stop(ticker: str, meta: dict) -> None:
    """
    Restore position state when a stop-loss is suppressed by the time gate.

    Both green_up and high_prob pre-emptively clear resting order IDs (hedge /
    take-profit) when building the stop signal so that cancel_order_id can be
    included.  If we suppress the stop without submitting, those IDs would be
    lost and the corresponding resting orders would become orphans on the
    exchange.  This helper restores them from the signal meta so the position
    returns to exactly the state it was in before the stop fired.
    """
    if not _strategy:
        return

    cancel_id = meta.get("cancel_order_id")

    from strategy.green_up_strategy import GreenUpStrategy, PositionState as GUState

    if isinstance(_strategy, GreenUpStrategy):
        pos = _strategy.get_position(ticker)
        if pos and pos.state == GUState.STOPPING and not pos.stop_order_id:
            if cancel_id:
                # Was in HEDGING (resting hedge on book) — restore hedge order.
                pos.hedge_order_id = cancel_id
                pos.state = GUState.HEDGING
            else:
                pos.state = GUState.ENTERED
            pos.stop_limit_price = 0
            pos.stop_cancel_failures = 0
            pos.stop_is_ioc = False
        return

    from strategy.high_prob_strategy import HighProbStrategy, PositionState as HPState
    from strategy.mean_reversion_strategy import (
        MeanReversionStrategy,
        PositionState as MRState,
    )

    if isinstance(_strategy, (HighProbStrategy, MeanReversionStrategy)):
        pos = _strategy.get_position(ticker)
        exit_pending = HPState.EXIT_PENDING if isinstance(_strategy, HighProbStrategy) else MRState.EXIT_PENDING
        if pos and pos.state == exit_pending:
            if cancel_id:
                pos.tp_order_id = cancel_id
                pos.tp_order_sent = True
                pos.state = exit_pending
            else:
                pos.state = (
                    HPState.ENTERED if isinstance(_strategy, HighProbStrategy) else MRState.ENTERED
                )
            pos.stop_order_sent = False
            pos.stop_order_id = ""


def _rollback_pending_hedge(ticker: str) -> None:
    """If a hedge order was not accepted, allow retry on the next tick."""
    if not _strategy:
        return
    from strategy.green_up_strategy import GreenUpStrategy

    if isinstance(_strategy, GreenUpStrategy):
        _strategy.rollback_hedge(ticker)


async def _register_markets_for_tickers(
    tickers: list[str],
    credentials: CredentialManager,
    rate_limiter: RateLimiter,
) -> None:
    """Load market metadata so sector/category gates work with --tickers."""
    if not tickers:
        return
    from discovery.market_client import MarketClient
    from discovery.market_registry import register_markets

    # MarketClient opens its aiohttp session in __aenter__; using it outside
    # the async context leaves self._session=None and every get_market() fails
    # with "must be used as async context manager".
    markets = []
    async with MarketClient(credentials, rate_limiter) as client:
        for ticker in dict.fromkeys(tickers):
            try:
                summary = await client.get_market(ticker)
            except Exception as exc:
                logger.warning(
                    "Could not fetch market metadata",
                    ticker=ticker,
                    error=str(exc),
                )
                continue
            if summary:
                markets.append(summary)
    if markets:
        register_markets(markets)
        logger.info(
            "Market registry updated",
            tickers=[m.ticker for m in markets],
            categories=sorted({m.category for m in markets if m.category}),
        )


# ── Tick callback ─────────────────────────────────────────────────────────────

async def on_tick(tick: dict[str, Any]) -> None:
    """
    Central callback — called by the ingestor for every normalised market tick.

    Flow:
        tick → strategy.evaluate()
             → entry gates (balance, expiry) + live gates + circuit_breaker.approve()
             → execution.submit_order() (retries on 429)
             → pending order tracked → blotter.record_fill() on WS fill only
             → alert_manager.register_order()
    """
    global _strategy, _circuit_breaker, _execution, _store, _blotter
    global _active_trades, _alert_manager, _max_concurrent_positions, _live_rules
    global _portfolio_snapshot

    if _shutdown_event.is_set():
        return

    signal_obj = _strategy.evaluate(tick)
    if signal_obj is None:
        return

    meta = signal_obj.meta or {}
    phase = meta.get("phase", "entry")

    if (
        phase in ("entry", "leg_1")
        and _circuit_breaker
        and _circuit_breaker.is_tripped
    ):
        _rollback_pending_entry(signal_obj.ticker)
        return

    if (
        _execution
        and getattr(_execution, "jurisdiction_blocked", False)
        and phase in ("entry", "leg_1")
    ):
        _rollback_pending_entry(signal_obj.ticker)
        return

    if phase in ("entry", "leg_1") and _live_rules and _live_rules.enabled:
        from discovery.live_market import is_tick_live
        from discovery.market_registry import get_market

        ticker = signal_obj.ticker
        book = _ingestor.get_book(ticker) if _ingestor else None
        ok, reason = is_tick_live(
            tick, book, _live_rules, market=get_market(ticker)
        )
        if not ok:
            logger.info(
                "Skipping entry — market not live",
                ticker=ticker,
                reason=reason,
            )
            _rollback_pending_entry(ticker)
            return

    if phase in ("entry", "leg_1"):
        from discovery.market_registry import get_market

        cash = (
            _portfolio_snapshot.cash_balance_cents
            if _portfolio_snapshot is not None
            else None
        )
        ok, reason = check_entry_allowed(
            phase=phase,
            ticker=signal_obj.ticker,
            cash_balance_cents=cash,
            market=get_market(signal_obj.ticker),
        )
        if not ok:
            logger.info(
                "Skipping entry — pre-trade gate",
                ticker=signal_obj.ticker,
                reason=reason,
            )
            _rollback_pending_entry(signal_obj.ticker)
            return

    if (
        _max_concurrent_positions > 0
        and phase in ("entry", "leg_1")
    ):
        from strategy.position_limits import count_open_positions

        open_count = count_open_positions(
            _strategy,
            exclude_ticker=signal_obj.ticker,
            extra_tickers=_reservation_tickers(),
        )
        if open_count >= _max_concurrent_positions:
            _log_concurrent_skip(signal_obj.ticker, open_count)
            _rollback_pending_entry(signal_obj.ticker)
            return

    # Stop-loss time gate: hold the position when there is still time to rebound.
    # GAME moneylines skip this — Kalshi close_time is settlement, not kickoff/end.
    if phase == "stop_loss":
        from discovery.market_registry import get_market as _get_mkt
        _sl_ok, _sl_reason = check_stop_loss_allowed(
            _get_mkt(signal_obj.ticker),
            config.STOP_LOSS_CLOSE_WINDOW_MINUTES,
        )
        if not _sl_ok:
            logger.warning(
                "Suppressing stop-loss — time remaining",
                ticker=signal_obj.ticker,
                reason=_sl_reason,
                threshold_minutes=config.STOP_LOSS_CLOSE_WINDOW_MINUTES,
            )
            _restore_suppressed_stop(signal_obj.ticker, meta)
            return

    # Record signal intent (for fill-rate tracking)
    try:
        _store.record_signal({
            "ticker":      signal_obj.ticker,
            "side":        signal_obj.side.value,
            "edge":        signal_obj.edge,
            "edge_to_vig": signal_obj.edge_to_vig,
            "size_cents":  signal_obj.size_cents,
            "strategy":    signal_obj.strategy,
        })
    except sqlite3.Error as exc:
        # Statistics only: a locked database must not cost us a stop-loss.
        logger.error(f"Could not record signal: {exc!r}", ticker=signal_obj.ticker)

    logger.signal_generated(
        ticker=signal_obj.ticker,
        side=signal_obj.side.value,
        size_cents=signal_obj.size_cents,
        edge=signal_obj.edge,
        edge_to_vig=signal_obj.edge_to_vig,
        strategy=signal_obj.strategy,
    )

    if not _circuit_breaker.approve(signal_obj):
        if phase in ("entry", "leg_1"):
            _rollback_pending_entry(signal_obj.ticker)
        elif phase == "hedge":
            _rollback_pending_hedge(signal_obj.ticker)
        elif phase in ("exit", "stop_loss"):
            from strategy.high_prob_strategy import HighProbStrategy
            from strategy.mean_reversion_strategy import MeanReversionStrategy

            if isinstance(_strategy, (HighProbStrategy, MeanReversionStrategy)):
                _rollback_pending_exit(signal_obj.ticker, phase)
            elif phase == "stop_loss":
                _rollback_pending_stop(signal_obj.ticker)
        return

    # Determine trade_type from signal metadata
    phase      = meta.get("phase", "entry")      # "entry"|"hedge"|"stop_loss"
    arb_leg    = meta.get("leg_number")          # 1|2|None
    trade_type = f"leg_{arb_leg}" if arb_leg else phase
    ticker     = signal_obj.ticker

    cancel_order_id = meta.get("cancel_order_id")
    if cancel_order_id and _execution:
        cancelled = await _execution.cancel_order(cancel_order_id, ticker=ticker)
        if cancelled:
            _exit_cancel_failures.pop(cancel_order_id, None)
            await _order_left_the_book(cancel_order_id)
            if meta.get("replaces_stop") and not _cap_at_unsold(
                signal_obj, cancel_order_id
            ):
                _rollback_pending_stop(ticker)
                return
        elif (
            phase == "stop_loss"
            and _is_round_trip_strategy()
            and not _exit_cancel_should_retry(cancel_order_id)
        ):
            logger.warning(
                "Take-profit cancel kept failing — treating it as gone, sending stop",
                ticker=ticker,
                cancel_order_id=cancel_order_id,
                consecutive_failures=MAX_EXIT_CANCEL_FAILURES,
                strategy=signal_obj.strategy,
            )
            await _order_left_the_book(cancel_order_id)
        else:
            # Never submit the replacement while the prior resting order may
            # still be live — that is exactly how duplicate stop/hedge orders
            # pile up (the abandoned-order leak seen in production). Roll back
            # so the strategy retries the cancel+replace on a later tick.
            logger.warning(
                "Skipping replacement order: prior order cancel failed",
                ticker=ticker,
                cancel_order_id=cancel_order_id,
                phase=phase,
                strategy=signal_obj.strategy,
            )
            if phase in ("entry", "leg_1"):
                _rollback_pending_entry(ticker)
            elif phase == "hedge":
                _rollback_pending_hedge(ticker)
            elif phase in ("exit", "stop_loss"):
                if _is_round_trip_strategy():
                    # Put the take-profit id back so the next tick retries this
                    # cancel instead of posting a second take-profit.
                    _restore_suppressed_stop(ticker, meta)
                elif phase == "stop_loss":
                    _rollback_pending_stop(ticker)
            return

    # Submit order to exchange (blotter records on confirmed WS fill only)
    submit_ctx = _build_pending_context(
        ticker=ticker,
        trade_type=trade_type,
        meta=meta,
        strategy=signal_obj.strategy,
        side=signal_obj.side.value,
    )
    if phase not in ("entry", "leg_1"):
        # A late fill must book to this trade, even after a new one starts.
        submit_ctx["trade_id"] = _active_trades.get(ticker)
    _inflight_submits[ticker] = submit_ctx

    client_order_id = str(uuid.uuid4())
    signal_obj.meta = {**meta, "client_order_id": client_order_id}
    _journal("sending", client_order_id, submit_ctx)
    try:
        order = await _execution.submit_order(signal_obj)
    except Exception as exc:
        # An escaped error would leave the strategy waiting on this order forever.
        logger.error(f"Order submit crashed: {exc!r}", ticker=ticker, phase=phase)
        order = None
    if order:
        _journal("accepted", client_order_id, order.get("order_id", ""))
    elif client_order_id not in getattr(_execution, "unresolved", ()):
        _journal("not_placed", client_order_id)
    if not order:
        _inflight_submits.pop(ticker, None)
        if phase in ("entry", "leg_1"):
            _rollback_pending_entry(ticker)
        elif phase == "hedge":
            _rollback_pending_hedge(ticker)
        elif phase in ("exit", "stop_loss"):
            from strategy.high_prob_strategy import HighProbStrategy
            from strategy.mean_reversion_strategy import MeanReversionStrategy

            if isinstance(_strategy, (HighProbStrategy, MeanReversionStrategy)):
                _rollback_pending_exit(ticker, phase)
            elif phase == "stop_loss":
                _rollback_pending_stop(ticker)
        return

    _track_submitted_order(
        order,
        ticker=ticker,
        phase=phase,
        meta=meta,
        signal_obj=signal_obj,
        submit_ctx=submit_ctx,
    )


# ── Fill confirmed (WebSocket or REST reconciliation) ─────────────────────────

def _fill_dedup_key(fill: dict[str, Any]) -> str:
    """Stable identity for a fill so it is applied at most once."""
    trade_id = fill.get("trade_id")
    if trade_id:
        return f"t:{trade_id}"
    return "c:{}:{}:{}:{}".format(
        fill.get("order_id", ""),
        fill.get("contracts", 0),
        fill.get("price", 0),
        fill.get("action") or fill.get("side", ""),
    )


def _known_order_ids() -> set[str]:
    """Order ids the bot is still tracking (awaiting a fill) for reconciliation."""
    ids = set(_pending_orders.keys())
    if _execution:
        ids |= set(_execution.open_orders.keys())
    return ids


def _live_inventory_rows() -> list[dict]:
    """Parents with live contract inventory, including stopped leftovers."""
    if not _blotter:
        return []
    getter = getattr(_blotter, "live_inventory_summary", None)
    if callable(getter):
        return getter()
    return _blotter.open_positions_summary()


def _restore_active_trades_from_blotter() -> None:
    """Map live blotter inventory back to in-memory ticker → trade_id."""
    if not _blotter:
        return
    for row in _live_inventory_rows():
        ticker = row.get("ticker")
        trade_id = row.get("trade_id")
        if ticker and trade_id:
            _active_trades[ticker] = trade_id


RECOVERY_ALERT_ATTEMPTS = 6  # about 30 seconds


async def _recover_orders() -> None:
    """
    Settle what earlier runs left open: cancel our orders still resting and book
    fills that arrived while nothing was running.

    Runs before the strategy sees any position, and touches only orders in this
    worker's own journal. Unattended, a leftover take-profit would otherwise sit
    beside a new one and sell the position twice.
    """
    global _strategy
    _processed_fill_ids.update(_order_journal.applied_fills())
    # Book into the blotter only; the strategy is restored from it afterwards.
    strategy, _strategy = _strategy, None
    try:
        for row in _order_journal.open_orders():
            delay = 1.0
            attempts = 0
            while not _shutdown_event.is_set():
                attempts += 1
                try:
                    await _recover_order(row)
                    break
                except Exception as exc:
                    # Trading without knowing could sell the same thing twice.
                    logger.error(
                        f"Could not recover an earlier order — trying again: {exc!r}",
                        ticker=row["ticker"],
                        order_id=row["order_id"],
                    )
                    if attempts == RECOVERY_ALERT_ATTEMPTS:
                        push_alert.send_in_background(
                            "Trading bot is stuck starting",
                            "It cannot check an order from its last run, so it is not "
                            "trading or managing positions. It keeps trying.",
                        )
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60.0)
    finally:
        _strategy = strategy


async def _recover_order(row: dict[str, Any]) -> None:
    ticker = row["ticker"]
    if row["order_id"]:
        order = await _execution.fetch_order(row["order_id"])
    else:
        order = await _execution.find_order(
            ticker, row["client_order_id"], since=row["sent_at"] - 600
        )
    if order is None:
        _journal("not_placed", row["client_order_id"])
        return

    order_id = order["order_id"]
    _journal("accepted", row["client_order_id"], order_id)
    if should_track_as_open_order(order):
        logger.warning(
            "Cancelling an order left by an earlier run", ticker=ticker, order_id=order_id
        )
        await _execution.cancel_order(order_id, ticker=ticker)
        order = await _execution.fetch_order(order_id)
        if order is None or should_track_as_open_order(order):
            raise RuntimeError(f"order {order_id} is still open after a cancel")

    if _order_count_field(order, "fill_count") > 0:
        trade_id = row["trade_id"] or _active_trades.get(ticker)
        booked = 0
        for raw in await _execution.fetch_order_fills(order_id):
            fill = normalize_fill_message(raw)
            if _fill_dedup_key(fill) in _processed_fill_ids:
                continue
            _pending_orders[order_id] = {
                "ticker": ticker, "trade_type": row["trade_type"], "meta": {},
                "strategy": row["strategy"], "side": row["side"],
                "category": "Unknown", "trade_id": trade_id,
            }
            on_fill_received(fill)
            booked += fill["contracts"]
        if booked:
            logger.warning(
                "Booked fills that arrived while the bot was down",
                ticker=ticker,
                order_id=order_id,
                trade_type=row["trade_type"],
                contracts=booked,
            )
            if row["trade_type"] == "hedge" and trade_id:
                _blotter.mark_trade_hedged(trade_id, notes="recovered")
            elif row["trade_type"] in ("exit", "stop_loss"):
                _close_trade_if_flat(ticker, "recovered")
    _forget_order(order_id)


def _drop_unheld_positions(snapshot: Any) -> list[str]:
    """
    Stop managing positions Kalshi says we do not hold in full, for example
    after the operator sold one by hand. Selling them would open a new position
    the other way. The blotter row stays, which also blocks new entries in this
    worker until someone looks.
    """
    held = {
        p.ticker: p.contracts if p.side == "yes" else -p.contracts
        for p in snapshot.positions
    }
    dropped = []
    for row in _live_inventory_rows():
        ticker = row["ticker"]
        # Kalshi nets YES against NO, so compare the difference.
        net = sum(
            leg.contracts if leg.side == "yes" else -leg.contracts
            for leg in _blotter.query_legs(ticker=ticker, status="open")
        )
        actual = held.get(ticker, 0.0)
        if ticker in dropped or net == 0 or actual * (1 if net > 0 else -1) >= abs(net) - 0.01:
            continue
        dropped.append(ticker)
        _strategy._positions.pop(ticker, None)
        logger.error(
            "Kalshi holds less than the blotter says — not managing this position",
            ticker=ticker,
            trade_id=row["trade_id"],
            blotter_net_yes=net,
            kalshi_net_yes=actual,
        )
    if dropped:
        push_alert.send_in_background(
            "Trading bot is ignoring a position",
            "Kalshi shows fewer contracts than the bot's records, so the bot is not "
            "managing that position. Check it by hand.",
        )
    return dropped


def _reservation_tickers() -> set[str]:
    """Tickers that occupy the working concurrent slot besides strategy state.

    Open / partially-hedged blotter leftovers plus in-flight submits. Stopped
    or closed parents that still have leftover open legs (T-0039 / L-0047)
    occupy the slot too. Hedged parents have locked P&L and do not.
    """
    reserved: set[str] = set()
    for row in _live_inventory_rows():
        ticker = row.get("ticker")
        status = str(row.get("status") or "").lower()
        if ticker and status != "hedged":
            reserved.add(str(ticker))
    for ctx in _pending_orders.values():
        ticker = ctx.get("ticker")
        if ticker:
            reserved.add(str(ticker))
    for ctx in _inflight_submits.values():
        ticker = ctx.get("ticker")
        if ticker:
            reserved.add(str(ticker))
    return reserved


def _restore_strategy_positions_from_blotter() -> list[str]:
    """Rehydrate strategy state + return leftover tickers to put on the watchlist."""
    if not _blotter or _strategy is None:
        return []

    from strategy.green_up_strategy import GreenUpStrategy
    from strategy.high_prob_strategy import HighProbStrategy

    seeded: list[str] = []
    for row in _live_inventory_rows():
        ticker = row.get("ticker")
        trade_id = row.get("trade_id")
        status = str(row.get("status") or "").lower()
        if not ticker:
            continue
        legs = _blotter.get_legs_for_trade(trade_id) if trade_id else []
        entry_legs = [
            leg for leg in legs
            if str(getattr(leg, "trade_type", "")).lower() in ("entry", "leg_1")
        ]
        if not entry_legs:
            entry_legs = [
                leg for leg in legs
                if str(getattr(leg, "side", "")).lower() == "yes"
            ]
        hedge_legs = [
            leg for leg in legs
            if str(getattr(leg, "trade_type", "")).lower() == "hedge"
        ]
        entry_price = int(getattr(entry_legs[0], "entry_price", 0) or 0) if entry_legs else 0
        entry_contracts = sum(int(getattr(leg, "contracts", 0) or 0) for leg in entry_legs)
        entry_stake = sum(
            int(getattr(leg, "entry_price", 0) or 0) * int(getattr(leg, "contracts", 0) or 0)
            for leg in entry_legs
        )
        if entry_stake <= 0:
            entry_stake = int(row.get("total_cost_cents") or 0)
        if entry_contracts <= 0:
            entry_contracts = int(row.get("total_contracts") or 0)
        if entry_price <= 0:
            logger.warning(
                "Skipping strategy restore — missing entry price",
                ticker=ticker,
                trade_id=trade_id,
            )
            seeded.append(str(ticker))
            continue

        hedged = status == "hedged" or bool(hedge_legs)
        hedge_price = int(getattr(hedge_legs[0], "entry_price", 0) or 0) if hedge_legs else 0
        hedge_stake = sum(
            int(getattr(leg, "entry_price", 0) or 0) * int(getattr(leg, "contracts", 0) or 0)
            for leg in hedge_legs
        )

        if isinstance(_strategy, GreenUpStrategy):
            _strategy.restore_open_position(
                str(ticker),
                entry_price_cents=entry_price,
                entry_stake_cents=entry_stake,
                entry_contracts=entry_contracts,
                hedged=hedged,
                hedge_price_cents=hedge_price,
                hedge_stake_cents=hedge_stake,
            )
        elif isinstance(_strategy, HighProbStrategy):
            _strategy.restore_open_position(
                str(ticker),
                entry_price_cents=entry_price,
                entry_stake_cents=entry_stake,
            )
        seeded.append(str(ticker))
    return seeded


def _build_pending_context(
    *,
    ticker: str,
    trade_type: str,
    meta: dict[str, Any],
    strategy: str,
    side: str,
) -> dict[str, Any]:
    enriched = dict(meta) if meta else {}
    if _instance_id and "instance_id" not in enriched:
        enriched["instance_id"] = _instance_id
    return {
        "ticker":     ticker,
        "trade_type": trade_type,
        "meta":       enriched,
        "strategy":   strategy,
        "category":   enriched.get("category", "Unknown"),
        "side":       side,
    }


def _infer_pending_context(
    fill: dict[str, Any],
    order_id: str,
) -> dict[str, Any] | None:
    """
    Reconstruct submit context when a fill arrives before _pending_orders
    is keyed (async race) or when reconciliation delivers a fill we own.
    """
    ticker = fill.get("ticker", "")
    if not ticker or not _strategy:
        return None

    from strategy.green_up_strategy import GreenUpStrategy, PositionState as GUState

    if isinstance(_strategy, GreenUpStrategy):
        pos = _strategy.get_position(ticker)
        if pos is None:
            return None
        side = fill.get("side", "")
        # Match working orders by id first. A delayed buy-NO stop fill that
        # arrives after rollback to ENTERED must not be inferred as a hedge
        # (that books leftover NO inventory — T-0015 / T-0021).
        if pos.stop_order_id and order_id == pos.stop_order_id:
            return _build_pending_context(
                ticker=ticker,
                trade_type="stop_loss",
                meta={},
                strategy=_strategy.name,
                side="yes",
            )
        if pos.hedge_order_id and order_id == pos.hedge_order_id:
            return _build_pending_context(
                ticker=ticker,
                trade_type="hedge",
                meta={},
                strategy=_strategy.name,
                side="no",
            )
        if pos.entry_order_id and order_id == pos.entry_order_id:
            return _build_pending_context(
                ticker=ticker,
                trade_type="entry",
                meta={},
                strategy=_strategy.name,
                side="yes",
            )
        if pos.state == GUState.WATCHING and side == "yes":
            return _build_pending_context(
                ticker=ticker,
                trade_type="entry",
                meta={},
                strategy=_strategy.name,
                side="yes",
            )
        if pos.state == GUState.STOPPING:
            return _build_pending_context(
                ticker=ticker,
                trade_type="stop_loss",
                meta={},
                strategy=_strategy.name,
                side="yes",
            )
        if pos.state in (GUState.HEDGING, GUState.ENTERED) and side == "no":
            return _build_pending_context(
                ticker=ticker,
                trade_type="hedge",
                meta={},
                strategy=_strategy.name,
                side="no",
            )

    from strategy.high_prob_strategy import HighProbStrategy, PositionState as HPState
    from strategy.mean_reversion_strategy import (
        MeanReversionStrategy,
        PositionState as MRState,
    )

    if isinstance(_strategy, (HighProbStrategy, MeanReversionStrategy)):
        pos = _strategy.get_position(ticker)
        if pos is None:
            return None
        exit_pending = HPState.EXIT_PENDING if isinstance(_strategy, HighProbStrategy) else MRState.EXIT_PENDING
        entered = HPState.ENTERED if isinstance(_strategy, HighProbStrategy) else MRState.ENTERED
        watching = HPState.WATCHING if isinstance(_strategy, HighProbStrategy) else MRState.WATCHING
        side = fill.get("side", "")
        if pos.state == watching and side == "yes":
            return _build_pending_context(
                ticker=ticker,
                trade_type="entry",
                meta={},
                strategy=_strategy.name,
                side="yes",
            )
        if pos.state == exit_pending:
            phase = "stop_loss" if getattr(pos, "stop_order_sent", False) else "exit"
            return _build_pending_context(
                ticker=ticker,
                trade_type=phase,
                meta={},
                strategy=_strategy.name,
                side="yes",
            )
        if pos.state == entered and side == "yes":
            return _build_pending_context(
                ticker=ticker,
                trade_type="entry",
                meta={},
                strategy=_strategy.name,
                side="yes",
            )

    return None


def _fill_is_yes_stop_or_exit(
    fill: dict[str, Any],
    pending: dict[str, Any] | None,
    order_id: str,
) -> bool:
    """True when this fill is a protective YES flatten (stop or take-profit)."""
    if pending:
        return pending.get("trade_type") in ("exit", "stop_loss")
    if not _strategy:
        return False

    ticker = fill.get("ticker", "")
    from strategy.green_up_strategy import GreenUpStrategy, PositionState as GUState
    from strategy.high_prob_strategy import HighProbStrategy, PositionState as HPState
    from strategy.mean_reversion_strategy import (
        MeanReversionStrategy,
        PositionState as MRState,
    )

    if isinstance(_strategy, GreenUpStrategy):
        pos = _strategy.get_position(ticker)
        if pos is None:
            return False
        if pos.stop_order_id and order_id == pos.stop_order_id:
            return True
        return pos.state == GUState.STOPPING

    if isinstance(_strategy, (HighProbStrategy, MeanReversionStrategy)):
        pos = _strategy.get_position(ticker)
        if pos is None:
            return False
        exit_pending = (
            HPState.EXIT_PENDING
            if isinstance(_strategy, HighProbStrategy)
            else MRState.EXIT_PENDING
        )
        if pos.state == exit_pending:
            return True
        if getattr(pos, "stop_order_id", "") and order_id == pos.stop_order_id:
            return True
        if getattr(pos, "tp_order_id", "") and order_id == pos.tp_order_id:
            return True
    return False


def _resolve_pending_context(
    fill: dict[str, Any],
    order_id: str,
) -> dict[str, Any] | None:
    """Look up submit context for a fill from order id, inflight, or strategy."""
    ticker = fill.get("ticker", "")
    pending = _pending_orders.get(order_id) if order_id else None
    if pending:
        return pending
    if ticker:
        pending = _inflight_submits.get(ticker)
        if pending:
            return pending
    return _infer_pending_context(fill, order_id)


def _close_entry_leg_on_exit(
    trade_id:   str,
    ticker:     str,
    exit_price: int,
    close_type: str,
    order_id:   str,
    is_taker:   bool = True,
    contracts:  int = 0,
) -> bool:
    """
    Realise P&L on an early exit/stop by closing ``contracts`` of the open entry.

    Green-up stops and high-prob take-profits *flatten* the YES position rather
    than opening a new one. Booking the closing fill as a fresh leg (the old
    behaviour) left the entry leg perpetually "open" with no realised P&L and a
    phantom extra contract on the parent trade. Closing the entry leg at the
    fill price records the true realised P&L instead.

    Kalshi sell-YES @ P ≡ buy-NO @ (100-P). Callers must pass the YES-book
    exit (``yes_exit_cents_from_fill`` / ``as_yes_sell_flatten_fill``), not
    the complementary NO price — booking NO cents as a YES exit printed
    T-0015 as +82¢ instead of a ~9¢ stop loss.

    Returns True when an entry leg was closed.
    """
    if _blotter is None:
        return False

    open_entries = _blotter.query_legs(
        parent_trade_id=trade_id, trade_type="entry", status="open"
    )
    if not open_entries:
        # Arbitrage entries are booked as leg_1/leg_2 — fall back to any open leg.
        open_entries = _blotter.query_legs(
            parent_trade_id=trade_id, status="open"
        )
    if not open_entries:
        logger.warning(
            "Blotter: exit fill with no open entry leg — skipping close",
            trade_id=trade_id,
            ticker=ticker,
            order_id=order_id,
            close_type=close_type,
        )
        return False

    left = contracts
    for entry_leg in open_entries:
        if left <= 0:
            break
        closing = min(left, entry_leg.contracts)
        left -= closing
        pnl = _blotter.close_leg(
            entry_leg.leg_id,
            exit_price=exit_price,
            close_type=close_type,
            is_taker=is_taker,
            contracts=closing,
        )
        logger.info(
            "Blotter: entry leg closed on exit fill",
            leg_id=entry_leg.leg_id,
            trade_id=trade_id,
            ticker=ticker,
            contracts=closing,
            exit_price=exit_price,
            realised_pnl_cents=pnl,
            realised_pnl_usd=round(pnl / 100, 2),
            close_type=close_type,
        )
    if left > 0:
        logger.error(
            "Blotter: sold more contracts than the blotter held",
            trade_id=trade_id,
            ticker=ticker,
            order_id=order_id,
            excess_contracts=left,
        )
    return True


def _close_trade_if_flat(ticker: str, notes: str) -> None:
    """Close the parent trade once no contracts are left; otherwise keep it."""
    trade_id = _active_trades.get(ticker)
    if not trade_id:
        return
    if any(
        leg.contracts > 0
        for leg in _blotter.query_legs(parent_trade_id=trade_id, status="open")
    ):
        return
    _active_trades.pop(ticker, None)
    _blotter.close_trade(trade_id, notes=notes)


def _cancel_leftover_orders(ticker: str) -> None:
    """After a full exit, cancel anything still resting on that market."""
    pos = _strategy.get_position(ticker) if _strategy and _execution else None
    if pos is None or pos.state.value not in ("stopped", "closed"):
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    for order_id, order in _execution.open_orders.items():
        if order.get("ticker") == ticker:
            loop.create_task(_cancel_and_forget(order_id, ticker))


async def _cancel_and_forget(order_id: str, ticker: str) -> None:
    if await _execution.cancel_order(order_id, ticker=ticker):
        await _order_left_the_book(order_id)


def on_fill_received(fill: dict[str, Any]) -> None:
    global _active_trades
    """
    Called when a confirmed fill arrives — either from the WebSocket ``fill``
    channel or from the REST fill-reconciliation safety net.

    Authoritative fill record — advances strategy state machines, updates risk,
    blotter legs, and clears fill-timeout alerts. Idempotent: a fill already
    applied (by id) is ignored, so the WS and REST paths can run concurrently.
    """
    dedup_key = _fill_dedup_key(fill)
    if dedup_key in _processed_fill_ids:
        return
    _processed_fill_ids.add(dedup_key)

    order_id = fill.get("order_id", "")
    ticker   = fill.get("ticker", "")
    if order_id:
        _order_fills[order_id] = (
            _order_fills.get(order_id, 0) + int(fill.get("contracts") or 0)
        )
    pending  = _resolve_pending_context(fill, order_id)
    if _fill_is_yes_stop_or_exit(fill, pending, order_id):
        fill = as_yes_sell_flatten_fill(fill)
    exit_entry_closed = False

    if _strategy:
        _strategy.on_fill(fill)

    # Blotter: record only on confirmed exchange fills
    if _blotter and pending and ticker:
        trade_type = pending.get("trade_type", "entry")
        meta       = pending.get("meta") or {}
        price      = int(fill.get("price") or 0)
        contracts  = int(fill.get("contracts") or 0)
        # Liquidity role is missing on some fills; assume the dearer taker fee.
        is_taker   = fill.get("is_taker") is not False
        if trade_type in ("entry", "leg_1") and ticker not in _active_trades:
            trade_id = _blotter.open_trade(
                ticker=ticker,
                category=pending.get("category", "Unknown"),
                strategy=pending.get("strategy", ""),
                trade_type="multi_leg" if str(trade_type).startswith("leg") else "single",
            )
            _active_trades[ticker] = trade_id
        else:
            trade_id = pending.get("trade_id") or _active_trades.get(ticker)

        if trade_id:
            if trade_type in ("exit", "stop_loss"):
                # Closing fill — realise P&L against the open entry leg rather
                # than booking a phantom new opposing position. Ignore 0-size
                # fills (T-0021 stream logged contracts: 0 while YES was live).
                if contracts > 0:
                    exit_entry_closed = _close_entry_leg_on_exit(
                        trade_id, ticker, price, trade_type, order_id,
                        is_taker=is_taker, contracts=contracts,
                    )
            else:
                leg_id = _blotter.record_fill(
                    parent_trade_id=trade_id,
                    order_id=order_id,
                    side=fill.get("side", pending.get("side", "yes")),
                    trade_type=trade_type,
                    contracts=contracts,
                    entry_price=price,
                    strategy=pending.get("strategy", ""),
                    strategy_meta=meta,
                    is_taker=is_taker,
                )
                logger.info(
                    "Blotter: leg recorded (fill confirmed)",
                    leg_id=leg_id,
                    trade_id=trade_id,
                    order_id=order_id,
                    contracts=contracts,
                )

        if _store:
            size_cents = int(fill.get("size_cents") or 0)
            if size_cents <= 0 and contracts > 0 and price > 0:
                size_cents = contracts * price
            _store.record_fill({
                "ticker":     ticker,
                "side":       fill.get("side", ""),
                "size_cents": size_cents,
                "price":      price,
                "strategy":   pending.get("strategy", ""),
                "order_id":   order_id,
            })

    if _strategy and _blotter and ticker:
        from strategy.green_up_strategy import GreenUpStrategy, PositionState
        from strategy.high_prob_strategy import HighProbStrategy, PositionState as HPState
        from strategy.mean_reversion_strategy import (
            MeanReversionStrategy,
            PositionState as MRState,
        )

        if isinstance(_strategy, GreenUpStrategy):
            pos = _strategy.get_position(ticker)
            if pos and pos.state == PositionState.HEDGED:
                trade_id = _active_trades.pop(ticker, None)
                if trade_id:
                    _blotter.mark_trade_hedged(
                        trade_id,
                        locked_profit_cents=pos.locked_profit_cents,
                        notes=pos.state.value,
                    )
            elif pos and pos.state == PositionState.STOPPED:
                trade_id = _active_trades.get(ticker)
                if trade_id:
                    leftover = [
                        leg for leg in _blotter.query_legs(
                            parent_trade_id=trade_id, status="open"
                        )
                        if int(getattr(leg, "contracts", 0) or 0) > 0
                        and str(getattr(leg, "trade_type", "")).lower()
                        in ("entry", "leg_1")
                    ]
                    if leftover:
                        # Stop closed one add; leftover inventory stays in the
                        # slot so a new ticker cannot enter (Soak 6 T-0039).
                        entry_price = int(getattr(leftover[0], "entry_price", 0) or 0)
                        entry_contracts = sum(
                            int(getattr(leg, "contracts", 0) or 0) for leg in leftover
                        )
                        entry_stake = sum(
                            int(getattr(leg, "entry_price", 0) or 0)
                            * int(getattr(leg, "contracts", 0) or 0)
                            for leg in leftover
                        )
                        pos = _strategy.restore_open_position(
                            ticker,
                            entry_price_cents=entry_price,
                            entry_stake_cents=entry_stake,
                            entry_contracts=entry_contracts,
                        )
                        logger.warning(
                            "Blotter: stop fill left leftover inventory — keeping slot",
                            trade_id=trade_id,
                            ticker=ticker,
                            leftover_legs=[getattr(leg, "leg_id", "") for leg in leftover],
                            leftover_contracts=entry_contracts,
                            state=pos.state.value,
                        )
                    else:
                        _active_trades.pop(ticker, None)
                        _blotter.close_trade(trade_id, notes=pos.state.value)

        if isinstance(_strategy, HighProbStrategy):
            pos = _strategy.get_position(ticker)
            if pos and pos.state == HPState.CLOSED:
                _close_trade_if_flat(ticker, pos.state.value)
            elif exit_entry_closed:
                _close_trade_if_flat(ticker, "exit")

        if isinstance(_strategy, MeanReversionStrategy):
            pos = _strategy.get_position(ticker)
            if pos and pos.state == MRState.CLOSED:
                _close_trade_if_flat(ticker, pos.state.value)
            elif exit_entry_closed:
                _close_trade_if_flat(ticker, "exit")

    if _execution:
        _execution.record_fill(fill)
        if _is_order_done(order_id):
            _forget_order(order_id)
        if ticker:
            _cancel_leftover_orders(ticker)

    if _circuit_breaker:
        _circuit_breaker.record_fill(fill)

    if _alert_manager:
        _alert_manager.confirm_fill(order_id)

    if _store:
        _store.mark_signal_filled(ticker=ticker, order_id=order_id)

    _journal("fill_applied", dedup_key)

    logger.fill_received(
        order_id=order_id,
        ticker=ticker,
        side=fill.get("side", ""),
        price=fill.get("price", 0),
        contracts=fill.get("contracts", 0),
    )


# ── Kill switch (circuit breaker callback) ────────────────────────────────────

def _collect_owned_tickers() -> set[str]:
    """Tickers the bot owns (blotter open/hedged + in-memory strategy + pending)."""
    owned: set[str] = set()
    if _blotter:
        for row in _live_inventory_rows():
            ticker = row.get("ticker")
            if ticker:
                owned.add(str(ticker))
    if _strategy is not None:
        positions = getattr(_strategy, "_positions", None)
        if isinstance(positions, dict):
            owned.update(str(t) for t in positions)
    for ctx in _pending_orders.values():
        ticker = ctx.get("ticker")
        if ticker:
            owned.add(str(ticker))
    for ctx in _inflight_submits.values():
        ticker = ctx.get("ticker")
        if ticker:
            owned.add(str(ticker))
    owned.update(_active_trades.keys())
    return owned


def _sync_circuit_breaker(snap) -> None:
    """Push the latest portfolio snapshot into the breaker with sleeve tickers."""
    if _circuit_breaker is None:
        return
    if str(getattr(config, "RISK_SCOPE", "account")).lower() == "sleeve":
        _circuit_breaker.set_owned_tickers(_collect_owned_tickers())
    _circuit_breaker.sync_from_portfolio(snap)


async def _portfolio_risk_sync_loop(interval_seconds: float) -> None:
    """Refresh exchange portfolio and sync circuit breaker + entry-gate cache."""
    global _portfolio_snapshot

    while not _shutdown_event.is_set():
        try:
            reason = portfolio_halt_reason()
            if reason and _circuit_breaker:
                _circuit_breaker.halt_for_portfolio(reason)
        except Exception as exc:
            # An unreadable gate already blocks entries.
            logger.warning(f"Could not read the portfolio gate: {exc!r}")
        try:
            if _portfolio_monitor:
                snap = await _portfolio_monitor.refresh()
                _portfolio_snapshot = snap
                _sync_circuit_breaker(snap)
        except Exception as exc:
            logger.warning(f"Portfolio risk sync failed: {exc}")
        try:
            await asyncio.wait_for(
                _shutdown_event.wait(),
                timeout=interval_seconds,
            )
            break
        except asyncio.TimeoutError:
            pass


def _collect_strategy_states(session_tickers: list[str]) -> dict[str, str]:
    """Return ``{ticker: state_value}`` for session tickers with strategy positions."""
    if not _strategy:
        return {}
    states: dict[str, str] = {}
    for ticker in session_tickers:
        pos = _strategy.get_position(ticker)
        if pos is not None:
            states[ticker] = pos.state.value
    return states


async def _runtime_limit_loop(minutes: float) -> None:
    """Trigger the same graceful shutdown as Ctrl+C after a wall-clock limit."""
    if minutes <= 0:
        return
    try:
        await asyncio.wait_for(_shutdown_event.wait(), timeout=float(minutes) * 60.0)
    except asyncio.TimeoutError:
        logger.info(
            "Max runtime reached — graceful shutdown",
            max_runtime_minutes=minutes,
        )
        _shutdown_event.set()


async def _session_exit_loop(
    session_tickers: list[str],
    *,
    exit_on_settle: bool,
    exit_when_flat: bool,
    interval_seconds: float,
) -> None:
    """Poll session completion conditions and trigger graceful shutdown."""
    from discovery.market_registry import get_market
    from trading.session_exit import should_exit_on_settle, should_exit_when_flat

    while not _shutdown_event.is_set():
        try:
            if _settlement_watcher and exit_on_settle:
                await _settlement_watcher.check_now()

            market_statuses: dict[str, dict] = {}
            if _settlement_watcher and (exit_on_settle or exit_when_flat):
                market_statuses = await _settlement_watcher.fetch_market_statuses(
                    session_tickers
                )

            open_blotter = _blotter.open_positions_summary() if _blotter else []
            open_orders = _execution.open_orders if _execution else {}
            strategy_states = _collect_strategy_states(session_tickers)
            markets = {ticker: get_market(ticker) for ticker in session_tickers}

            if exit_on_settle:
                reason = should_exit_on_settle(
                    session_tickers,
                    market_statuses,
                    open_blotter,
                )
                if reason:
                    logger.info(
                        "Session auto-exit (--exit-on-settle)",
                        reason=reason,
                    )
                    logger.shutdown(reason=f"session auto-exit: {reason}")
                    _shutdown_event.set()
                    break

            if exit_when_flat:
                reason = should_exit_when_flat(
                    session_tickers,
                    market_statuses,
                    markets,
                    open_blotter,
                    open_orders,
                    strategy_states,
                )
                if reason:
                    logger.info(
                        "Session auto-exit (--exit-when-flat)",
                        reason=reason,
                    )
                    logger.shutdown(reason=f"session auto-exit: {reason}")
                    _shutdown_event.set()
                    break
        except Exception as exc:
            logger.warning(f"Session exit check failed: {exc}")

        try:
            await asyncio.wait_for(
                _shutdown_event.wait(),
                timeout=interval_seconds,
            )
            break
        except asyncio.TimeoutError:
            pass


async def kill_switch() -> None:
    """
    Called by CircuitBreaker when any risk limit is breached. Stops buying for
    good, keeps managing exits, and shuts down once nothing is left to manage.
    """
    reason = "kill switch activated — no more buying, exits still managed"
    logger.risk_breach(reason)

    # Write an out-of-band sentinel file *before* anything else. The
    # risk_breach line above goes through the buffered JSONL file handler
    # and can be lost if the process exits before that handler flushes
    # (see docs/ROADMAP.md); this alert is fsync'd immediately so an
    # external watcher (scripts/watch_kill_switch.ps1) sees the trip even
    # then. It only records — it never cancels orders or flattens.
    try:
        from risk.kill_switch_alert import alert_kill_switch
        alert_kill_switch(reason)
    except Exception as exc:  # pragma: no cover - alerting must never block the trip
        logger.error(f"kill_switch_alert failed: {exc}")

    # The supervisor sends its own alert, once for all workers.
    if not (_circuit_breaker and _circuit_breaker.portfolio_halt):
        push_alert.send_in_background(
            "Trading bot stopped buying",
            "One strategy reached a loss limit. It keeps managing the positions it "
            "holds and stops once it holds none.",
        )
    await _wind_down()


WIND_DOWN_POLL_SECONDS: float = 5.0


async def _wind_down() -> None:
    """Keep entries off the book, and shut down once nothing is left to manage."""
    while not _shutdown_event.is_set():
        try:
            await _cancel_resting_entries()
            if not (_live_inventory_rows() or _pending_orders or _inflight_submits):
                logger.shutdown(reason="risk limit reached and nothing left to manage")
                _shutdown_event.set()
                return
        except Exception as exc:
            logger.error(f"Wind-down check failed — trying again: {exc!r}")
        try:
            await asyncio.wait_for(_shutdown_event.wait(), WIND_DOWN_POLL_SECONDS)
        except asyncio.TimeoutError:
            pass


async def _cancel_resting_entries() -> None:
    entries = [
        (order_id, ctx.get("ticker", ""))
        for order_id, ctx in _pending_orders.items()
        if ctx.get("trade_type") in ("entry", "leg_1")
    ]
    for order_id, ticker in entries:
        if order_id in _execution.open_orders:
            await _execution.cancel_order(order_id, ticker=ticker)
        if (
            order_id not in _execution.open_orders
            or order_id in _execution.missing_orders
        ):
            await _order_left_the_book(order_id)


FEED_LOST_SECONDS: float = 300.0
FEED_CHECK_SECONDS: float = 30.0


async def _feed_alert_loop() -> None:
    """Alert the phone when Kalshi's live feed stays silent, and when it returns."""
    quiet_since = time.monotonic()  # no feed is expected without tickers
    lost = False
    while not _shutdown_event.is_set():
        now = time.monotonic()
        if not _ingestor.tickers:
            quiet_since = now
        silent = now - max(quiet_since, _ingestor.last_message_at) > FEED_LOST_SECONDS
        if silent != lost:
            if silent:
                title = "Trading bot lost the live feed"
                text = (
                    "No prices from Kalshi for 5 minutes. The bot keeps reconnecting, "
                    "but stop-losses may not trigger until it does."
                )
            else:
                title, text = "Trading bot live feed is back", "Prices are arriving again."
            # Offline, the alert fails too, so keep trying until it gets through.
            if await asyncio.to_thread(push_alert.send, title, text):
                lost = silent
        try:
            await asyncio.wait_for(_shutdown_event.wait(), FEED_CHECK_SECONDS)
        except asyncio.TimeoutError:
            pass


# ── Background tasks ─────────────────────────────────────────────────────────

TASK_RESTART_BASE_SECONDS: float = 1.0
TASK_RESTART_MAX_SECONDS: float = 60.0


async def _keep_running(name: str, start: Callable[[], Awaitable[None]]) -> None:
    """
    Run a background loop, restarting it if it raises.

    Nothing awaits these tasks before shutdown, so an uncaught error would end
    one silently while the bot still looked alive.
    """
    delay = TASK_RESTART_BASE_SECONDS
    while True:
        started = time.monotonic()
        try:
            await start()
            return
        except Exception as exc:
            if time.monotonic() - started > TASK_RESTART_MAX_SECONDS:
                delay = TASK_RESTART_BASE_SECONDS
            logger.error(
                f"Background task crashed — restarting: {exc!r}",
                task=name,
                restart_in_s=delay,
            )
        await asyncio.sleep(delay)
        delay = min(delay * 2, TASK_RESTART_MAX_SECONDS)


# ── OS signal handler ─────────────────────────────────────────────────────────

def _handle_signal(sig, frame) -> None:
    logger.shutdown(reason=f"OS signal {sig} received")
    _shutdown_event.set()


def _install_signal_handlers() -> None:
    signal.signal(signal.SIGINT,  _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)
    # The supervisor stops workers with CTRL_BREAK on Windows. Unhandled, that
    # kills the process before it can cancel resting orders.
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, _handle_signal)


# ── CLI ───────────────────────────────────────────────────────────────────────

def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Kalshi prediction market trading bot")
    parser.add_argument(
        "--strategy",
        default=os.getenv("KALSHI_STRATEGY", config.DEFAULT_STRATEGY),
        choices=list(VALID_STRATEGIES),
        help=(
            f"Strategy engine (default: {config.DEFAULT_STRATEGY}, "
            "or KALSHI_STRATEGY env)"
        ),
    )
    parser.add_argument(
        "--instance",
        default=None,
        metavar="PATH",
        help=(
            "Load a StrategyInstance YAML/JSON (sets strategy, universe, risk, "
            "persistence). Optional --instance-id when PATH is a portfolio file."
        ),
    )
    parser.add_argument(
        "--instance-id",
        default=None,
        metavar="ID",
        help="Select instance id from a portfolio file used with --instance",
    )
    parser.add_argument(
        "--tickers",
        default=None,
        help="Comma-separated tickers (overrides KALSHI_TICKERS)",
    )
    parser.add_argument(
        "--model-prob",
        nargs="*",
        metavar="TICKER:PROB",
        help="Kelly: model P(YES) per ticker, e.g. PRES-2024-DEM:0.62",
    )
    parser.add_argument(
        "--entry-max",
        "--entry_max",
        "--entry-max-price",
        "--entry_max_price",
        type=int,
        default=None,
        dest="entry_max",
        metavar="CENTS",
        help=(
            "Green-up: max YES ask to enter (cents). Omit with --gu-no-entry-max "
            "for no cap. Env KALSHI_GREEN_UP_ENTRY_MAX (0/none=off)"
        ),
    )
    parser.add_argument(
        "--gu-no-entry-max",
        action="store_true",
        help="Green-up: disable --entry-max cap (enter at current book prices)",
    )
    parser.add_argument(
        "--hedge-trigger",
        "--hedge_trigger",
        type=int,
        default=None,
        dest="hedge_trigger",
        metavar="CENTS",
        help="Green-up: YES bid to trigger hedge (absolute mode; cents)",
    )
    parser.add_argument(
        "--hedge-offset",
        "--hedge_offset",
        type=int,
        default=None,
        dest="hedge_offset",
        metavar="CENTS",
        help=(
            "Green-up: hedge when YES bid >= entry + N cents (relative mode; "
            "overrides --hedge-trigger). Env KALSHI_GREEN_UP_HEDGE_OFFSET"
        ),
    )
    parser.add_argument(
        "--hedge-mode",
        default=None,
        choices=["full_green", "stake_back", "partial"],
    )
    parser.add_argument(
        "--stop-loss",
        "--stop_loss",
        type=float,
        default=None,
        dest="stop_loss",
        help=(
            "Green-up: stop when YES bid falls this many cents below entry "
            "(max loss per contract ≈ N cents; default 10)"
        ),
    )
    parser.add_argument(
        "--max-concurrent-positions",
        type=int,
        default=None,
        metavar="N",
        help=(
            "Max simultaneous open/pending positions per strategy "
            "(0=unlimited; env KALSHI_MAX_CONCURRENT_POSITIONS)"
        ),
    )
    parser.add_argument(
        "--gu-entry-mode",
        default=None,
        choices=[
            "passive", "cross_spread", "market",
            "limit_at_ask", "limit_at_bid", "limit_at_mid", "limit_offset",
        ],
        help=(
            "Green-up: entry order pricing — market (IOC) or limit at bid/ask "
            "(env KALSHI_GREEN_UP_ENTRY_MODE)"
        ),
    )
    parser.add_argument(
        "--gu-exit-mode",
        default=None,
        choices=[
            "passive", "cross_spread", "market",
            "limit_at_ask", "limit_at_bid", "limit_at_mid", "limit_offset",
        ],
        help=(
            "Green-up: hedge/stop order pricing on buy-NO legs "
            "(env KALSHI_GREEN_UP_EXIT_MODE)"
        ),
    )
    parser.add_argument(
        "--gu-limit-offset",
        type=int,
        default=None,
        metavar="CENTS",
        help=(
            "Green-up: cents added to bid for limit_offset entry mode "
            "(negative = bid minus |n|). Env KALSHI_GREEN_UP_LIMIT_OFFSET"
        ),
    )
    parser.add_argument(
        "--gu-max-spread",
        type=int,
        default=None,
        metavar="CENTS",
        help=(
            "Green-up: skip entry when YES spread exceeds N cents "
            "(env KALSHI_GREEN_UP_MAX_SPREAD, default 8)"
        ),
    )
    parser.add_argument(
        "--gu-hedge-style",
        default=None,
        choices=["trigger", "resting"],
        help=(
            "Green-up: ``trigger`` waits for YES bid >= hedge level; "
            "``resting`` posts GTC buy-NO at trigger after entry fill "
            "(env KALSHI_GREEN_UP_HEDGE_STYLE, default trigger)"
        ),
    )
    parser.add_argument(
        "--gu-max-cycles",
        type=int,
        default=None,
        metavar="N",
        help=(
            "Green-up: max completed round-trips per ticker (0=unlimited). "
            "Env KALSHI_GREEN_UP_MAX_CYCLES_PER_TICKER"
        ),
    )
    parser.add_argument(
        "--comp-pairs",
        nargs="*",
        metavar="T1:T2",
        help="Arb: complementary pairs, e.g. PRES-DEM:PRES-REP",
    )
    parser.add_argument(
        "--hp-min-yes-ask",
        type=int,
        default=None,
        help="High-prob: minimum YES ask in cents (default 85)",
    )
    parser.add_argument(
        "--hp-max-yes-ask",
        type=int,
        default=None,
        help="High-prob: maximum YES ask in cents (default 97)",
    )
    parser.add_argument(
        "--hp-entry-mode",
        default=None,
        choices=[
            "passive", "cross_spread", "market",
            "limit_at_ask", "limit_at_bid", "limit_at_mid", "limit_offset",
        ],
        help="High-prob: how to price entries (default passive)",
    )
    parser.add_argument(
        "--hp-exit-mode",
        default=None,
        choices=[
            "passive", "cross_spread", "market",
            "limit_at_ask", "limit_at_bid", "limit_at_mid", "limit_offset",
        ],
        help="High-prob: how to price exits (default passive)",
    )
    parser.add_argument(
        "--hp-post-fill",
        default=None,
        choices=["hold", "resting_take_profit", "resting_stop", "tp_and_stop"],
        help="High-prob: behaviour after entry fill",
    )
    parser.add_argument(
        "--hp-stake-cents",
        type=int,
        default=None,
        help="High-prob: stake per entry in cents (default 5000)",
    )
    parser.add_argument(
        "--hp-take-profit-pct",
        type=float,
        default=None,
        help=(
            "High-prob: take-profit as fraction of (entry+vig), e.g. 0.30 for 30%% "
            "(values >1 treated as percent); env KALSHI_HP_TAKE_PROFIT_PCT"
        ),
    )
    parser.add_argument(
        "--hp-take-profit-offset",
        type=int,
        default=None,
        metavar="CENTS",
        help=(
            "High-prob: resting TP at entry + N cents when pct not set "
            "(env KALSHI_HP_TAKE_PROFIT_OFFSET, default 3)"
        ),
    )
    parser.add_argument(
        "--hp-stop-loss",
        type=float,
        default=None,
        help=(
            "High-prob: stop when YES bid falls this fraction below entry "
            "(default 0.12); ignored if --hp-stop-loss-cents is set. "
            "Env KALSHI_HP_STOP_LOSS"
        ),
    )
    parser.add_argument(
        "--hp-stop-loss-cents",
        type=int,
        default=None,
        metavar="CENTS",
        help=(
            "High-prob: stop when YES bid falls N cents below entry "
            "(overrides --hp-stop-loss). Env KALSHI_HP_STOP_LOSS_CENTS"
        ),
    )
    parser.add_argument(
        "--hp-max-spread",
        type=int,
        default=None,
        metavar="CENTS",
        help=(
            "High-prob: skip entry when YES spread exceeds N cents "
            "(env KALSHI_HP_MAX_SPREAD, default 8)"
        ),
    )
    parser.add_argument(
        "--hp-tp-style",
        default=None,
        choices=["fixed", "at_ask"],
        help=(
            "High-prob: resting TP price — fixed (entry-based target) or "
            "at_ask (legacy max with ask). Env KALSHI_HP_TP_STYLE"
        ),
    )
    parser.add_argument(
        "--hp-max-cycles",
        type=int,
        default=None,
        metavar="N",
        help=(
            "High-prob: max completed entry→exit cycles per ticker (0=unlimited). "
            "Env KALSHI_HP_MAX_CYCLES_PER_TICKER"
        ),
    )
    parser.add_argument(
        "--mr-lookback",
        type=int,
        default=None,
        metavar="TICKS",
        help="Mean-rev: rolling mid-price window (env KALSHI_MR_LOOKBACK_TICKS, default 20)",
    )
    parser.add_argument(
        "--mr-min-samples",
        type=int,
        default=None,
        metavar="N",
        help="Mean-rev: minimum ticks before entries (env KALSHI_MR_MIN_SAMPLES, default 10)",
    )
    parser.add_argument(
        "--mr-entry-deviation",
        type=int,
        default=None,
        metavar="CENTS",
        help="Mean-rev: enter when mid deviates this far from mean (default 5)",
    )
    parser.add_argument(
        "--mr-take-profit-offset",
        type=int,
        default=None,
        metavar="CENTS",
        help="Mean-rev: minimum take-profit offset from entry (default 5)",
    )
    parser.add_argument(
        "--mr-stop-loss-cents",
        type=int,
        default=None,
        metavar="CENTS",
        help="Mean-rev: stop if price moves against entry by N cents (default 10)",
    )
    parser.add_argument(
        "--mr-min-volatility",
        type=float,
        default=None,
        metavar="CENTS",
        help="Mean-rev: require rolling std dev >= N cents (default 4)",
    )
    parser.add_argument(
        "--mr-entry-max",
        type=int,
        default=None,
        metavar="CENTS",
        help="Mean-rev long: max YES ask for dip entries (default 45)",
    )
    parser.add_argument(
        "--mr-entry-min",
        type=int,
        default=None,
        metavar="CENTS",
        help="Mean-rev long: min YES ask (default 10)",
    )
    parser.add_argument(
        "--mr-short-min-yes-ask",
        type=int,
        default=None,
        metavar="CENTS",
        help="Mean-rev short: min YES ask to fade spikes (default 55)",
    )
    parser.add_argument(
        "--mr-short-max-yes-ask",
        type=int,
        default=None,
        metavar="CENTS",
        help="Mean-rev short: max YES ask to fade (default 90)",
    )
    parser.add_argument(
        "--mr-stake-cents",
        type=int,
        default=None,
        help="Mean-rev: fixed stake per entry in cents",
    )
    parser.add_argument(
        "--mr-max-spread",
        type=int,
        default=None,
        metavar="CENTS",
        help="Mean-rev: skip entry when spread exceeds N cents",
    )
    parser.add_argument(
        "--mr-trade-direction",
        default=None,
        choices=["long", "short", "both"],
        help="Mean-rev: long dips, short spikes, or both (default both)",
    )
    parser.add_argument(
        "--mr-exit-target",
        default=None,
        choices=["mean", "offset", "max"],
        help="Mean-rev: TP at rolling mean, fixed offset, or max of both",
    )
    parser.add_argument(
        "--mr-entry-mode",
        default=None,
        choices=[
            "passive", "cross_spread", "market",
            "limit_at_ask", "limit_at_bid", "limit_at_mid", "limit_offset",
        ],
        help="Mean-rev: entry order pricing (default passive)",
    )
    parser.add_argument(
        "--mr-exit-mode",
        default=None,
        choices=[
            "passive", "cross_spread", "market",
            "limit_at_ask", "limit_at_bid", "limit_at_mid", "limit_offset",
        ],
        help="Mean-rev: exit order pricing (default passive)",
    )
    parser.add_argument(
        "--mr-post-fill",
        default=None,
        choices=["hold", "resting_take_profit", "resting_stop", "tp_and_stop"],
        help="Mean-rev: post-fill exit behaviour (default tp_and_stop)",
    )
    parser.add_argument(
        "--mr-max-cycles",
        type=int,
        default=None,
        metavar="N",
        help="Mean-rev: max round-trips per ticker (0=unlimited)",
    )
    parser.add_argument(
        "--mr-limit-offset",
        type=int,
        default=None,
        metavar="CENTS",
        help="Mean-rev: limit_offset mode adjustment (env KALSHI_MR_LIMIT_OFFSET)",
    )
    parser.add_argument(
        "--monitor-interval",
        type=float,
        default=None,
        help=(
            "Live terminal table refresh in seconds "
            f"(default {MONITOR_INTERVAL_SECONDS}, 0=off; env KALSHI_MONITOR_INTERVAL)"
        ),
    )
    parser.add_argument(
        "--monitor-no-clear",
        action="store_true",
        help="Append monitor tables instead of clearing the screen each refresh",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help=(
            "Dashboard mode: hide INFO/DEBUG JSON on stderr (still written to log file). "
            "Same as KALSHI_LOG_CONSOLE=false"
        ),
    )
    parser.add_argument(
        "--auto-take-profit",
        action="store_true",
        help=(
            "On PROFIT_TARGET alerts, submit a cross-spread YES sell for bot-owned "
            "contracts (env KALSHI_AUTO_TAKE_PROFIT)"
        ),
    )
    parser.add_argument(
        "--exit-on-settle",
        action="store_true",
        help=(
            "Auto-shutdown when every session ticker is settled/finalized on Kalshi "
            "and no open blotter trades remain on those tickers"
        ),
    )
    parser.add_argument(
        "--exit-when-flat",
        action="store_true",
        help=(
            "Auto-shutdown when session tickers are flat (no orders, no in-flight "
            "entry legs or strategy states) and the market/event window is over "
            "(does not wait for official settlement)"
        ),
    )
    parser.add_argument(
        "--max-runtime-minutes",
        type=float,
        default=None,
        metavar="MIN",
        help=(
            "Graceful shutdown after N minutes (same path as Ctrl+C: cancel "
            "resting orders, do not flatten). 0/omit = run until signal."
        ),
    )

    # Auto-discovery: top N tickers in a category matching filters
    parser.add_argument(
        "--discover",
        action="store_true",
        help=(
            "Discover tickers automatically (category + filters) instead of "
            "KALSHI_TICKERS / --tickers"
        ),
    )
    parser.add_argument(
        "--discover-category",
        type=str,
        default=None,
        help=(
            "Category for discovery, e.g. Sports (default Trending if omitted; "
            "or KALSHI_DISCOVER_CATEGORY)"
        ),
    )
    parser.add_argument(
        "--discover-tag",
        type=str,
        default=None,
        help=(
            "Subcategory tag within category (e.g. Basketball, Tennis). "
            "List tags: python tools/screen.py tags --category Sports"
        ),
    )
    parser.add_argument(
        "--discover-sport",
        type=str,
        default=None,
        help="Sport name (alias for --discover-tag on Sports; env KALSHI_DISCOVER_SPORT)",
    )
    parser.add_argument(
        "--discover-competition",
        type=str,
        default=None,
        help=(
            "League/competition id (e.g. NBA, EPL). "
            "List: python tools/screen.py sports-filters --sport Basketball"
        ),
    )
    parser.add_argument(
        "--discover-scope",
        type=str,
        default=None,
        help="Market scope (e.g. Games, Futures) from sports-filters",
    )
    parser.add_argument(
        "--discover-series",
        type=str,
        default=None,
        help=(
            "Single series ticker — all markets in that series. "
            "List series: python tools/screen.py series --category Sports --tag Basketball"
        ),
    )
    parser.add_argument("--discover-top", type=int, default=None,
                        help="Max tickers to trade (default 10; env KALSHI_DISCOVER_TOP)")
    parser.add_argument(
        "--discover-min-volume",
        type=int,
        default=None,
        help="Minimum 24h contract volume (env KALSHI_DISCOVER_MIN_VOLUME)",
    )
    parser.add_argument(
        "--discover-max-yes-ask",
        type=int,
        default=None,
        metavar="CENTS",
        help="Only markets with YES ask <= CENTS, e.g. 25 for underdog entries",
    )
    parser.add_argument(
        "--discover-min-yes-ask",
        type=int,
        default=None,
        metavar="CENTS",
        help="Only markets with YES ask >= CENTS",
    )
    parser.add_argument(
        "--discover-max-spread",
        type=int,
        default=None,
        metavar="CENTS",
        help="Maximum bid-ask spread in cents",
    )
    parser.add_argument(
        "--discover-activity-hours",
        type=float,
        default=None,
        metavar="HOURS",
        help=(
            "Only markets updated within HOURS (live / recently active; "
            "env KALSHI_DISCOVER_ACTIVITY_HOURS)"
        ),
    )
    parser.add_argument(
        "--discover-full-scan",
        action="store_true",
        help="Scan all open events in category before ranking (slower, fewer misses)",
    )
    parser.add_argument(
        "--discover-only",
        action="store_true",
        help="Run discovery, print selected tickers, and exit (no trading)",
    )
    parser.add_argument(
        "--discover-no-tradeable-filter",
        action="store_true",
        help="Include markets that fail is_tradeable() (wide spread, etc.)",
    )
    parser.add_argument(
        "--discover-preset",
        default=None,
        choices=["none"] + list(STRATEGY_DISCOVERY_PRESETS.keys()),
        help=(
            "Discovery filter preset (high_prob, green_up, kelly, arb). "
            "Default: match --strategy when using --discover. Use 'none' to disable."
        ),
    )
    parser.add_argument(
        "--discover-rank-by",
        default=None,
        choices=["volume", "fee_adjusted_roi", "screener", "activity", "spread"],
        help=(
            "Rank discovered markets by volume, fee-adjusted ROI, screener score, "
            "recent update (activity), or tightest spread"
        ),
    )
    parser.add_argument(
        "--discover-min-fee-roi",
        type=float,
        default=None,
        metavar="PCT",
        help="Minimum fee-adjusted ROI if YES wins (high-prob discovery)",
    )
    parser.add_argument(
        "--discover-max-minutes-to-close",
        type=float,
        default=None,
        metavar="MINUTES",
        help=(
            "Live filter: only markets closing within MINUTES "
            "(env KALSHI_LIVE_MAX_MINUTES_TO_CLOSE)"
        ),
    )
    parser.add_argument(
        "--no-live-only",
        action="store_true",
        help="Disable live-market filters (recent activity + close window + WS freshness)",
    )

    return parser.parse_args(argv)


def _explicit_discover_fields(args: argparse.Namespace) -> frozenset[str]:
    """CLI flags the user set explicitly — do not overwrite with presets."""
    explicit: set[str] = set()
    if args.discover_top is not None:
        explicit.add("top_n")
    if args.discover_min_volume is not None:
        explicit.add("min_volume_24h")
    if args.discover_max_yes_ask is not None:
        explicit.add("max_yes_ask")
    if args.discover_min_yes_ask is not None:
        explicit.add("min_yes_ask")
    if args.discover_max_spread is not None:
        explicit.add("max_spread")
    if args.discover_activity_hours is not None:
        explicit.add("activity_hours")
    if args.discover_full_scan:
        explicit.add("full_scan")
    if args.discover_rank_by is not None:
        explicit.add("rank_by")
    if args.discover_min_fee_roi is not None:
        explicit.add("min_fee_adjusted_roi_pct")
    if args.discover_max_minutes_to_close is not None:
        explicit.add("max_minutes_to_close")
    if args.discover_tag is not None:
        explicit.add("tag")
    if args.discover_sport is not None:
        explicit.add("sport")
    if args.discover_competition is not None:
        explicit.add("competition")
    if args.discover_scope is not None:
        explicit.add("scope")
    if args.discover_series is not None:
        explicit.add("series_ticker")
    return frozenset(explicit)


def _resolve_discover_preset(args: argparse.Namespace) -> str | None:
    if args.discover_preset == "none":
        return None
    if args.discover_preset:
        return args.discover_preset
    if args.discover or criteria_from_env():
        return preset_for_strategy(args.strategy)
    return None


def _discover_criteria_from_args(args: argparse.Namespace) -> TickerCriteria | None:
    """Merge CLI discover flags with KALSHI_DISCOVER_* env defaults."""
    if not args.discover and not criteria_from_env():
        return None

    env = criteria_from_env()
    raw_category = args.discover_category or (env.category if env else None)
    category = resolve_discover_category(raw_category)
    if not (raw_category or "").strip():
        logger.info(
            "Discovery category not set; using default",
            category=DEFAULT_DISCOVER_CATEGORY,
        )

    def _pick(cli_val, env_val, default):
        if cli_val is not None:
            return cli_val
        if env_val is not None:
            return env_val
        return default

    activity = args.discover_activity_hours
    if activity is None and env:
        activity = env.activity_hours

    full_scan = args.discover_full_scan or (env.full_scan if env else False)
    if activity is not None and not args.discover_full_scan:
        full_scan = True
    drilldown = any([
        args.discover_tag,
        args.discover_sport,
        args.discover_competition,
        args.discover_scope,
        args.discover_series,
    ]) or (
        env is not None
        and any([
            env.tag,
            env.sport,
            env.competition,
            env.scope,
            env.series_ticker,
        ])
    )
    if drilldown:
        full_scan = True

    rank_by = args.discover_rank_by or "volume"

    def _pick_str(cli_val, env_val):
        if cli_val is not None:
            return cli_val.strip() or None
        return env_val

    criteria = TickerCriteria(
        category=category,
        top_n=_pick(args.discover_top, env.top_n if env else None, 10),
        min_volume_24h=_pick(
            args.discover_min_volume, env.min_volume_24h if env else None, 0
        ),
        max_yes_ask=args.discover_max_yes_ask if args.discover_max_yes_ask is not None
        else (env.max_yes_ask if env else None),
        min_yes_ask=args.discover_min_yes_ask if args.discover_min_yes_ask is not None
        else (env.min_yes_ask if env else None),
        max_spread=args.discover_max_spread if args.discover_max_spread is not None
        else (env.max_spread if env else None),
        min_fee_adjusted_roi_pct=args.discover_min_fee_roi,
        rank_by=rank_by,
        screener_strategy=args.strategy,
        activity_hours=activity,
        full_scan=full_scan,
        tradeable_only=not args.discover_no_tradeable_filter
        and (env.tradeable_only if env else True),
        live_only=not args.no_live_only and config.LIVE_TRADING_ONLY,
        max_minutes_to_close=args.discover_max_minutes_to_close,
        tag=_pick_str(args.discover_tag, env.tag if env else None),
        sport=_pick_str(args.discover_sport, env.sport if env else None),
        competition=_pick_str(
            args.discover_competition, env.competition if env else None
        ),
        scope=_pick_str(args.discover_scope, env.scope if env else None),
        series_ticker=_pick_str(
            args.discover_series, env.series_ticker if env else None
        ),
    )

    preset_name = _resolve_discover_preset(args)
    if preset_name:
        criteria = apply_preset(
            criteria,
            preset_name,
            skip_fields=_explicit_discover_fields(args),
        )
        logger.info(
            "Discovery preset applied",
            preset=preset_name,
            rank_by=criteria.rank_by,
            min_yes_ask=criteria.min_yes_ask,
            max_yes_ask=criteria.max_yes_ask,
        )

    return criteria


def _log_discovery_empty(
    criteria: TickerCriteria,
    markets: list,
    *,
    discover_only: bool,
) -> None:
    """Explain why discovery selected zero tickers."""
    rejections = summarize_filter_rejections(markets, criteria)
    passed = rejections.pop("passed", 0)
    msg = (
        "Discovery matched no tickers — relax filters, add --discover-full-scan, "
        "or pass --tickers explicitly"
        if not discover_only
        else "Discovery matched no tickers — relax filters or use --discover-full-scan"
    )
    log_kwargs: dict[str, object] = {
        "category": criteria.category,
        "api_pool": len(markets),
        "passed_filters": passed,
        "preset": criteria.preset_name,
        "min_yes_ask": criteria.min_yes_ask,
        "max_yes_ask": criteria.max_yes_ask,
    }
    if rejections:
        log_kwargs["filter_rejections"] = rejections
    if markets and rejections:
        top_reason = max(rejections, key=rejections.get)
        log_kwargs["top_rejection"] = top_reason
    if not markets:
        log_kwargs["hint"] = (
            "API returned zero markets — lower --discover-min-volume, "
            "increase --discover-activity-hours, or add --discover-full-scan"
        )
    elif rejections:
        log_kwargs["hint"] = (
            "Markets were fetched but post-filters removed all of them — "
            "run with --discover-only to inspect filter_rejections, "
            "use tools/screen.py browse, or pass --tickers explicitly"
        )
    logger.error(msg, **log_kwargs)


async def _resolve_tickers(args: argparse.Namespace, instance=None) -> list[str]:
    """
    Explicit --tickers wins; else --discover / KALSHI_DISCOVER; else env list.

    An instance's discover block is the initial scan too. Args-only criteria
    drop fields such as game_only, so the first watchlist was still props.
    """
    if args.tickers:
        return [t.strip() for t in args.tickers.split(",") if t.strip()]

    if not (args.discover or criteria_from_env()):
        return _load_tickers()

    criteria = None
    if (
        instance is not None
        and getattr(instance.universe, "mode", None) in ("discover", "hybrid")
    ):
        from orchestration.instance_adapter import criteria_from_instance

        criteria = criteria_from_instance(instance)
    if criteria is None:
        criteria = _discover_criteria_from_args(args)
    if criteria is None:
        logger.error(
            "Discovery could not build criteria — use --discover "
            f"(category defaults to {DEFAULT_DISCOVER_CATEGORY})"
        )
        sys.exit(1)

    credentials = CredentialManager()
    rate_limiter = RateLimiter()

    # With a refresh loop, an empty or failed first scan is not fatal: the loop
    # scans again, and leftover positions still need their stop managed.
    can_wait = instance is not None and bool(instance.universe.refresh_seconds)

    if args.discover_only:
        tickers, markets = await discover_with_details(
            credentials, rate_limiter, criteria
        )
        print(format_discovery_table(markets, tickers, criteria))
        if not tickers:
            _log_discovery_empty(criteria, markets, discover_only=True)
            sys.exit(1)
        print(f"\n  KALSHI_TICKERS=\"{','.join(tickers)}\"\n")
        sys.exit(0)

    try:
        tickers, markets = await discover_with_details(
            credentials, rate_limiter, criteria
        )
    except Exception as exc:
        if not can_wait:
            raise
        logger.error(f"First discovery scan failed — starting without markets: {exc!r}")
        return []
    from discovery.market_registry import set_markets

    set_markets(markets)
    if not tickers:
        _log_discovery_empty(criteria, markets, discover_only=False)
        if not can_wait:
            sys.exit(1)
    return tickers


# ── Main ──────────────────────────────────────────────────────────────────────

async def _on_alert(alert) -> None:
    """Optional automated response to portfolio alerts."""
    if not _auto_take_profit:
        return
    from risk.alert_actions import handle_auto_take_profit

    if _execution is None or _strategy is None:
        return
    await handle_auto_take_profit(
        alert,
        execution=_execution,
        strategy=_strategy,
        blotter=_blotter,
        ingestor=_ingestor,
        circuit_breaker=_circuit_breaker,
        alert_manager=_alert_manager,
    )


async def main(args: argparse.Namespace | None = None) -> None:
    global _ingestor, _execution, _strategy, _circuit_breaker
    global _store, _blotter, _settlement_watcher
    global _portfolio_monitor, _alert_manager, _session_monitor
    global _max_concurrent_positions, _live_rules, _portfolio_snapshot
    global _auto_take_profit, _instance_id, _universe_manager, _session_tickers
    global _instance_lock, _order_journal

    if args is None:
        args = parse_args()

    instance = None
    if getattr(args, "instance", None):
        from orchestration.strategy_instance import (
            StrategyInstanceError,
            load_strategy_instance,
        )
        from orchestration.instance_adapter import apply_instance_runtime

        try:
            instance = load_strategy_instance(
                args.instance,
                instance_id=getattr(args, "instance_id", None),
            )
        except StrategyInstanceError as exc:
            logger.error(str(exc))
            sys.exit(1)
        if not instance.enabled:
            logger.error("StrategyInstance is disabled", instance_id=instance.id)
            sys.exit(1)
        apply_instance_runtime(instance, args)
        config._print_startup_banner()
        _instance_id = instance.id
        logger.info(
            "StrategyInstance loaded",
            instance_id=instance.id,
            strategy=instance.strategy,
            refresh_seconds=instance.universe.refresh_seconds,
            db_path=config.DB_PATH,
            log_file=config.LOG_FILE,
            max_drawdown_pct=config.MAX_DRAWDOWN_PCT,
            daily_loss_limit_cents=config.DAILY_LOSS_LIMIT_CENTS,
            max_position_cents=config.MAX_POSITION_CENTS,
            max_concurrent_positions=config.MAX_CONCURRENT_POSITIONS,
            risk_scope=getattr(config, "RISK_SCOPE", "account"),
        )

    if args.quiet or not config.LOG_CONSOLE:
        logger.set_console_level(logging.WARNING)

    from discovery.live_market import LiveMarketRules

    _live_rules = LiveMarketRules(
        enabled=not args.no_live_only and config.LIVE_TRADING_ONLY,
        max_minutes_since_update=config.LIVE_MAX_MINUTES_SINCE_UPDATE,
        max_minutes_to_close=config.LIVE_MAX_MINUTES_TO_CLOSE,
        min_minutes_to_close=config.MIN_MINUTES_TO_EXPIRY,
        max_book_stale_minutes=config.LIVE_MAX_BOOK_STALE_MINUTES,
        max_trade_stale_minutes=config.LIVE_MAX_TRADE_STALE_MINUTES,
    )

    _max_concurrent_positions = (
        args.max_concurrent_positions
        if args.max_concurrent_positions is not None
        else config.MAX_CONCURRENT_POSITIONS
    )
    _auto_take_profit = bool(
        getattr(args, "auto_take_profit", False) or config.AUTO_TAKE_PROFIT_ON_ALERT
    )

    tickers = await _resolve_tickers(args, instance)
    waiting_for_markets = (
        not tickers
        and instance is not None
        and instance.universe.mode in ("discover", "hybrid")
        and bool(instance.universe.refresh_seconds)
    )
    if not tickers and not waiting_for_markets:
        logger.error(
            "No tickers configured — set KALSHI_TICKERS, pass --tickers, "
            f"use --discover (defaults to {DEFAULT_DISCOVER_CATEGORY}), "
            "or pass --instance with a discover/static universe"
        )
        sys.exit(1)

    _session_tickers = list(tickers)

    model_probs = _parse_model_probs(
        ",".join(args.model_prob) if args.model_prob else os.getenv("KALSHI_MODEL_PROB")
    )
    comp_pairs = (
        _parse_comp_pairs(",".join(args.comp_pairs))
        if args.comp_pairs
        else _parse_comp_pairs(os.getenv("KALSHI_ARB_PAIRS"))
    )

    # ── Startup validation ────────────────────────────────────────────────────
    if config.ENV == "production" and not config.API_KEY_ID:
        logger.error("KALSHI_API_KEY_ID not set — cannot start in production mode")
        sys.exit(1)

    try:
        _strategy = build_strategy(
            args.strategy,
            tickers,
            model_probs=model_probs,
            entry_max=args.entry_max,
            hedge_trigger=args.hedge_trigger,
            hedge_offset=args.hedge_offset,
            hedge_mode=args.hedge_mode,
            stop_loss=args.stop_loss,
            gu_entry_mode=args.gu_entry_mode,
            gu_exit_mode=args.gu_exit_mode,
            gu_limit_offset=args.gu_limit_offset,
            gu_max_cycles=args.gu_max_cycles,
            gu_max_spread=args.gu_max_spread,
            gu_no_entry_max=args.gu_no_entry_max,
            gu_hedge_style=args.gu_hedge_style,
            comp_pairs=comp_pairs,
            hp_min_yes_ask=args.hp_min_yes_ask,
            hp_max_yes_ask=args.hp_max_yes_ask,
            hp_entry_mode=args.hp_entry_mode,
            hp_post_fill=args.hp_post_fill,
            hp_stake_cents=args.hp_stake_cents,
            hp_take_profit_pct=args.hp_take_profit_pct,
            hp_take_profit_offset=args.hp_take_profit_offset,
            hp_stop_loss=args.hp_stop_loss,
            hp_stop_loss_cents=args.hp_stop_loss_cents,
            hp_max_spread=args.hp_max_spread,
            hp_tp_style=args.hp_tp_style,
            hp_max_cycles=args.hp_max_cycles,
            hp_exit_mode=args.hp_exit_mode,
            mr_lookback=args.mr_lookback,
            mr_min_samples=args.mr_min_samples,
            mr_entry_deviation=args.mr_entry_deviation,
            mr_take_profit_offset=args.mr_take_profit_offset,
            mr_stop_loss_cents=args.mr_stop_loss_cents,
            mr_min_volatility=args.mr_min_volatility,
            mr_entry_max=args.mr_entry_max,
            mr_entry_min=args.mr_entry_min,
            mr_short_min_yes_ask=args.mr_short_min_yes_ask,
            mr_short_max_yes_ask=args.mr_short_max_yes_ask,
            mr_stake_cents=args.mr_stake_cents,
            mr_max_spread=args.mr_max_spread,
            mr_trade_direction=args.mr_trade_direction,
            mr_exit_target=args.mr_exit_target,
            mr_entry_mode=args.mr_entry_mode,
            mr_exit_mode=args.mr_exit_mode,
            mr_post_fill=args.mr_post_fill,
            mr_max_cycles=args.mr_max_cycles,
            mr_limit_offset=args.mr_limit_offset,
        )
    except ValueError as exc:
        logger.error(str(exc))
        sys.exit(1)

    # ── Instantiate all modules ───────────────────────────────────────────────
    credentials      = CredentialManager()
    rate_limiter     = RateLimiter()
    _instance_lock   = acquire_instance_lock(config.DB_PATH)
    if _instance_lock is None:
        logger.error(
            "Another worker is already running on this database — not starting",
            db_path=config.DB_PATH,
        )
        sys.exit(1)
    _store           = MetricsStore(db_path=config.DB_PATH)
    _blotter         = Blotter(db_path=config.DB_PATH)
    _order_journal   = OrderJournal(config.DB_PATH)
    calculator       = MetricsCalculator(_store)
    _circuit_breaker = CircuitBreaker(
        kill_switch=kill_switch, booked_pnl=_blotter.booked_pnl_since
    )
    _execution       = ExecutionManager(credentials, rate_limiter)

    # Clear any kill-switch alert left over from a previous session so a
    # fresh start never looks like it's already tripped.
    try:
        from risk.kill_switch_alert import clear_kill_switch_alert
        clear_kill_switch_alert()
    except Exception as exc:
        logger.error(f"kill_switch_alert cleanup failed: {exc}")

    _settlement_watcher = SettlementWatcher(
        blotter=_blotter,
        credentials=credentials,
        rate_limiter=rate_limiter,
        metrics_store=_store,
        on_settled=_on_market_settled,
    )

    _portfolio_monitor = PortfolioMonitor(
        credentials=credentials,
        rate_limiter=rate_limiter,
    )

    _alert_manager = AlertManager(blotter=_blotter, on_alert=_on_alert)

    _ingestor = MarketIngestor(
        tickers=tickers,
        on_tick=on_tick,
        on_fill=on_fill_received,
        credentials=credentials,
    )

    # ── OS signal handlers ────────────────────────────────────────────────────
    _install_signal_handlers()

    # ── Start services ────────────────────────────────────────────────────────
    await _execution.start()

    import aiohttp
    shared_session = aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=config.ORDER_TIMEOUT_SECONDS)
    )
    _portfolio_monitor._session = shared_session
    _settlement_watcher._session = shared_session

    ingestor_task = None
    settlement_task = None
    alert_task = None
    feed_alert_task = None
    risk_sync_task = None
    book_fallback_task = None
    fill_reconcile_task = None
    monitor_task = None
    session_exit_task = None
    universe_task = None
    runtime_limit_task = None

    try:
        await calibrate_clock_offset(credentials, shared_session)
    except Exception as exc:
        logger.warning(f"Clock calibration skipped: {exc}")

    auth_ok, auth_msg = await verify_portfolio_credentials(
        credentials, rate_limiter, shared_session
    )
    if not auth_ok:
        logger.error(auth_msg)
        print(f"\n[AUTH] {auth_msg}\n")
        await shared_session.close()
        await _execution.stop()
        sys.exit(1)
    logger.info(auth_msg)

    # Bring the blotter up to date before the strategy manages anything from it.
    _restore_active_trades_from_blotter()
    await _recover_orders()
    try:
        await _settlement_watcher.check_now()
    except Exception as exc:
        logger.warning(f"Startup settlement check failed: {exc!r}")
    leftover_tickers = _restore_strategy_positions_from_blotter()
    _restore_active_trades_from_blotter()
    _ingestor.add_tickers(leftover_tickers)
    for leftover in leftover_tickers:
        if leftover not in tickers:
            tickers.append(leftover)
        if leftover not in _session_tickers:
            _session_tickers.append(leftover)

    global _portfolio_snapshot
    try:
        _portfolio_snapshot = await _portfolio_monitor.refresh()
        _drop_unheld_positions(_portfolio_snapshot)
        registry_tickers = list(
            dict.fromkeys(
                tickers + [p.ticker for p in _portfolio_snapshot.positions]
            )
        )
        await _register_markets_for_tickers(
            registry_tickers, credentials, rate_limiter
        )
        _sync_circuit_breaker(_portfolio_snapshot)
    except Exception as exc:
        logger.warning(f"Initial portfolio risk sync failed: {exc}")
        await _register_markets_for_tickers(tickers, credentials, rate_limiter)

    # Background tasks
    settlement_task = asyncio.create_task(
        _keep_running("settlement_watcher", _settlement_watcher.run),
        name="settlement_watcher",
    )
    alert_task = asyncio.create_task(
        _keep_running(
            "alert_manager",
            lambda: _alert_manager.run(
                monitor=_portfolio_monitor,
                interval_seconds=ALERT_INTERVAL_SECONDS,
            ),
        ),
        name="alert_manager",
    )
    risk_sync_task = asyncio.create_task(
        _keep_running(
            "portfolio_risk_sync",
            lambda: _portfolio_risk_sync_loop(config.PORTFOLIO_RISK_SYNC_SECONDS),
        ),
        name="portfolio_risk_sync",
    )
    book_fallback_task = None
    rest_book_client = make_market_client_from_session(
        _portfolio_monitor, credentials, rate_limiter
    )
    if rest_book_client and config.WS_BOOK_REST_FALLBACK_SECONDS > 0:
        book_fallback_task = asyncio.create_task(
            _keep_running(
                "rest_book_fallback",
                lambda: run_rest_book_fallback_loop(
                    ingestor=_ingestor,
                    market_client=rest_book_client,
                    shutdown_event=_shutdown_event,
                ),
            ),
            name="rest_book_fallback",
        )
    if push_alert.enabled():
        feed_alert_task = asyncio.create_task(
            _keep_running("feed_alert", _feed_alert_loop), name="feed_alert"
        )
    fill_reconcile_task = None
    if config.FILL_RECONCILE_SECONDS > 0:
        fill_reconcile_task = asyncio.create_task(
            _keep_running(
                "fill_reconciler",
                lambda: run_fill_reconciliation_loop(
                    fetch_fills=lambda: _portfolio_monitor.fetch_fills(limit=100),
                    on_fill=on_fill_received,
                    known_order_ids=_known_order_ids,
                    shutdown_event=_shutdown_event,
                    interval_seconds=config.FILL_RECONCILE_SECONDS,
                ),
            ),
            name="fill_reconciler",
        )
    ingestor_task = asyncio.create_task(
        _keep_running("market_ingestor", _ingestor.run), name="market_ingestor"
    )

    monitor_task = None
    monitor_interval = (
        args.monitor_interval
        if args.monitor_interval is not None
        else MONITOR_INTERVAL_SECONDS
    )
    if monitor_interval > 0:
        _session_monitor = SessionMonitor(
            tickers=_session_tickers,
            strategy=_strategy,
            ingestor=_ingestor,
            execution=_execution,
            portfolio_monitor=_portfolio_monitor,
            alert_manager=_alert_manager,
            blotter=_blotter,
            calculator=calculator,
            interval_seconds=monitor_interval,
            clear_screen=not args.monitor_no_clear,
        )
        monitor_task = asyncio.create_task(
            _keep_running("session_monitor", _session_monitor.run),
            name="session_monitor",
        )

    if args.exit_on_settle or args.exit_when_flat:
        session_exit_task = asyncio.create_task(
            _session_exit_loop(
                _session_tickers,
                exit_on_settle=bool(args.exit_on_settle),
                exit_when_flat=bool(args.exit_when_flat),
                interval_seconds=config.PORTFOLIO_RISK_SYNC_SECONDS,
            ),
            name="session_exit",
        )

    if (
        instance is not None
        and instance.universe.refresh_seconds
        and instance.universe.refresh_seconds > 0
        and instance.universe.mode in ("discover", "hybrid")
    ):
        from orchestration.instance_adapter import criteria_from_instance
        from orchestration.universe_manager import UniverseManager

        criteria = criteria_from_instance(instance)

        async def _discover_fn(crit):
            return await discover_with_details(credentials, rate_limiter, crit)

        async def _register_fn(new_tickers: list[str]) -> None:
            await _register_markets_for_tickers(
                new_tickers, credentials, rate_limiter
            )

        def _on_watchlist_changed(new_list: list[str]) -> None:
            _session_tickers[:] = list(new_list)

        _universe_manager = UniverseManager(
            instance=instance,
            criteria=criteria,
            strategy=_strategy,
            ingestor=_ingestor,
            watching=list(_session_tickers),
            discover_fn=_discover_fn,
            register_fn=_register_fn,
            blotter=_blotter,
            execution=_execution,
            session_monitor=_session_monitor,
            on_watchlist_changed=_on_watchlist_changed,
        )
        universe_task = asyncio.create_task(
            _keep_running(
                "universe_refresh",
                lambda: _universe_manager.run_loop(_shutdown_event),
            ),
            name="universe_refresh",
        )

    max_runtime = getattr(args, "max_runtime_minutes", None)
    if max_runtime is not None and float(max_runtime) > 0:
        runtime_limit_task = asyncio.create_task(
            _runtime_limit_loop(float(max_runtime)),
            name="runtime_limit",
        )

    startup_kw: dict = dict(
        env=config.ENV,
        strategy=_strategy.name,
        tickers=tickers,
        kelly_divisor=config.KELLY_DIVISOR,
        max_drawdown_pct=config.MAX_DRAWDOWN_PCT,
        fee_taker_rate=config.FEE_TAKER_RATE,
        fee_maker_rate=config.FEE_MAKER_RATE,
        alert_interval_seconds=ALERT_INTERVAL_SECONDS,
        monitor_interval_seconds=monitor_interval,
        ws_book_rest_fallback_seconds=config.WS_BOOK_REST_FALLBACK_SECONDS,
        ws_book_rest_fallback_poll_seconds=config.WS_BOOK_REST_FALLBACK_POLL_SECONDS,
        max_concurrent_positions=_max_concurrent_positions,
        auto_take_profit_on_alert=_auto_take_profit,
        exit_on_settle=bool(args.exit_on_settle),
        exit_when_flat=bool(args.exit_when_flat),
        max_runtime_minutes=getattr(args, "max_runtime_minutes", None),
        live_trading_only=_live_rules.enabled if _live_rules else False,
        live_max_minutes_since_update=_live_rules.max_minutes_since_update if _live_rules else None,
        live_max_minutes_to_close=_live_rules.max_minutes_to_close if _live_rules else None,
    )
    if _instance_id:
        startup_kw["instance_id"] = _instance_id
        if instance is not None:
            startup_kw["universe_refresh_seconds"] = instance.universe.refresh_seconds
    if args.strategy == "green_up":
        from strategy.green_up_strategy import GreenUpStrategy

        if isinstance(_strategy, GreenUpStrategy):
            startup_kw.update(
                entry_max_cents=_strategy._entry_max_price,
                max_spread_cents=_strategy._max_spread_cents,
                hedge_trigger_cents=_strategy._hedge_trigger_price,
                hedge_offset_cents=_strategy._hedge_offset_cents,
                hedge_style=_strategy._hedge_style.value,
                hedge_mode=_strategy._hedge_mode.value,
                stop_loss_cents=_strategy._stop_loss_cents,
                entry_price_mode=_strategy._entry_price_mode.value,
                exit_price_mode=_strategy._exit_price_mode.value,
                max_cycles_per_ticker=_strategy._max_cycles_per_ticker,
                limit_offset_cents=_strategy._limit_offset,
                hedge_trigger_cap_cents=config.HEDGE_TRIGGER_CAP_CENTS,
            )
    logger.info("Kalshi trading bot started", **startup_kw)

    # Startup metrics from calculator
    metrics = calculator.all_metrics()
    logger.info("Startup metrics snapshot", **metrics)

    # Resume open positions from previous session (state restored before WS connect)
    open_pos = _live_inventory_rows()
    if open_pos:
        logger.info(
            f"Resuming with {len(open_pos)} open positions from previous session",
            open_positions=[p["trade_id"] for p in open_pos],
            active_trade_map=dict(_active_trades),
            restored_tickers=leftover_tickers,
        )

    # ── Run until shutdown event ──────────────────────────────────────────────
    try:
        await _shutdown_event.wait()

        # ── Graceful shutdown ─────────────────────────────────────────────────
        open_blotter = _blotter.open_positions_summary()
        logger.shutdown(
            open_blotter_trade_ids=[p["trade_id"] for p in open_blotter],
            open_exchange_orders=list(_execution.open_orders.keys()),
            active_alerts=_alert_manager.active_alert_summary(),
            instance_id=_instance_id,
        )

        # Stop ingestor first (no new ticks)
        await _ingestor.stop()
        if ingestor_task:
            ingestor_task.cancel()
            try:
                await ingestor_task
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception) as exc:
                logger.warning(
                    "Ingestor task ended during shutdown",
                    error=str(exc),
                )

        # Stop session monitor
        if _session_monitor:
            _session_monitor.stop()
        if monitor_task:
            monitor_task.cancel()
            try:
                await monitor_task
            except asyncio.CancelledError:
                pass

        # Stop alert manager, portfolio risk sync, REST book fallback, and reconciler
        for task in (
            alert_task,
            feed_alert_task,
            risk_sync_task,
            book_fallback_task,
            fill_reconcile_task,
            session_exit_task,
            universe_task,
            runtime_limit_task,
        ):
            if task:
                task.cancel()
        for task in (
            alert_task,
            feed_alert_task,
            risk_sync_task,
            book_fallback_task,
            fill_reconcile_task,
            session_exit_task,
            universe_task,
            runtime_limit_task,
        ):
            if task:
                try:
                    await task
                except asyncio.CancelledError:
                    pass

        # Stop settlement watcher
        await _settlement_watcher.stop()
        if settlement_task:
            settlement_task.cancel()
            try:
                await settlement_task
            except asyncio.CancelledError:
                pass

        # Final settlement check — catch any resolutions that occurred during shutdown
        logger.info("Running final settlement check...")
        async with aiohttp.ClientSession() as final_sess:
            _settlement_watcher._session = final_sess
            settled_now = await _settlement_watcher.check_now()
            if settled_now:
                logger.info(
                    f"Final settlement check resolved {len(settled_now)} position(s)",
                    settled=[r.ticker for r in settled_now],
                )

        # Session summary from blotter
        closed  = _blotter.query_trades(status="closed",  days=1)
        settled = _blotter.query_trades(status="settled", days=1)
        stopped = _blotter.query_trades(status="stopped", days=1)
        session_pnl = sum((t.net_pnl_cents or 0) for t in closed + settled + stopped)

        final_metrics = calculator.all_metrics()
        logger.info("Final session metrics", **final_metrics)
        logger.info(
            "Session complete",
            trades_closed=len(closed),
            trades_settled=len(settled),
            trades_stopped=len(stopped),
            session_net_pnl_usd=round(session_pnl / 100, 2),
        )
        logger.info("Shutdown complete")
    finally:
        if _execution:
            try:
                await _execution.stop()
            except Exception as exc:
                logger.warning("ExecutionManager stop failed during cleanup", error=str(exc))
        if shared_session and not shared_session.closed:
            await shared_session.close()
        _portfolio_monitor._session = None
        _settlement_watcher._session = None


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    asyncio.run(main(parse_args()))
