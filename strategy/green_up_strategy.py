"""
strategy/green_up_strategy.py

"Green Up" — Back High, Lay Low in-play hedging strategy.

────────────────────────────────────────────────────────────────────────────────
CORE FORMULA REFERENCE
────────────────────────────────────────────────────────────────────────────────

All hedge math is derived from two canonical formulas:

  ① FULL GREEN (equal profit regardless of outcome)
  ─────────────────────────────────────────────────
      Hedge Stake = Potential Return / New Odds

      Where:
          Potential Return = Initial Stake × Entry Odds
          New Odds         = decimal odds of the opposing side at hedge time

      Example (from spec):
          Initial Stake    = $100  at  5.00 odds
          Potential Return = $100 × 5.00 = $500
          New (fav) Odds   = 2.50
          Hedge Stake      = $500 / 2.50 = $200

          If underdog wins:  $500 - $100 - $200 = $200 profit
          If favorite wins:  $200 × 2.50 - $100 - $200 = $200 profit  ✓ equal

  ② FREE BET / STAKE BACK (no-lose, leave upside on entry leg)
  ──────────────────────────────────────────────────────────────
      Hedge Stake = Initial Stake / (New Odds - 1)

      Example (from spec):
          Initial Stake = $100,  New Odds = 2.50
          Hedge Stake   = $100 / (2.50 - 1) = $100 / 1.50 = $66.67

          If favorite wins:  $66.67 × 2.50 - $100 - $66.67 ≈ $0  (break even)
          If underdog wins:  $500   - $100 - $66.67         = $333.33 profit  ✓

────────────────────────────────────────────────────────────────────────────────
KALSHI TRANSLATION
────────────────────────────────────────────────────────────────────────────────

Kalshi uses CENTS (1–99) as prices rather than decimal odds.
Conversion:  decimal_odds = 100 / price_cents

  Entry:  Buy YES at price P_entry cents   →  odds_entry = 100 / P_entry
  Hedge:  Buy NO  at price P_hedge cents   →  odds_hedge = 100 / P_hedge
          (NO price = 100 - YES_bid at hedge time)

  ① Full green in cents:
      potential_return_cents = entry_cents × (100 / P_entry)
      hedge_cents            = potential_return_cents / (100 / P_hedge)
                             = potential_return_cents × P_hedge / 100
      locked_profit_cents    = potential_return_cents - entry_cents - hedge_cents

  ② Free bet / stake-back in cents:
      odds_hedge_net         = (100 / P_hedge) - 1   i.e. (100 - P_hedge) / P_hedge
      hedge_cents            = entry_cents / odds_hedge_net
                             = entry_cents × P_hedge / (100 - P_hedge)
      profit_if_entry_wins   = potential_return_cents - entry_cents - hedge_cents

────────────────────────────────────────────────────────────────────────────────
STATE MACHINE
────────────────────────────────────────────────────────────────────────────────

    WATCHING ──► ENTERED ──► HEDGING ──► HEDGED   (profit locked)
                    │
                    └──────► STOPPING ──► STOPPED  (loss capped)

────────────────────────────────────────────────────────────────────────────────
USAGE
────────────────────────────────────────────────────────────────────────────────

    from strategy.green_up_strategy import GreenUpStrategy, HedgeMode

    strat = GreenUpStrategy(
        entry_max_price=25,         # back YES only when price <= 25c (4.00 odds)
        hedge_trigger_price=68,     # green up when YES bid reaches 68c
        hedge_mode=HedgeMode.FULL_GREEN,
        stop_loss_cents=10,         # stop when YES bid falls 10c below entry (~10c loss/contract)
    )

    strat.add_watch_ticker("PRES-2024-DEM")

    # In the main on_tick callback:
    signal = strat.evaluate(tick)

    # In the main on_fill callback:
    strat.on_fill(fill_dict)
"""

import threading
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

import config
from discovery.game_close import is_game_ticker
from logging_.structured_logger import logger
from strategy.base_strategy import BaseStrategy, Side, Signal
from strategy.execution_price import (
    EntryPriceMode,
    execution_meta,
    resolve_no_buy,
    resolve_yes_buy,
    resolve_yes_sell_exit,
)
from strategy.price_targets import (
    hedge_trigger_price,
    parse_hedge_offset_cents,
    stop_loss_trigger_price,
)


# ── Module-level tunables ────────────────────────────────────────────────────

DEFAULT_ENTRY_MAX_PRICE: int | None    = 25   # None = no cap; optional underdog filter
DEFAULT_HEDGE_TRIGGER_PRICE: int      = 68    # cents; YES bid must reach this to hedge
DEFAULT_STOP_LOSS_CENTS: int           = 10    # max loss per contract before stop (cents)
DEFAULT_MAX_SPREAD_CENTS: int          = 8     # skip entry when spread exceeds this
DEFAULT_PARTIAL_HEDGE_FRACTION: float = 0.50  # PARTIAL mode: hedge 50% of full-green size
# Consecutive cancel/replace failures against a resting stop before we treat the
# order as gone (already filled or cancelled on the venue) and stop spinning.
MAX_STOP_CANCEL_FAILURES: int          = 3
# After a rejected GTC stop submit, wait before re-arming. Immediate retry is
# the TIE 747 / BSU ~6k ``post only cross`` storm (Soak 4 T-0038, Soak 6).
STOP_SUBMIT_RETRY_BASE_SECONDS: float  = 2.0
STOP_SUBMIT_RETRY_MAX_SECONDS: float   = 16.0
# Throttle repeated time-gate suppression logs (one line per ticker per interval).
STOP_GATE_LOG_INTERVAL_S: float       = 60.0
# Escalate protective stop to IOC market when bid is at or below this (cents).
MIN_BID_FLOOR_ESCALATE: int            = 1

# Wait before resending a hedge that was rejected or found no seller.
HEDGE_RETRY_SECONDS: float = 1.0


def resolve_entry_max_price(
    entry_max: int | None,
    *,
    no_entry_max: bool = False,
    env_value: str | None = None,
    default: int | None = DEFAULT_ENTRY_MAX_PRICE,
) -> int | None:
    """
    Resolve optional entry max YES ask (cents).

    ``None`` disables the cap. ``no_entry_max`` or env ``0``/``none``/``off`` also
    disable it.
    """
    if no_entry_max:
        return None
    if entry_max is not None:
        return entry_max
    if env_value is not None:
        stripped = env_value.strip().lower()
        if stripped in ("", "0", "none", "off"):
            return None
        return int(env_value)
    return default


def parse_stop_loss_cents(
    value: float | int | str | None,
    *,
    default: int = DEFAULT_STOP_LOSS_CENTS,
) -> int:
    """
    Parse --stop-loss / KALSHI_GREEN_UP_STOP_LOSS as cents per contract.

    Values in (0, 1) are treated as legacy fractions (e.g. 0.40 → 10c at a
    25c reference entry) and emit a deprecation warning.
    """
    if value is None:
        return default
    v = float(value)
    if 0 < v < 1:
        cents = max(1, min(98, int(round(v * 25))))
        logger.warning(
            "GreenUp: stop-loss fraction is deprecated; use cents per contract "
            "(e.g. --stop-loss 10 instead of 0.40)",
            legacy_fraction=v,
            interpreted_cents=cents,
        )
        return cents
    cents = int(round(v))
    if cents < 1:
        raise ValueError(f"stop-loss must be at least 1 cent, got {value!r}")
    return min(98, cents)


# ── Supporting enums ─────────────────────────────────────────────────────────

class HedgeMode(str, Enum):
    FULL_GREEN = "full_green"  # equal profit on both outcomes  [formula 1]
    STAKE_BACK = "stake_back"  # break-even hedge, keep YES upside  [formula 2]
    PARTIAL    = "partial"     # fraction of full-green, residual upside on YES


class HedgeStyle(str, Enum):
    """When to submit the buy-NO hedge leg."""

    TRIGGER = "trigger"  # wait for YES bid >= hedge trigger, then buy NO (default)
    RESTING = "resting"  # GTC buy NO at trigger price immediately after entry fill


