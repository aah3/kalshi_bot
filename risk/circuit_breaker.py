"""
risk/circuit_breaker.py

Hard risk guardrails that sit between the strategy engine and execution.

Three independent checks — ANY breach triggers the kill switch:
    1. Real-time drawdown:     rolling peak-to-trough > MAX_DRAWDOWN_PCT
                               (always whole-account)
    2. Daily / session loss:   P&L < -DAILY_LOSS_LIMIT_CENTS
                               (RISK_SCOPE=sleeve → blotter-owned tickers only)
    3. Sector concentration:   any single sector > MAX_SECTOR_CONCENTRATION of portfolio
    4. Position count:         open positions >= MAX_OPEN_POSITIONS
    5. Single position size:   proposed trade > MAX_POSITION_CENTS

When tripped, the circuit breaker:
    - Sets self.is_tripped = True
    - Emits a RISK_BREACH log entry
    - Calls the registered kill_switch coroutine (cancels resting entries)
    - Rejects entries until manually reset (or process restart). Hedges, stops
      and take-profits still pass, so open positions stay managed.
"""

import asyncio
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Coroutine

import config
from logging_.structured_logger import logger
from risk.trading_day import trading_day_start
from strategy.base_strategy import Signal

try:
    from trading.portfolio_monitor import PortfolioSnapshot
except ImportError:
    PortfolioSnapshot = Any  # type: ignore[misc, assignment]


KillSwitchCallback = Callable[[], Coroutine[Any, Any, None]]