def parse_hedge_style(value: str | None, *, default: HedgeStyle = HedgeStyle.TRIGGER) -> HedgeStyle:
    if value is None:
        return default
    key = value.strip().lower()
    for style in HedgeStyle:
        if style.value == key:
            return style
    raise ValueError(
        f"Unknown hedge style {value!r}. Choose: {', '.join(s.value for s in HedgeStyle)}"
    )


class PositionState(str, Enum):
    SCANNING = "scanning"   # registered ticker, no entry order yet
    WATCHING = "watching"   # entry order sent, awaiting fill
    ENTERED  = "entered"    # YES bought, waiting for hedge trigger or stop
    HEDGING  = "hedging"    # hedge order sent, awaiting fill confirmation
    HEDGED   = "hedged"     # both legs filled — profit locked
    STOPPING = "stopping"   # stop-loss order sent
    STOPPED  = "stopped"    # stop-loss filled — loss capped
    CLOSED   = "closed"     # market resolved


# ── Position dataclass ────────────────────────────────────────────────────────

@dataclass
class GreenUpPosition:
    """
    Full lifecycle record for one green-up trade.

    Created when an entry signal is generated; updated on every fill.
    """

    ticker: str
    state:  PositionState = PositionState.SCANNING
    cycles_completed: int = 0   # finished entry→hedge/stop round-trips on this ticker

    # Entry leg
    entry_price_cents: int  = 0   # YES price paid (cents, 1-99)
    entry_stake_cents: int  = 0   # dollars staked on YES leg (in cents)
    entry_contracts:   int  = 0   # YES contracts held after entry fill
    entry_order_id:    str  = ""

    # Resting stop-loss order (GTC sell YES)
    stop_order_id:     str  = ""
    stop_limit_price:  int  = 0
    stop_cancel_failures: int = 0   # consecutive cancel/replace failures on the stop
    # Set when an IOC/market flatten is *emitted*, not when the exchange ACKs it.
    # Latch-at-register (PR #7) lost WS bursts: 9 sell-YES market IOC in ~20ms (T-0024).
    stop_is_ioc:       bool = False
    # Any stop submit (GTC or IOC) claimed at emit. GTC without this latch
    # re-fired every WS tick while STOPPING with no order_id (TIE/BSU storm).
    stop_submit_latched: bool = False
    stop_retry_at:     float = 0.0   # monotonic; GTC reject backoff
    stop_submit_failures: int = 0
    stop_order_ids: set[str] = field(default_factory=set)  # every stop sent

    # Hedge leg
    hedge_price_cents: int  = 0   # NO price paid (cents, 1-99)
    hedge_stake_cents: int  = 0   # dollars staked on NO leg (in cents)
    hedge_order_id:    str  = ""
    hedge_limit_price: int  = 0   # resting GTC buy-NO limit (cents)
    hedge_retry_at:    float = 0.0   # monotonic; set when an IOC hedge found no seller

    # Risk tracking
    hedge_trigger_price:     int  = 0   # YES bid at/above this fires hedge
    stop_loss_trigger_price: int  = 0   # YES bid below this fires stop
    locked_profit_cents:     int  = 0   # guaranteed P&L after hedge fills

    # Timestamps
    entered_at: float = field(default_factory=time.monotonic)
    hedged_at:  float = 0.0
    stop_armed_at: float = 0.0   # monotonic; set when bid first breaches stop level

    # ── Derived helpers ───────────────────────────────────────────────────────

    @property
    def entry_decimal_odds(self) -> float:
        """e.g. 25c entry -> 100/25 = 4.00 decimal odds."""
        return 100.0 / self.entry_price_cents if self.entry_price_cents > 0 else 0.0

    @property
    def potential_return_cents(self) -> int:
        """
        What the YES leg pays if it wins.
        = entry_stake x entry_decimal_odds  (in cents)
        """
        if self.entry_price_cents <= 0:
            return 0
        return int(self.entry_stake_cents * (100.0 / self.entry_price_cents))

    @property
    def time_in_trade_s(self) -> float:
        return time.monotonic() - self.entered_at

    # ── Formula 1: FULL GREEN ─────────────────────────────────────────────────

    def compute_full_green(self, no_price_cents: int) -> tuple[int, int]:
        """
        Equal-profit hedge using:

            Hedge Stake = Potential Return / New Odds

        where:
            Potential Return = entry_stake x entry_odds  (already in potential_return_cents)
            New Odds         = 100 / no_price_cents

        Returns:
            (hedge_stake_cents, locked_profit_cents)

        Spec verification (mapped to cents):
            entry_stake  = 10_000c ($100),  entry_price = 20c  -> odds 5.00
            potential    = 10_000 x 5.00 = 50_000c ($500)
            no_price     = 40c            -> odds 2.50
            hedge_stake  = 50_000 / 2.50 = 20_000c ($200)         [formula 1]
            locked_profit = 50_000 - 10_000 - 20_000 = 20_000c ($200) OK
        """
        if no_price_cents <= 0 or self.entry_price_cents <= 0:
            return 0, 0

        new_decimal_odds  = 100.0 / no_price_cents
        potential         = self.potential_return_cents              # cents
        hedge_stake_cents = int(potential / new_decimal_odds)        # formula 1
        locked_profit     = potential - self.entry_stake_cents - hedge_stake_cents

        return hedge_stake_cents, locked_profit

    # ── Formula 2: STAKE BACK / FREE BET ─────────────────────────────────────

    def compute_stake_back(self, no_price_cents: int) -> tuple[int, int]:
        """
        Break-even hedge using:

            Hedge Stake = Initial Stake / (New Odds - 1)

        Outcome:
            If NO wins  -> hedge pays back exactly the initial stake -> net $0
            If YES wins -> full YES payout minus initial stake minus tiny hedge

        Returns:
            (hedge_stake_cents, profit_if_yes_wins_cents)

        Spec verification (mapped to cents):
            entry_stake = 10_000c ($100),  no_price = 40c -> odds 2.50
            odds_net    = 2.50 - 1 = 1.50
            hedge_stake = 10_000 / 1.50 = 6_667c ($66.67)          [formula 2]
            if YES wins: 50_000 - 10_000 - 6_667 = 33_333c ($333.33) OK
            if NO  wins: 6_667 x 2.50 - 10_000 - 6_667 ~ 0          OK
        """
        if no_price_cents <= 0 or self.entry_price_cents <= 0:
            return 0, 0

        new_decimal_odds  = 100.0 / no_price_cents
        odds_net          = new_decimal_odds - 1.0                   # (New Odds - 1)
        if odds_net <= 0:
            return 0, 0

        hedge_stake_cents  = int(self.entry_stake_cents / odds_net)  # formula 2
        profit_if_yes_wins = (
            self.potential_return_cents
            - self.entry_stake_cents
            - hedge_stake_cents
        )

        return hedge_stake_cents, profit_if_yes_wins

    # ── PARTIAL ───────────────────────────────────────────────────────────────

    def compute_partial(self, no_price_cents: int, fraction: float) -> tuple[int, int]:
        """
        Hedge a fraction of the full-green stake.

        fraction=0.5 -> half formula-1 stake, leaving half the YES upside exposed.

        Returns:
            (hedge_stake_cents, guaranteed_floor_cents)
        """
        full_hedge, full_profit = self.compute_full_green(no_price_cents)
        partial_hedge = int(full_hedge * fraction)
        floor_cents   = (
            int(full_profit * fraction)
            - int(self.entry_stake_cents * (1.0 - fraction))
        )
        return partial_hedge, floor_cents


# ── Strategy class ────────────────────────────────────────────────────────────

class GreenUpStrategy(BaseStrategy):
    """
    In-play green-up strategy: back an underdog cheaply, hedge when odds shift.

    Entry:  YES when spread and optional entry_max pass; hedge at entry + offset
            or absolute hedge_trigger_price
    Stop:   YES bid  <= stop_loss_trigger   (market moving against us).
            A blank bid with ask still at/below the trigger (dying book, e.g.
            PIT T-0034) also fires a latched market IOC; a blank book on both
            sides is left to settlement.
    """

    def __init__(
        self,
        entry_max_price:        int | None = DEFAULT_ENTRY_MAX_PRICE,
        hedge_trigger_price:    int       = DEFAULT_HEDGE_TRIGGER_PRICE,
        hedge_offset_cents:     int | None = None,
        hedge_mode:             HedgeMode = HedgeMode.FULL_GREEN,
        stop_loss_cents:        int       = DEFAULT_STOP_LOSS_CENTS,
        max_spread_cents:       int       = DEFAULT_MAX_SPREAD_CENTS,
        hedge_style:            HedgeStyle = HedgeStyle.TRIGGER,
        partial_hedge_fraction: float     = DEFAULT_PARTIAL_HEDGE_FRACTION,
        entry_price_mode:       EntryPriceMode = EntryPriceMode.PASSIVE,
        exit_price_mode:        EntryPriceMode = EntryPriceMode.PASSIVE,
        limit_offset_cents:     int       = 0,
        max_cycles_per_ticker:  int       = 0,
    ) -> None:
        """
        Args:
            entry_max_price:        Optional max YES ask (cents). None = no cap; use
                                    with relative hedge for fully dynamic entries.
            hedge_trigger_price:    Green up when YES bid >= this (cents) in absolute
                                    mode. Ignored when hedge_offset_cents is set.
            hedge_offset_cents:     Relative mode: hedge when YES bid >= entry + N
                                    cents (computed per fill). None = absolute mode.
            hedge_mode:             Which formula to apply:
                                      FULL_GREEN  equal profit both outcomes [1]
                                      STAKE_BACK  free-bet, keep YES upside  [2]
                                      PARTIAL     fraction of formula-1
            stop_loss_cents:        Stop when YES bid falls this many cents below
                                    entry (max loss per contract ≈ this value).
                                    10 = stop if bid drops 10c below entry price.
            max_spread_cents:       Skip entry when YES spread exceeds this (cents).
            hedge_style:            ``trigger`` waits for YES bid >= hedge level;
                                    ``resting`` posts GTC buy-NO at trigger right
                                    after entry fill.
            partial_hedge_fraction: For PARTIAL mode only — fraction of full-green
                                    stake to place (0.0 to 1.0).
            entry_price_mode:       How to price entry (buy YES): market, limit_at_ask,
                                    limit_at_bid, etc.
            exit_price_mode:        How to price hedge/stop (buy NO).
            limit_offset_cents:     For limit_offset mode on entry/exit legs.
            max_cycles_per_ticker:  Max completed round-trips per ticker (0 = unlimited).
        """
        self._entry_max_price        = entry_max_price
        self._hedge_trigger_price    = hedge_trigger_price
        self._hedge_offset_cents     = hedge_offset_cents
        self._hedge_mode             = hedge_mode
        self._stop_loss_cents        = stop_loss_cents
        self._max_spread_cents       = max_spread_cents
        self._hedge_style            = hedge_style
        self._partial_hedge_fraction = partial_hedge_fraction
        self._entry_price_mode       = entry_price_mode
        self._exit_price_mode        = exit_price_mode
        self._limit_offset           = limit_offset_cents
        self._max_cycles_per_ticker  = max(0, int(max_cycles_per_ticker))

        # ticker -> GreenUpPosition
        self._positions: dict[str, GreenUpPosition] = {}
        self._stop_gate_log_at: dict[str, float] = {}
        self._stop_ioc_lock = threading.Lock()

    @property
    def uses_relative_hedge(self) -> bool:
        return self._hedge_offset_cents is not None

    def hedge_trigger_for_entry(self, entry_price_cents: int) -> int:
        """Expected YES bid level that fires the hedge for a given entry price."""
        if self._hedge_offset_cents is not None:
            return hedge_trigger_price(entry_price_cents, self._hedge_offset_cents)
        return self._hedge_trigger_price

    # ── BaseStrategy interface ────────────────────────────────────────────────

    @property
    def name(self) -> str:
        return f"green_up_{self._hedge_mode.value}_{self._entry_price_mode.value}"

    def evaluate(self, tick: dict[str, Any]) -> Signal | None:
        """
        Called on every market tick.

        Priority order (highest first):
            1. Stop-loss check on active (ENTERED) positions
            2. Hedge trigger on active (ENTERED) positions
            3. New entry opportunity (WATCHING / no position)
        """
        from strategy.book_normalize import normalize_tick_sides

        ticker   = tick.get("ticker", "")
        best_bid = tick.get("best_bid")
        best_ask = tick.get("best_ask")
        if not ticker:
            return None

        pos = self._positions.get(ticker)
        entry_path = (
            pos is None
            or pos.state in (PositionState.SCANNING, PositionState.WATCHING)
            or pos.state in (PositionState.HEDGED, PositionState.STOPPED)
        )
        if entry_path:
            # New entries still need a two-sided book.
            if best_bid is None or best_ask is None:
                return None
            work_tick = tick
        else:
            # Live position: allow one-sided books. Missing ask is filled in
            # normalize_tick_sides (hedge on a favourite). Missing bid is the
            # PIT dying-book case — pass through so stop-loss can evaluate.
            if best_bid is None and best_ask is None:
                return None
            if best_bid is None:
                work_tick = tick
            else:
                work_tick = normalize_tick_sides(tick)
                if work_tick is None:
                    return None

        if pos and pos.state in (PositionState.HEDGED, PositionState.STOPPED):
            if self._try_begin_new_cycle(pos):
                return self._check_entry(ticker, work_tick)
            return None

        if pos and pos.state == PositionState.HEDGING:
            if self._hedge_style == HedgeStyle.RESTING:
                stop_sig = self._check_stop_loss(pos, work_tick)
                if stop_sig:
                    return stop_sig
            return None

        if pos and pos.state == PositionState.STOPPING:
            if not pos.stop_order_id:
                if pos.stop_is_ioc or pos.stop_submit_latched:
                    # Stop already emitted; submit/register has not finished.
                    # Re-firing GTC here stacked TIE 747 / BSU ~6k post-only
                    # rejects (and T-0024's 9 market IOC on a WS burst).
                    return None
                best_bid = work_tick.get("best_bid")
                if (
                    best_bid is not None
                    and pos.stop_loss_trigger_price
                    and best_bid > pos.stop_loss_trigger_price
                ):
                    pos.state = PositionState.ENTERED
                    pos.stop_armed_at = 0.0
                    pos.stop_retry_at = 0.0
                    return None
                stop_sig = self._check_stop_loss(pos, work_tick)
                if stop_sig:
                    return stop_sig
                return None
            return self._manage_resting_stop(pos, work_tick)

        if pos and pos.state == PositionState.ENTERED:
            stop_sig = self._check_stop_loss(pos, work_tick)
            if stop_sig:
                return stop_sig

            if self._hedge_style == HedgeStyle.RESTING:
                resting_sig = self._emit_resting_hedge(pos, work_tick)
                if resting_sig:
                    return resting_sig
            else:
                hedge_sig = self._check_hedge_trigger(pos, work_tick)
                if hedge_sig:
                    return hedge_sig

        if pos is None or pos.state == PositionState.SCANNING:
            return self._check_entry(ticker, work_tick)

        if pos.state == PositionState.WATCHING:
            return None

        return None

    def on_fill(self, fill: dict[str, Any]) -> None:
        """
        Advance the position state machine when a fill is confirmed.
        Call this from main.py's FILL_RECEIVED handler.
        """
        ticker   = fill.get("ticker", "")
        side     = fill.get("side", "")
        price    = fill.get("price", 0)
        size_c   = fill.get("size_cents", 0)
        order_id = fill.get("order_id", "")

        pos = self._positions.get(ticker)
        if pos is None:
            return

        # Entry fill
        if pos.state == PositionState.WATCHING and side == Side.YES.value:
            contracts = int(fill.get("contracts") or 0)
            if contracts <= 0 and price > 0:
                contracts = max(1, size_c // price)
            pos.entry_price_cents        = price
            pos.entry_stake_cents        = size_c
            pos.entry_contracts          = contracts
            pos.entry_order_id           = order_id
            pos.hedge_trigger_price      = self.hedge_trigger_for_entry(price)
            pos.stop_loss_trigger_price  = stop_loss_trigger_price(
                price, self._stop_loss_cents
            )
            pos.entered_at               = time.monotonic()
            pos.state                    = PositionState.ENTERED

            logger.info(
                "GreenUp: entry filled",
                ticker=ticker,
                entry_price_cents=price,
                entry_decimal_odds=round(pos.entry_decimal_odds, 3),
                entry_stake_cents=size_c,
                potential_return_cents=pos.potential_return_cents,
                potential_return_usd=round(pos.potential_return_cents / 100, 2),
                hedge_trigger_price=pos.hedge_trigger_price,
                hedge_offset_cents=self._hedge_offset_cents,
                stop_loss_cents=self._stop_loss_cents,
                stop_loss_trigger_price=pos.stop_loss_trigger_price,
                strategy=self.name,
            )
            return

        # The entry order filled in more than one piece: hold all of them.
        if (
            order_id
            and order_id == pos.entry_order_id
            and side == Side.YES.value
            and pos.state in (
                PositionState.ENTERED, PositionState.HEDGING, PositionState.STOPPING,
            )
        ):
            added = int(fill.get("contracts") or 0)
            pos.entry_contracts = self._entry_contracts(pos) + added
            pos.entry_stake_cents += added * price
            pos.entry_price_cents = round(pos.entry_stake_cents / pos.entry_contracts)
            pos.hedge_trigger_price = self.hedge_trigger_for_entry(pos.entry_price_cents)
            pos.stop_loss_trigger_price = stop_loss_trigger_price(
                pos.entry_price_cents, self._stop_loss_cents
            )
            return

        # Stop-loss fill (sell YES). Kalshi sell-YES @ P ≡ buy-NO @ (100-P), so
        # the fill may arrive as side=no. Match the resting stop by order id
        # even if state rolled back to ENTERED — otherwise a buy-NO stop fill
        # is booked as a hedge and leftover NO accumulates (T-0015, T-0021).
        is_stop_order = bool(
            order_id
            and (order_id == pos.stop_order_id or order_id in pos.stop_order_ids)
            and pos.state in (
                PositionState.ENTERED, PositionState.HEDGING, PositionState.STOPPING,
            )
        )
        if is_stop_order or pos.state == PositionState.STOPPING:
            if (
                not is_stop_order
                and pos.stop_order_id
                and order_id
                and order_id != pos.stop_order_id
            ):
                return

            contracts = int(fill.get("contracts") or 0)
            if contracts <= 0:
                return

            try:
                exit_yes = int(fill.get("yes_price") or 0)
            except (TypeError, ValueError):
                exit_yes = 0
            if exit_yes <= 0:
                raw_px = int(price or 0)
                if side == Side.NO.value and 0 < raw_px < 100:
                    exit_yes = 100 - raw_px
                else:
                    exit_yes = raw_px
            proceeds = (
                contracts * exit_yes
                if exit_yes > 0
                else int(fill.get("size_cents") or size_c or 0)
            )

            held = self._entry_contracts(pos)
            if contracts < held:
                # Stay in STOPPING. A resting stop keeps working for the rest;
                # an IOC one is resent once its retry timer runs out.
                pos.entry_contracts   = held - contracts
                pos.entry_stake_cents = pos.entry_contracts * pos.entry_price_cents
                logger.warning(
                    "GreenUp: stop-loss partly filled — still managing the rest",
                    ticker=ticker,
                    stop_fill_price=exit_yes,
                    contracts_sold=contracts,
                    contracts_left=pos.entry_contracts,
                    strategy=self.name,
                )
                return

            pos.state             = PositionState.STOPPED
            pos.cycles_completed += 1
            pos.stop_order_id     = ""
            pos.stop_limit_price  = 0
            pos.stop_cancel_failures = 0
            pos.stop_armed_at     = 0.0
            pos.stop_is_ioc       = False

            net_loss_cents = pos.entry_stake_cents - proceeds

            logger.warning(
                "GreenUp: stop-loss filled — loss capped",
                ticker=ticker,
                entry_price_cents=pos.entry_price_cents,
                stop_fill_price=exit_yes,
                entry_stake_cents=pos.entry_stake_cents,
                stop_proceeds_cents=proceeds,
                net_loss_cents=net_loss_cents,
                net_loss_usd=round(net_loss_cents / 100, 2),
                time_in_trade_s=round(pos.time_in_trade_s, 1),
                strategy=self.name,
            )
            return

        # Hedge fill (FULL_GREEN / STAKE_BACK / PARTIAL)
        if pos.state in (PositionState.HEDGING, PositionState.ENTERED) \
                and side == Side.NO.value:
            pos.hedge_price_cents = price
            pos.hedge_stake_cents = size_c
            pos.hedge_order_id    = order_id
            pos.hedged_at         = time.monotonic()
            pos.state             = PositionState.HEDGED
            pos.cycles_completed += 1

            # Actual locked profit from the real fill prices
            locked = pos.potential_return_cents - pos.entry_stake_cents - size_c
            pos.locked_profit_cents = locked

            logger.info(
                "GreenUp: hedge filled — position greened up",
                ticker=ticker,
                entry_price_cents=pos.entry_price_cents,
                entry_decimal_odds=round(pos.entry_decimal_odds, 3),
                hedge_price_cents=price,
                hedge_decimal_odds=round(100.0 / price, 3) if price > 0 else 0,
                entry_stake_cents=pos.entry_stake_cents,
                hedge_stake_cents=size_c,
                total_staked_cents=pos.entry_stake_cents + size_c,
                locked_profit_cents=locked,
                locked_profit_usd=round(locked / 100, 2),
                time_in_trade_s=round(pos.time_in_trade_s, 1),
                strategy=self.name,
            )

    def _try_begin_new_cycle(self, pos: GreenUpPosition) -> bool:
        """
        After HEDGED/STOPPED, allow another entry on this ticker if under the cycle cap.
        Resets position fields but keeps cycles_completed.

        GAME stop latch: after STOPPED on a ``*GAME-*`` ticker, never start
        another cycle on that market (T-0015→T-0016…T-0020 1–2c re-entry).
        HEDGED GAME cycles are unchanged. Non-GAME STOPPED still recycles.
        """
        if pos.state == PositionState.STOPPED and is_game_ticker(pos.ticker):
            pos.state = PositionState.CLOSED
            logger.info(
                "GreenUp: GAME stop latch — no further entries",
                ticker=pos.ticker,
                cycles_completed=pos.cycles_completed,
                strategy=self.name,
            )
            return False

        if (
            self._max_cycles_per_ticker > 0
            and pos.cycles_completed >= self._max_cycles_per_ticker
        ):
            if pos.state != PositionState.CLOSED:
                pos.state = PositionState.CLOSED
                logger.info(
                    "GreenUp: max cycles reached — no further entries",
                    ticker=pos.ticker,
                    cycles_completed=pos.cycles_completed,
                    max_cycles=self._max_cycles_per_ticker,
                    strategy=self.name,
                )
            return False

        completed = pos.cycles_completed
        self._positions[pos.ticker] = GreenUpPosition(
            ticker=pos.ticker,
            cycles_completed=completed,
        )
        logger.info(
            "GreenUp: starting new cycle",
            ticker=pos.ticker,
            cycles_completed=completed,
            max_cycles=self._max_cycles_per_ticker or "unlimited",
            strategy=self.name,
        )
        return True

    def add_watch_ticker(self, ticker: str) -> None:
        """Register a ticker to monitor for entry conditions."""
        if ticker not in self._positions:
            self._positions[ticker] = GreenUpPosition(ticker=ticker)
            logger.info("GreenUp: watching ticker", ticker=ticker, strategy=self.name)

    def restore_open_position(
        self,
        ticker: str,
        *,
        entry_price_cents: int,
        entry_stake_cents: int,
        entry_contracts: int,
        hedged: bool = False,
        hedge_price_cents: int = 0,
        hedge_stake_cents: int = 0,
    ) -> GreenUpPosition:
        """Rehydrate a blotter leftover so it occupies the concurrent slot.

        Open leftovers become ENTERED (hedge/stop can fire). Hedged leftovers
        become HEDGED and stay protected until settlement.
        """
        existing = self._positions.get(ticker)
        if existing is not None and existing.state not in (
            PositionState.SCANNING,
            PositionState.CLOSED,
            PositionState.STOPPED,
        ):
            return existing

        pos = GreenUpPosition(ticker=ticker)
        pos.entry_price_cents = int(entry_price_cents)
        pos.entry_stake_cents = int(entry_stake_cents)
        pos.entry_contracts = int(entry_contracts)
        pos.hedge_trigger_price = self.hedge_trigger_for_entry(pos.entry_price_cents)
        pos.stop_loss_trigger_price = stop_loss_trigger_price(
            pos.entry_price_cents, self._stop_loss_cents
        )
        if hedged:
            pos.hedge_price_cents = int(hedge_price_cents)
            pos.hedge_stake_cents = int(hedge_stake_cents)
            pos.state = PositionState.HEDGED
            pos.cycles_completed = max(1, pos.cycles_completed)
        else:
            pos.state = PositionState.ENTERED
        self._positions[ticker] = pos
        logger.info(
            "GreenUp: restored open position from blotter",
            ticker=ticker,
            state=pos.state.value,
            entry_price_cents=pos.entry_price_cents,
            entry_stake_cents=pos.entry_stake_cents,
            entry_contracts=pos.entry_contracts,
            hedge_trigger_price=pos.hedge_trigger_price,
            stop_loss_trigger_price=pos.stop_loss_trigger_price,
            strategy=self.name,
        )
        return pos

    def remove_watch_ticker(self, ticker: str) -> bool:
        """
        Drop a flat watch entry (SCANNING / STOPPED / CLOSED only).

        Returns True if removed. Refuses to drop in-flight or hedged states.
        """
        pos = self._positions.get(ticker)
        if pos is None:
            return False
        if pos.state not in (
            PositionState.SCANNING,
            PositionState.STOPPED,
            PositionState.CLOSED,
        ):
            logger.warning(
                "GreenUp: refuse remove_watch_ticker — not flat",
                ticker=ticker,
                state=pos.state.value,
                strategy=self.name,
            )
            return False
        del self._positions[ticker]
        logger.info("GreenUp: stopped watching ticker", ticker=ticker, strategy=self.name)
        return True

    def get_position(self, ticker: str) -> GreenUpPosition | None:
        return self._positions.get(ticker)

    def _stop_loss_time_allowed(self, ticker: str) -> tuple[bool, str]:
        """Return whether the stop-loss time gate permits submitting an exit.

        GAME tickers are allowed even when Kalshi settlement ``close_time`` is
        hours away — see ``check_stop_loss_allowed``.
        """
        from discovery.market_registry import get_market
        from risk.entry_gates import check_stop_loss_allowed

        return check_stop_loss_allowed(
            get_market(ticker),
            config.STOP_LOSS_CLOSE_WINDOW_MINUTES,
        )

    def _log_stop_gate_suppressed(self, ticker: str, reason: str) -> None:
        """Log time-gate suppression at WARNING so --quiet sessions see it."""
        now = time.monotonic()
        last = self._stop_gate_log_at.get(ticker)
        if last is not None and now - last < STOP_GATE_LOG_INTERVAL_S:
            return
        self._stop_gate_log_at[ticker] = now
        logger.warning(
            "GreenUp: stop-loss suppressed — time remaining",
            ticker=ticker,
            reason=reason,
            threshold_minutes=config.STOP_LOSS_CLOSE_WINDOW_MINUTES,
            strategy=self.name,
        )

    def _should_escalate_stop(self, pos: GreenUpPosition, best_bid: int | None) -> bool:
        """Escalate to IOC market when bid is at the floor or stop is stale."""
        if best_bid is not None and best_bid <= MIN_BID_FLOOR_ESCALATE:
            return True
        if pos.stop_armed_at <= 0:
            return False
        escalate_after = config.STOP_LOSS_ESCALATE_SECONDS
        if escalate_after <= 0:
            return True
        return (time.monotonic() - pos.stop_armed_at) >= escalate_after

    @staticmethod
    def _exit_is_ioc(order_type: str, tif: str) -> bool:
        t = str(tif or "").lower()
        return order_type == "market" or t in ("ioc", "immediate_or_cancel")

    def _try_latch_stop_submit(self, pos: GreenUpPosition, *, ioc: bool) -> bool:
        """Claim the single in-flight stop submit. False if already claimed.

        Must run at signal *emit* time. ``register_stop_order`` is too late:
        ``on_tick`` awaits submit, and other WS tasks evaluate in that gap.

        For IOC, also sets ``stop_is_ioc`` and resets ``stop_armed_at`` so the
        unfilled-IOC retry clock starts at emit, not at the original GTC arm.
        """
        with self._stop_ioc_lock:
            if pos.stop_submit_latched or pos.stop_is_ioc:
                return False
            pos.stop_submit_latched = True
            if ioc:
                pos.stop_is_ioc = True
                pos.stop_armed_at = time.monotonic()
            return True

    def _try_latch_ioc_stop(self, pos: GreenUpPosition) -> bool:
        """Claim the single in-flight IOC flatten. False if already claimed."""
        return self._try_latch_stop_submit(pos, ioc=True)

    def _resolve_stop_exit_mode(
        self, pos: GreenUpPosition, best_bid: int | None
    ) -> EntryPriceMode:
        if self._should_escalate_stop(pos, best_bid):
            return EntryPriceMode.MARKET
        return self._stop_sell_mode()

    def register_stop_order(
        self,
        ticker: str,
        order_id: str,
        limit_price: int,
        *,
        ioc: bool = False,
    ) -> None:
        """Track a resting GTC or in-flight IOC stop sell after the exchange accepts it."""
        pos = self._positions.get(ticker)
        if pos:
            pos.stop_order_ids.add(order_id)
        if pos and pos.state == PositionState.STOPPING:
            pos.stop_order_id        = order_id
            pos.stop_limit_price     = limit_price
            pos.stop_cancel_failures = 0   # fresh order accepted — clear failures
            pos.stop_is_ioc          = ioc
            pos.stop_submit_latched  = False  # on book; reprice may emit again
            pos.stop_submit_failures = 0
            pos.stop_retry_at        = 0.0

    def rollback_stop(self, ticker: str) -> None:
        """
        Allow stop-loss to retry after a failed submit or cancel.

        If a resting stop is already on the book (the reprice path), keep the
        position in STOPPING and retain ``stop_order_id`` so the next tick
        retries the cancel/replace against the *same* order rather than stacking
        a duplicate sell. Only revert to ENTERED when no stop order was ever
        registered (a first-fire failure), so ``_check_stop_loss`` can re-arm.

        Repeated cancel failures against the same resting stop almost always
        mean the order is already gone (filled or cancelled on the venue);
        retrying forever spins thousands of dead cancels. After
        ``MAX_STOP_CANCEL_FAILURES`` consecutive failures, drop the stale id and
        revert to ENTERED so the stop can re-arm cleanly (or REST fill
        reconciliation can finalise STOPPED).
        """
        pos = self._positions.get(ticker)
        if pos is None or pos.state != PositionState.STOPPING:
            return
        was_ioc = pos.stop_is_ioc
        pos.stop_submit_latched = False
        if pos.stop_order_id:
            pos.stop_cancel_failures += 1
            if pos.stop_cancel_failures < MAX_STOP_CANCEL_FAILURES:
                return
            logger.warning(
                "GreenUp: stop cancel kept failing — treating resting stop as gone",
                ticker=ticker,
                stop_order_id=pos.stop_order_id,
                consecutive_failures=pos.stop_cancel_failures,
                strategy=self.name,
            )
            pos.stop_order_id = ""
            pos.stop_is_ioc   = False
        elif not was_ioc:
            pos.stop_submit_failures += 1
            delay = min(
                STOP_SUBMIT_RETRY_MAX_SECONDS,
                STOP_SUBMIT_RETRY_BASE_SECONDS
                * (2 ** max(pos.stop_submit_failures - 1, 0)),
            )
            pos.stop_retry_at = time.monotonic() + delay
            logger.warning(
                "GreenUp: stop submit rejected — backing off before re-arm",
                ticker=ticker,
                retry_in_s=round(delay, 1),
                consecutive_failures=pos.stop_submit_failures,
                strategy=self.name,
            )
        pos.state                = PositionState.ENTERED
        pos.stop_limit_price     = 0
        pos.stop_cancel_failures = 0
        pos.stop_armed_at        = 0.0
        pos.stop_is_ioc          = False
        pos.stop_submit_latched  = False

    def register_hedge_order(
        self, ticker: str, order_id: str, limit_price: int
    ) -> None:
        """Track a resting GTC hedge buy after the exchange accepts it."""
        pos = self._positions.get(ticker)
        if pos and pos.state == PositionState.HEDGING:
            pos.hedge_order_id    = order_id
            pos.hedge_limit_price = limit_price

    def rollback_hedge(self, ticker: str) -> None:
        """Allow resting/trigger hedge to retry after a failed submit."""
        pos = self._positions.get(ticker)
        if pos and pos.state == PositionState.HEDGING:
            pos.state             = PositionState.ENTERED
            pos.hedge_order_id    = ""
            pos.hedge_limit_price = 0
            pos.hedge_retry_at    = time.monotonic() + HEDGE_RETRY_SECONDS

    def summary(self) -> list[dict]:
        """Serialisable snapshot of all tracked positions."""
        return [
            {
                "ticker":               ticker,
                "state":                pos.state.value,
                "entry_price_cents":    pos.entry_price_cents,
                "entry_decimal_odds":   round(pos.entry_decimal_odds, 3),
                "entry_stake_cents":    pos.entry_stake_cents,
                "potential_return_c":   pos.potential_return_cents,
                "hedge_price_cents":    pos.hedge_price_cents,
                "hedge_stake_cents":    pos.hedge_stake_cents,
                "locked_profit_cents":  pos.locked_profit_cents,
                "locked_profit_usd":    round(pos.locked_profit_cents / 100, 2),
                "hedge_trigger_price":  pos.hedge_trigger_price,
                "stop_trigger_price":   pos.stop_loss_trigger_price,
                "time_in_trade_s":      round(pos.time_in_trade_s, 1),
                "cycles_completed":   pos.cycles_completed,
            }
            for ticker, pos in self._positions.items()
        ]

    # ── Private: entry ────────────────────────────────────────────────────────

    def _check_entry(self, ticker: str, tick: dict[str, Any]) -> Signal | None:
        """
        Enter a YES position when book quality and optional entry cap pass.

        Sizing: fractional Kelly using the expected hedge trigger (absolute or
        entry + offset) as implied fair value.
        """
        best_bid = tick.get("best_bid")
        best_ask = tick.get("best_ask")
        spread   = tick.get("spread")
        if spread is None and best_bid is not None and best_ask is not None:
            spread = best_ask - best_bid
        if spread is None:
            spread = 99

        if spread > self._max_spread_cents:
            return None

        if best_ask is None:
            return None

        if self._entry_max_price is not None and best_ask > self._entry_max_price:
            return None

        limit_price, order_type, tif = resolve_yes_buy(
            self._entry_price_mode,
            tick.get("best_bid", best_ask),
            best_ask,
            self._limit_offset,
        )

        trigger_price = self.hedge_trigger_for_entry(limit_price)
        from strategy.price_targets import hedge_trigger_cap_cents

        cap = hedge_trigger_cap_cents()
        if self._hedge_offset_cents is not None:
            if limit_price + self._hedge_offset_cents > cap:
                return None
        elif trigger_price <= limit_price:
            return None

        implied_fair  = trigger_price / 100.0
        market_price  = best_ask / 100.0
        edge          = implied_fair - market_price

        if edge <= 0:
            return None

        # Fractional Kelly
        b          = (1.0 - market_price) / market_price
        q          = 1.0 - implied_fair
        kelly_full = max((implied_fair * b - q) / b, 0.0)
        kelly_frac = kelly_full / config.KELLY_DIVISOR
        size_cents = min(
            int(kelly_frac * config.MAX_POSITION_CENTS),
            config.MAX_POSITION_CENTS,
        )
        if size_cents < 1:
            return None

        # Kalshi fills whole contracts; the execution layer rounds the stake to
        # contracts = max(size_cents // limit_price, 1). Mirror that here so the
        # logged preview (hedge size, locked profit) and the registered stake
        # match what actually fills — a sub-contract Kelly stake floors to one
        # contract. Reject if a single contract would exceed the position cap.
        contracts  = max(size_cents // limit_price, 1)
        size_cents = contracts * limit_price
        if size_cents > config.MAX_POSITION_CENTS:
            return None

        vig_proxy   = max(spread / 2.0, 0.5) / 100.0
        edge_to_vig = edge / vig_proxy

        # Preview the expected hedge at the trigger price
        preview_pos = GreenUpPosition(
            ticker=ticker,
            entry_price_cents=limit_price,
            entry_stake_cents=size_cents,
        )
        no_at_trigger = 100 - trigger_price
        if self._hedge_mode == HedgeMode.FULL_GREEN:
            p_hedge, p_profit = preview_pos.compute_full_green(no_at_trigger)
        elif self._hedge_mode == HedgeMode.STAKE_BACK:
            p_hedge, p_profit = preview_pos.compute_stake_back(no_at_trigger)
        else:
            p_hedge, p_profit = preview_pos.compute_partial(
                no_at_trigger, self._partial_hedge_fraction
            )

        if p_profit <= 0:
            return None

        # Register in WATCHING state -> advances to ENTERED on fill
        self._positions[ticker] = GreenUpPosition(
            ticker=ticker,
            entry_stake_cents=size_cents,
            entry_contracts=contracts,
            state=PositionState.WATCHING,
        )

        logger.signal_generated(
            ticker=ticker,
            side=Side.YES.value,
            size_cents=size_cents,
            limit_price=limit_price,
            edge=round(edge, 5),
            edge_to_vig=round(edge_to_vig, 4),
            phase="entry",
            entry_price_mode=self._entry_price_mode.value,
            order_type=order_type,
            entry_decimal_odds=round(100.0 / limit_price, 3),
            hedge_trigger_price=trigger_price,
            hedge_offset_cents=self._hedge_offset_cents,
            preview_hedge_cents=p_hedge,
            preview_locked_profit_cents=p_profit,
            preview_locked_profit_usd=round(p_profit / 100, 2),
            strategy=self.name,
        )

        return Signal(
            ticker=ticker,
            side=Side.YES,
            size_cents=size_cents,
            limit_price=limit_price,
            edge=round(edge, 5),
            edge_to_vig=round(edge_to_vig, 4),
            confidence=implied_fair,
            strategy=self.name,
            meta={
                **execution_meta(
                    order_type=order_type,
                    time_in_force=tif,
                    price_mode=self._entry_price_mode.value,
                    phase="entry",
                ),
                "hedge_mode":                   self._hedge_mode.value,
                "entry_price_cents":            limit_price,
                "entry_decimal_odds":           round(100.0 / limit_price, 3),
                "hedge_trigger_price":          trigger_price,
                "hedge_offset_cents":           self._hedge_offset_cents,
                "stop_loss_cents":              self._stop_loss_cents,
                "kelly_full":                   round(kelly_full, 4),
                "kelly_divisor":                config.KELLY_DIVISOR,
                # Preview of what the hedge will look like
                "preview_no_price":             no_at_trigger,
                "preview_no_decimal_odds":      round(100.0 / no_at_trigger, 3) if no_at_trigger > 0 else 0,
                "preview_hedge_cents":          p_hedge,
                "preview_hedge_usd":            round(p_hedge / 100, 2),
                "preview_locked_profit_cents":  p_profit,
                "preview_locked_profit_usd":    round(p_profit / 100, 2),
            },
        )

    # ── Private: hedge ────────────────────────────────────────────────────────

    def _resting_no_limit_price(self, pos: GreenUpPosition) -> int:
        """
        GTC buy-NO limit priced at the position's YES hedge trigger.

        Fills when YES bid rises to ``hedge_trigger_price`` (NO ask ≈ 100 - trigger).
        """
        trigger = pos.hedge_trigger_price or self.hedge_trigger_for_entry(
            pos.entry_price_cents
        )
        return max(1, min(99, 100 - trigger))

    def _compute_hedge_stakes(
        self, pos: GreenUpPosition, no_price: int
    ) -> tuple[int, int, str] | None:
        """Return (hedge_cents, locked_profit, mode_label) or None if invalid."""
        if self._hedge_mode == HedgeMode.FULL_GREEN:
            hedge_cents, locked_profit = pos.compute_full_green(no_price)
            mode_label = "full_green [formula 1]"
        elif self._hedge_mode == HedgeMode.STAKE_BACK:
            hedge_cents, locked_profit = pos.compute_stake_back(no_price)
            mode_label = "stake_back [formula 2]"
        else:
            hedge_cents, locked_profit = pos.compute_partial(
                no_price, self._partial_hedge_fraction
            )
            mode_label = f"partial_{self._partial_hedge_fraction}"

        if hedge_cents <= 0:
            logger.warning(
                "GreenUp: hedge stake is zero — skipping",
                ticker=pos.ticker,
                no_price=no_price,
                mode=mode_label,
                strategy=self.name,
            )
            return None

        return min(hedge_cents, config.MAX_POSITION_CENTS), locked_profit, mode_label

    def _build_hedge_signal(
        self,
        pos: GreenUpPosition,
        tick: dict[str, Any],
        no_price: int,
        order_type: str,
        tif: str,
        *,
        mode_label: str,
        hedge_cents: int,
        locked_profit: int,
        hedge_style: HedgeStyle,
        yes_bid_at_hedge: int | None = None,
    ) -> Signal:
        spread   = tick.get("spread") or 2
        no_decimal_odds = round(100.0 / no_price, 3) if no_price > 0 else 0

        vig_proxy   = max(spread / 2.0, 0.5) / 100.0
        fair_no     = 100 - pos.entry_price_cents
        hedge_edge  = (fair_no - no_price) / 100.0
        edge_to_vig = hedge_edge / vig_proxy if vig_proxy > 0 else 0.0

        if locked_profit < 0:
            logger.info(
                "GreenUp: hedge with negative locked profit preview",
                ticker=pos.ticker,
                locked_profit_cents=locked_profit,
                hedge_stake_cents=hedge_cents,
                yes_bid_at_hedge=yes_bid_at_hedge,
                hedge_style=hedge_style.value,
                strategy=self.name,
            )

        logger.signal_generated(
            ticker=pos.ticker,
            side=Side.NO.value,
            size_cents=hedge_cents,
            limit_price=no_price,
            edge=round(hedge_edge, 5),
            edge_to_vig=round(edge_to_vig, 4),
            phase="hedge",
            mode=mode_label,
            hedge_style=hedge_style.value,
            entry_price_cents=pos.entry_price_cents,
            entry_decimal_odds=round(pos.entry_decimal_odds, 3),
            entry_stake_cents=pos.entry_stake_cents,
            potential_return_cents=pos.potential_return_cents,
            potential_return_usd=round(pos.potential_return_cents / 100, 2),
            no_price_cents=no_price,
            no_decimal_odds=no_decimal_odds,
            hedge_stake_cents=hedge_cents,
            hedge_stake_usd=round(hedge_cents / 100, 2),
            locked_profit_cents=locked_profit,
            locked_profit_usd=round(locked_profit / 100, 2),
            yes_bid_at_hedge=yes_bid_at_hedge,
            hedge_trigger_price=pos.hedge_trigger_price,
            time_in_trade_s=round(pos.time_in_trade_s, 1),
            strategy=self.name,
        )

        return Signal(
            ticker=pos.ticker,
            side=Side.NO,
            size_cents=hedge_cents,
            limit_price=no_price,
            edge=round(hedge_edge, 5),
            edge_to_vig=round(edge_to_vig, 4),
            confidence=0.99,
            strategy=self.name,
            meta={
                **execution_meta(
                    order_type=order_type,
                    time_in_force=tif,
                    price_mode=self._exit_price_mode.value,
                    phase="hedge",
                ),
                "hedge_mode":             mode_label,
                "hedge_style":            hedge_style.value,
                "entry_price_cents":      pos.entry_price_cents,
                "entry_decimal_odds":     round(pos.entry_decimal_odds, 3),
                "entry_stake_cents":      pos.entry_stake_cents,
                "potential_return_cents": pos.potential_return_cents,
                "potential_return_usd":   round(pos.potential_return_cents / 100, 2),
                "no_price_cents":         no_price,
                "no_decimal_odds":        no_decimal_odds,
                "hedge_stake_cents":      hedge_cents,
                "hedge_stake_usd":        round(hedge_cents / 100, 2),
                "locked_profit_cents":    locked_profit,
                "locked_profit_usd":      round(locked_profit / 100, 2),
                "total_staked_cents":     pos.entry_stake_cents + hedge_cents,
                "total_staked_usd":       round((pos.entry_stake_cents + hedge_cents) / 100, 2),
                "yes_bid_at_hedge":       yes_bid_at_hedge,
                "hedge_trigger_price":    pos.hedge_trigger_price,
                "time_in_trade_s":        round(pos.time_in_trade_s, 1),
            },
        )

    def _emit_resting_hedge(
        self, pos: GreenUpPosition, tick: dict[str, Any]
    ) -> Signal | None:
        """
        Post a GTC buy-NO at the trigger-implied price right after entry fill.

        The order rests until YES rises to ``hedge_trigger_price`` (or stop fires).
        """
        if pos.hedge_order_id or pos.state == PositionState.HEDGING:
            return None

        no_price = self._resting_no_limit_price(pos)
        if no_price <= 0 or no_price >= 100:
            return None

        stakes = self._compute_hedge_stakes(pos, no_price)
        if stakes is None:
            return None
        hedge_cents, locked_profit, mode_label = stakes

        pos.state             = PositionState.HEDGING
        pos.hedge_limit_price = no_price

        return self._build_hedge_signal(
            pos,
            tick,
            no_price,
            "limit",
            "gtc",
            mode_label=mode_label,
            hedge_cents=hedge_cents,
            locked_profit=locked_profit,
            hedge_style=HedgeStyle.RESTING,
            yes_bid_at_hedge=tick.get("best_bid"),
        )

    def _check_hedge_trigger(
        self, pos: GreenUpPosition, tick: dict[str, Any]
    ) -> Signal | None:
        """
        Fire the hedge when YES bid >= the position's hedge trigger.

        Trigger is set on entry fill (absolute or entry + offset). NO price at
        hedge = 100 - YES_bid (Kalshi complement). Applies formula 1 or 2.
        """
        best_bid = tick.get("best_bid")

        trigger = pos.hedge_trigger_price or self.hedge_trigger_for_entry(
            pos.entry_price_cents
        )
        if best_bid is None or best_bid < trigger:
            return None
        if time.monotonic() < pos.hedge_retry_at:
            return None

        best_ask = tick.get("best_ask")
        if best_ask is None:
            return None

        no_price, order_type, tif = resolve_no_buy(
            self._exit_price_mode,
            best_bid,
            best_ask,
            self._limit_offset,
        )
        if no_price <= 0 or no_price >= 100:
            return None

        stakes = self._compute_hedge_stakes(pos, no_price)
        if stakes is None:
            return None
        hedge_cents, locked_profit, mode_label = stakes

        pos.state = PositionState.HEDGING

        return self._build_hedge_signal(
            pos,
            tick,
            no_price,
            order_type,
            tif,
            mode_label=mode_label,
            hedge_cents=hedge_cents,
            locked_profit=locked_profit,
            hedge_style=HedgeStyle.TRIGGER,
            yes_bid_at_hedge=best_bid,
        )

    # ── Private: stop-loss ────────────────────────────────────────────────────

    def _entry_contracts(self, pos: GreenUpPosition) -> int:
        if pos.entry_contracts > 0:
            return pos.entry_contracts
        if pos.entry_price_cents > 0 and pos.entry_stake_cents > 0:
            return max(1, pos.entry_stake_cents // pos.entry_price_cents)
        return 1

    def _stop_sell_mode(self) -> EntryPriceMode:
        """
        Pricing mode for the protective stop sell.

        A stop-loss must actually exit the position. In PASSIVE mode the sell
        rests at the ask, so in a fast-falling book no buyer ever lifts it and
        the order chases the market down without filling — the loss is never
        capped. Escalate PASSIVE to CROSS_SPREAD so the stop sells at the bid
        (still a GTC limit) and crosses to get filled. Explicit aggressive or
        maker modes chosen by the operator are left untouched.
        """
        if self._exit_price_mode == EntryPriceMode.PASSIVE:
            return EntryPriceMode.CROSS_SPREAD
        return self._exit_price_mode

    def _manage_resting_stop(
        self, pos: GreenUpPosition, tick: dict[str, Any]
    ) -> Signal | None:
        """Reprice the resting GTC stop sell when the bid moves."""
        if not pos.stop_order_id:
            return None

        # IOC/market stops are fire-and-forget flatten attempts. Replacing them
        # every tick stacks sell-YES ≡ buy-NO fills (T-0015 leftover NO 19,
        # T-0021 leftover NO 7) and trips the whole-account session-loss switch.
        if pos.stop_is_ioc:
            escalate_after = config.STOP_LOSS_ESCALATE_SECONDS
            if (
                escalate_after > 0
                and pos.stop_armed_at > 0
                and (time.monotonic() - pos.stop_armed_at) >= escalate_after
            ):
                with self._stop_ioc_lock:
                    if pos.stop_is_ioc:
                        logger.warning(
                            "GreenUp: IOC stop still unfilled — allowing one retry",
                            ticker=pos.ticker,
                            stop_order_id=pos.stop_order_id,
                            strategy=self.name,
                        )
                        pos.stop_order_id = ""
                        pos.stop_is_ioc = False
                        pos.stop_submit_latched = False
                        pos.stop_limit_price = 0
            return None

        best_bid = tick.get("best_bid")
        best_ask = tick.get("best_ask")
        if best_bid is None or best_ask is None:
            return None

        sell_price, order_type, tif = resolve_yes_sell_exit(
            self._resolve_stop_exit_mode(pos, best_bid),
            best_bid,
            best_ask,
            self._limit_offset,
        )
        if sell_price <= 0 or sell_price >= 100:
            return None

        if (
            pos.stop_order_id
            and pos.stop_limit_price == sell_price
            and order_type != "market"
        ):
            return None

        ioc = self._exit_is_ioc(order_type, tif)
        if not self._try_latch_stop_submit(pos, ioc=ioc):
            return None

        cancel_id = pos.stop_order_id or None
        return self._build_stop_sell_signal(
            pos,
            tick,
            sell_price,
            order_type,
            tif,
            cancel_order_id=cancel_id,
            is_reprice=True,
        )

    def _check_stop_loss(
        self, pos: GreenUpPosition, tick: dict[str, Any]
    ) -> Signal | None:
        """
        Trigger a defensive YES sell when bid falls to the stop level.

        Stop level = entry_price - stop_loss_cents (YES bid at or below fires stop).

        Exits with a GTC limit sell at the bid (cross-spread price, resting order)
        so the stop remains on book until filled — not a fire-and-forget IOC.
        """
        if pos.stop_is_ioc or pos.stop_submit_latched:
            return None
        if pos.stop_retry_at > 0 and time.monotonic() < pos.stop_retry_at:
            return None

        best_bid = tick.get("best_bid")
        best_ask = tick.get("best_ask")
        if best_bid is None:
            # PIT T-0034: bid went blank while ask printed 1c; stop never fired
            # and the game settled 0. Treat a blank bid as a stop only when the
            # remaining ask is already at/below the trigger (dying book). A
            # healthy ask with a missing bid is a transient WS gap — do not
            # flatten. Both sides gone is left to settlement.
            if best_ask is None or best_ask > pos.stop_loss_trigger_price:
                if pos.stop_armed_at > 0:
                    pos.stop_armed_at = 0.0
                return None
            best_bid = max(1, min(int(best_ask), MIN_BID_FLOOR_ESCALATE))
        elif best_bid > pos.stop_loss_trigger_price:
            if pos.stop_armed_at > 0:
                pos.stop_armed_at = 0.0
            return None

        if best_ask is None:
            return None

        if pos.stop_armed_at <= 0:
            pos.stop_armed_at = time.monotonic()

        allowed, gate_reason = self._stop_loss_time_allowed(pos.ticker)
        if not allowed:
            self._log_stop_gate_suppressed(pos.ticker, gate_reason)
            return None

        sell_price, order_type, tif = resolve_yes_sell_exit(
            self._resolve_stop_exit_mode(pos, best_bid),
            best_bid,
            best_ask,
            self._limit_offset,
        )
        if sell_price <= 0 or sell_price >= 100:
            return None

        ioc = self._exit_is_ioc(order_type, tif)
        if not self._try_latch_stop_submit(pos, ioc=ioc):
            return None

        cancel_id = pos.hedge_order_id or None
        if cancel_id:
            pos.hedge_order_id    = ""
            pos.hedge_limit_price = 0

        pos.state = PositionState.STOPPING

        return self._build_stop_sell_signal(
            pos, tick, sell_price, order_type, tif, cancel_order_id=cancel_id
        )

    def _build_stop_sell_signal(
        self,
        pos: GreenUpPosition,
        tick: dict[str, Any],
        sell_price: int,
        order_type: str,
        tif: str,
        *,
        cancel_order_id: str | None = None,
        is_reprice: bool = False,
    ) -> Signal:
        best_bid = tick.get("best_bid")
        spread   = tick.get("spread") or 2
        contracts = self._entry_contracts(pos)
        size_cents = contracts * sell_price
        proceeds_cents = size_cents
        net_loss_cents = pos.entry_stake_cents - proceeds_cents

        vig_proxy   = max(spread / 2.0, 0.5) / 100.0
        stop_edge   = (pos.entry_price_cents - sell_price) / 100.0
        edge_to_vig = stop_edge / vig_proxy if vig_proxy > 0 else 0.0

        # The first stop fire must always log the WARNING, even when it also
        # cancels a resting hedge. Only an actual reprice (bid moved while the
        # stop is already on book) logs the quieter info line.
        if is_reprice:
            logger.info(
                "GreenUp: repricing resting stop sell",
                ticker=pos.ticker,
                old_price_cents=pos.stop_limit_price,
                new_price_cents=sell_price,
                cancel_order_id=cancel_order_id,
                strategy=self.name,
            )
        else:
            escalate = self._should_escalate_stop(pos, best_bid)
            logger.warning(
                "GreenUp: stop-loss triggered",
                ticker=pos.ticker,
                entry_price_cents=pos.entry_price_cents,
                stop_loss_cents=self._stop_loss_cents,
                stop_trigger_price=pos.stop_loss_trigger_price,
                current_bid=best_bid,
                sell_price_cents=sell_price,
                entry_contracts=contracts,
                est_proceeds_cents=proceeds_cents,
                est_net_loss_cents=net_loss_cents,
                est_net_loss_usd=round(net_loss_cents / 100, 2),
                cancel_order_id=cancel_order_id,
                time_in_trade_s=round(pos.time_in_trade_s, 1),
                escalated_to_market=escalate,
                strategy=self.name,
            )

        meta: dict[str, Any] = {
            **execution_meta(
                order_type=order_type,
                time_in_force=tif,
                price_mode=self._exit_price_mode.value,
                phase="stop_loss",
                action="sell",
            ),
            "entry_price_cents":    pos.entry_price_cents,
            "entry_stake_cents":    pos.entry_stake_cents,
            "entry_contracts":      contracts,
            "stop_loss_cents":      self._stop_loss_cents,
            "stop_trigger_price":   pos.stop_loss_trigger_price,
            "current_bid":          best_bid,
            "sell_price_cents":     sell_price,
            "est_proceeds_cents":   proceeds_cents,
            "est_net_loss_cents":   net_loss_cents,
            "est_net_loss_usd":     round(net_loss_cents / 100, 2),
            "time_in_trade_s":      round(pos.time_in_trade_s, 1),
            # Cross-spread GTC stops sell at the bid. post_only would 400
            # ``post only cross`` and the next tick would stack another GTC.
            "post_only":            False,
        }
        # Never sell more than we hold, even if a fill has not reached us. Kalshi
        # allows reduce_only on IOC; a repriced GTC is capped at what the
        # cancelled stop had left.
        meta["reduce_only"] = self._exit_is_ioc(order_type, tif)
        meta["replaces_stop"] = is_reprice
        if cancel_order_id:
            meta["cancel_order_id"] = cancel_order_id

        return Signal(
            ticker=pos.ticker,
            side=Side.YES,
            size_cents=size_cents,
            limit_price=sell_price,
            edge=round(stop_edge, 5),
            edge_to_vig=round(edge_to_vig, 4),
            confidence=0.0,
            strategy=self.name,
            meta=meta,
        )