@dataclass
class Position:
    ticker:          str
    sector:          str
    size_cents:      int
    entry_price:     int
    current_price:   int
    side:            str   # "yes" | "no"
    unrealised_pnl:  int = 0   # cents

    def mark_to_market(self, market_price: int) -> None:
        """Update current price and recalculate unrealised P&L."""
        self.current_price = market_price
        if self.side == "yes":
            self.unrealised_pnl = (market_price - self.entry_price) * (self.size_cents // self.entry_price)
        else:
            self.unrealised_pnl = (self.entry_price - market_price) * (self.size_cents // (100 - self.entry_price))


class CircuitBreaker:
    """
    Risk guardrail layer. All signals must pass through `approve(signal)`
    before reaching the execution manager.
    """

    def __init__(
        self,
        kill_switch: KillSwitchCallback,
        booked_pnl: Callable[[datetime], int] | None = None,
    ) -> None:
        """
        ``booked_pnl(since)`` returns the P&L the blotter booked since a time.
        It survives a restart, which the in-memory counter does not.
        """
        self._kill_switch      = kill_switch
        self._booked_pnl       = booked_pnl
        self._kill_task: asyncio.Task | None = None
        self.is_tripped        = False
        self.portfolio_halt    = False   # tripped by the supervisor, not by us

        # P&L tracking
        self._peak_equity      = 0           # highest total portfolio value seen (cents)
        self._realised_pnl     = 0           # cumulative P&L this session
        self._daily_pnl        = 0           # resets at start of each trading day
        self._booked_today     = 0           # blotter's loss today (0 if a gain)
        # As of the last sync, to match the marks: a position sold since then is
        # still marked, so adding its booked loss would count it twice.
        self._booked_at_sync   = 0
        self._day_start        = trading_day_start()
        self._session_start_equity: int | None = None  # set on first portfolio sync
        self._last_portfolio_equity: int | None = None  # from last sync_from_portfolio
        # Sleeve session-loss: blotter-owned tickers only. Whole-account marks
        # (operator politics / leftovers) must not trip the $5 micro-pilot.
        self._owned_tickers: frozenset[str] | None = None
        self._sleeve_start_unrl: int | None = None
        self._sleeve_session_pnl: int | None = None

        # Position state
        self._positions: dict[str, Position] = {}   # ticker -> Position

        # Sector exposure tracking
        self._sector_exposure: dict[str, int] = defaultdict(int)  # sector -> total cents

    # ── Public interface ─────────────────────────────────────────────────────

    def approve(self, signal: Signal) -> bool:
        """
        Gate the signal through all risk checks.

        Returns True if the signal is safe to send to the execution manager.
        Returns False (and may trip the breaker) if any limit is breached.
        Limits stop new entries only: blocking an exit would add risk.
        """
        phase = (signal.meta or {}).get("phase", "entry")
        is_entry = phase in ("entry", "leg_1")
        if self.is_tripped and is_entry:
            logger.warning("Circuit breaker is tripped — rejecting signal", ticker=signal.ticker)
            return False

        # Check 1: single position size hard cap
        if signal.size_cents > config.MAX_POSITION_CENTS:
            logger.warning(
                "Signal exceeds MAX_POSITION_CENTS — capping size",
                ticker=signal.ticker,
                proposed=signal.size_cents,
                cap=config.MAX_POSITION_CENTS,
            )
            signal.size_cents = config.MAX_POSITION_CENTS  # clamp rather than reject

        # Check 2: max open positions
        if is_entry and len(self._positions) >= config.MAX_OPEN_POSITIONS:
            logger.warning("MAX_OPEN_POSITIONS reached — rejecting signal", ticker=signal.ticker)
            return False

        # Check 3: sector concentration (entries only; hedges/stops always pass)
        if is_entry:
            sector = self._resolve_signal_sector(signal)
            portfolio_total = self._total_exposure()
            if portfolio_total > 0:
                new_sector_exp = self._sector_exposure.get(sector, 0) + signal.size_cents
                new_total = portfolio_total + signal.size_cents
                concentration = new_sector_exp / new_total
                if concentration > config.MAX_SECTOR_CONCENTRATION:
                    logger.warning(
                        "Sector concentration limit breached — rejecting signal",
                        ticker=signal.ticker,
                        sector=sector,
                        concentration=round(concentration, 3),
                        limit=config.MAX_SECTOR_CONCENTRATION,
                    )
                    return False

        # Check 4: drawdown (evaluated separately, always)
        self._check_drawdown()

        return not (self.is_tripped and is_entry)

    def record_fill(self, fill: dict[str, Any]) -> None:
        """Update position state when a fill arrives from the exchange."""
        ticker     = fill.get("ticker", "")
        if not ticker:
            return
        side       = fill.get("side", "yes")
        price      = int(fill.get("price") or 0)
        contracts  = int(fill.get("contracts") or fill.get("count") or 0)
        size_cents = int(fill.get("size_cents") or 0)
        if size_cents <= 0 and contracts > 0 and price > 0:
            size_cents = contracts * price
        sector     = fill.get("sector", "unknown")

        existing = self._positions.get(ticker)
        if existing:
            existing.size_cents += size_cents
            existing.current_price = price or existing.current_price
            self._sector_exposure[sector] += size_cents
            return

        self._positions[ticker] = Position(
            ticker=ticker,
            sector=sector,
            size_cents=size_cents,
            entry_price=price or 1,
            current_price=price or 1,
            side=side,
        )
        self._sector_exposure[sector] += size_cents

    def set_owned_tickers(self, tickers: set[str] | frozenset[str] | None) -> None:
        """Restrict sleeve session-loss to these blotter/strategy tickers."""
        if tickers is None:
            self._owned_tickers = None
            return
        self._owned_tickers = frozenset(str(t) for t in tickers if t)

    def sync_from_portfolio(self, snapshot: "PortfolioSnapshot") -> None:
        """
        Reconcile breaker state from an exchange-backed portfolio snapshot.

        Used by the background risk sync loop so drawdown and daily loss limits
        reflect real account equity, not fill-only approximations.

        When ``config.RISK_SCOPE == "sleeve"``, session/daily loss uses only
        blotter-owned tickers (set via ``set_owned_tickers``). Peak-to-trough
        drawdown stays whole-account as a catastrophe ceiling.
        """
        from discovery.market_registry import get_market

        scoped = self._scoped_snapshot_positions(snapshot)
        old_tickers = set(self._positions)
        new_tickers = {p.ticker for p in scoped}

        for ticker in old_tickers - new_tickers:
            pos = self._positions[ticker]
            self.record_close(ticker, pos.current_price or pos.entry_price)

        self._positions.clear()
        self._sector_exposure.clear()

        for p in scoped:
            market = get_market(p.ticker)
            sector = market.category if market else "unknown"
            mark = p.mark_price or p.avg_entry_price
            self._positions[p.ticker] = Position(
                ticker=p.ticker,
                sector=sector,
                size_cents=p.cost_basis,
                entry_price=p.avg_entry_price or 1,
                current_price=mark,
                side=p.side,
                unrealised_pnl=p.unrealised_pnl,
            )
            self._sector_exposure[sector] += p.cost_basis

        equity = snapshot.portfolio_value_cents
        if self._session_start_equity is None:
            # Adopt the monitor's session baseline so the breaker's session-loss
            # metric (equity - _session_start_equity) is identical to the
            # snapshot's session_total_pnl_cents shown on the live monitor /
            # dashboard. Falls back to current equity when the snapshot carries
            # no session figure (e.g. unit tests build bare snapshots).
            session_total = getattr(snapshot, "session_total_pnl_cents", 0)
            self._session_start_equity = equity - session_total

        self._last_portfolio_equity = equity
        self._refresh_daily_pnl()
        self._booked_at_sync = self._booked_today
        self._refresh_sleeve_session_pnl(scoped)
        self._check_drawdown()

    def record_close(self, ticker: str, exit_price: int) -> None:
        """Record a position being closed and update P&L."""
        pos = self._positions.pop(ticker, None)
        if not pos:
            return

        self._sector_exposure[pos.sector] = max(
            0, self._sector_exposure[pos.sector] - pos.size_cents
        )
        # Simplified P&L: price diff * notional units
        if pos.side == "yes":
            pnl = (exit_price - pos.entry_price) * (pos.size_cents // max(pos.entry_price, 1))
        else:
            pnl = (pos.entry_price - exit_price) * (pos.size_cents // max(100 - pos.entry_price, 1))

        self._roll_day()   # roll the day first so this close is kept
        self._realised_pnl += pnl
        self._daily_pnl    += pnl
        self._check_drawdown()   # evaluate daily loss limit after every close

    def mark_to_market(self, ticker: str, current_price: int) -> None:
        """Update unrealised P&L for an open position."""
        pos = self._positions.get(ticker)
        if pos:
            pos.mark_to_market(current_price)
        self._check_drawdown()

    def halt_for_portfolio(self, reason: str) -> None:
        """Trip because the supervisor stopped buying across all workers."""
        if not self.is_tripped:
            self.portfolio_halt = True
            self._trip("portfolio halt", detail=reason)

    def reset(self) -> None:
        """Manually reset the circuit breaker after investigating a breach."""
        logger.warning("Circuit breaker manually reset")
        self.is_tripped = False
        self.portfolio_halt = False

    def set_owned_tickers(self, tickers: set[str] | frozenset[str] | None) -> None:
        """Restrict sleeve session-loss to these blotter/strategy tickers."""
        if tickers is None:
            self._owned_tickers = None
            return
        self._owned_tickers = frozenset(str(t) for t in tickers if t)

    # ── Private ──────────────────────────────────────────────────────────────

    @staticmethod
    def _resolve_signal_sector(signal: Signal) -> str:
        """
        Resolve sector/category for concentration checks.

        Prefer market registry (same source as sync_from_portfolio), then
        signal meta — avoids labelling every new entry as ``unknown`` when
        ``--tickers`` is used without ``--discover``.
        """
        from discovery.market_registry import get_market

        market = get_market(signal.ticker)
        if market and market.category:
            return market.category
        meta = signal.meta or {}
        return meta.get("sector") or meta.get("category") or "unknown"

    def _total_exposure(self) -> int:
        return sum(p.size_cents for p in self._positions.values())

    def _total_equity(self) -> int:
        """Approximate total portfolio value (cost basis + unrealised P&L)."""
        return self._total_exposure() + sum(
            p.unrealised_pnl for p in self._positions.values()
        )

    @staticmethod
    def _risk_scope() -> str:
        scope = str(getattr(config, "RISK_SCOPE", "account") or "account").strip().lower()
        return scope if scope in ("sleeve", "account") else "account"

    def _scoped_snapshot_positions(self, snapshot: "PortfolioSnapshot") -> list:
        """Positions that count for sleeve risk (all of them in account scope)."""
        positions = list(snapshot.positions)
        if self._risk_scope() != "sleeve":
            return positions
        owned = self._owned_tickers if self._owned_tickers is not None else frozenset()
        return [p for p in positions if p.ticker in owned]

    def _refresh_sleeve_session_pnl(self, scoped_positions: list) -> None:
        sleeve_unrl = sum(int(getattr(p, "unrealised_pnl", 0) or 0) for p in scoped_positions)
        if self._sleeve_start_unrl is None:
            self._sleeve_start_unrl = sleeve_unrl
        self._sleeve_session_pnl = (
            sleeve_unrl - self._sleeve_start_unrl
        ) + min(self._daily_pnl, self._booked_at_sync)

    def _session_pnl(self, account_equity: int) -> int | None:
        if self._risk_scope() == "sleeve":
            if self._sleeve_start_unrl is None:
                return None
            sleeve_unrl = sum(int(p.unrealised_pnl or 0) for p in self._positions.values())
            self._sleeve_session_pnl = (
                sleeve_unrl - self._sleeve_start_unrl
            ) + min(self._daily_pnl, self._booked_at_sync)
            return self._sleeve_session_pnl
        if self._session_start_equity is None:
            return None
        return account_equity - self._session_start_equity

    def _check_drawdown(self) -> None:
        self._refresh_daily_pnl()   # sleeve session P&L below includes _daily_pnl
        equity = (
            self._last_portfolio_equity
            if self._last_portfolio_equity is not None
            else self._total_equity()
        )
        if equity > self._peak_equity:
            self._peak_equity = equity

        # Peak-to-trough is always whole-account (catastrophe ceiling).
        if self._peak_equity > 0:
            drawdown = (self._peak_equity - equity) / self._peak_equity
            if drawdown > config.MAX_DRAWDOWN_PCT:
                self._trip(
                    reason="max drawdown exceeded",
                    drawdown=round(drawdown, 4),
                    peak_equity=self._peak_equity,
                    current_equity=equity,
                    risk_scope="account",
                )
                return

        session_pnl = self._session_pnl(equity)
        if session_pnl is not None and session_pnl < -config.DAILY_LOSS_LIMIT_CENTS:
            self._trip(
                reason="session loss limit exceeded",
                session_pnl=session_pnl,
                limit=-config.DAILY_LOSS_LIMIT_CENTS,
                risk_scope=self._risk_scope(),
            )
            return

        daily_pnl = min(self._daily_pnl, self._booked_today)
        if daily_pnl < -config.DAILY_LOSS_LIMIT_CENTS:
            self._trip(
                reason="daily loss limit exceeded",
                daily_pnl=daily_pnl,
                limit=-config.DAILY_LOSS_LIMIT_CENTS,
                risk_scope=self._risk_scope(),
            )

    def _trip(self, reason: str, **fields) -> None:
        if self.is_tripped:
            return
        self.is_tripped = True
        logger.risk_breach(reason, **fields)
        # Keep a reference: asyncio may drop a task nobody holds.
        self._kill_task = asyncio.create_task(self._kill_switch())

    def _refresh_daily_pnl(self) -> None:
        """
        Roll the day and read the blotter's P&L for it.

        Limits use the worse of the two counts: ours is an estimate from marks
        and starts at 0 after a restart; the blotter has real fills and fees
        but can lag a settlement.
        """
        self._roll_day()
        if self._booked_pnl is None:
            return
        try:
            booked = self._booked_pnl(self._day_start)
        except Exception as exc:
            logger.error(f"Could not read booked P&L — using own count: {exc!r}")
            return
        self._booked_today = min(booked, 0)

    def _roll_day(self) -> None:
        """Reset daily P&L counter if we've crossed into a new trading day."""
        today = trading_day_start()
        if today > self._day_start:
            self._daily_pnl = 0
            self._booked_today = 0
            self._booked_at_sync = 0
            self._day_start = today
