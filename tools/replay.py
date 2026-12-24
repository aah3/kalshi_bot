"""
tools/replay.py — WebSocket recorder and offline strategy replayer

Two modes:

  RECORD  — connects to Kalshi WebSocket and saves all messages to a .jsonl
            file for later replay. Use this during a live/demo session to
            capture real market data.

  REPLAY  — reads a recorded .jsonl file and feeds messages through the full
            strategy stack (ingestor → strategy → circuit breaker) at
            configurable speed, without any network connection or order
            submission. Fills are simulated based on limit price vs book.

────────────────────────────────────────────────────────────────────────────────
WHY THIS MATTERS
────────────────────────────────────────────────────────────────────────────────

Without a replayer you can only test strategies against live markets, which
means waiting for real conditions. With replay you can:

  - Run the Kelly, GreenUp, and Arbitrage strategies against 2 hours of
    real book data in under 60 seconds (at 100× speed)
  - Iterate on strategy parameters (KELLY_DIVISOR, entry_max_price, etc.)
    and see immediately how trades would have changed
  - Reproduce edge cases (fast-moving books, arb opportunities, near-expiry)
    deterministically
  - Run the test suite against recorded data instead of synthetic ticks

────────────────────────────────────────────────────────────────────────────────
USAGE
────────────────────────────────────────────────────────────────────────────────

  # Record 30 minutes of live WebSocket data for PRES-2024-DEM
  python tools/replay.py record \
      --tickers PRES-2024-DEM,INXD-23DEC29-B4700 \
      --output data/session_2024-11-15.jsonl \
      --duration 1800

  # Replay at 50× speed, showing all signals generated
  python tools/replay.py replay \
      --input data/session_2024-11-15.jsonl \
      --speed 50 \
      --strategy kelly \
      --model-prob PRES-2024-DEM:0.62

  # Replay green-up strategy
  python tools/replay.py replay \
      --input data/session_2024-11-15.jsonl \
      --speed 100 \
      --strategy green_up \
      --entry-max 30 \
      --hedge-trigger 70

  # Replay arb detection only
  python tools/replay.py replay \
      --input data/session_2024-11-15.jsonl \
      --strategy arb \
      --speed 0   # 0 = as fast as possible

  # Show recording stats without replaying
  python tools/replay.py info --input data/session_2024-11-15.jsonl
"""

import argparse
import asyncio
import json
import os
import sys
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config
from ingestion.market_ingestor import OrderBook
from metrics.fees import trading_fee_cents
from strategy.base_strategy import Signal


# ── Recorder ──────────────────────────────────────────────────────────────────

async def record(
    tickers:      list[str],
    output_path:  str,
    duration_s:   int,
    credentials=None,
) -> None:
    """
    Connect to the Kalshi WebSocket and record all messages to a .jsonl file.

    Each line in the output is a JSON object with:
        {
            "ts_us":    <unix microseconds>,
            "raw":      <original WS message string>
        }

    Args:
        tickers:     Markets to subscribe to.
        output_path: File path for the .jsonl recording.
        duration_s:  How many seconds to record (0 = until Ctrl-C).
        credentials: CredentialManager instance (None = unauthenticated).
    """
    import websockets
    from websockets.exceptions import ConnectionClosedError

    os.makedirs(os.path.dirname(output_path) if os.path.dirname(output_path) else ".", exist_ok=True)

    print(f"\n[recorder] Connecting → {config.WS_URL}")
    print(f"[recorder] Tickers: {tickers}")
    print(f"[recorder] Output:  {output_path}")
    print(f"[recorder] Duration: {duration_s}s  (Ctrl-C to stop early)\n")

    msg_count   = 0
    start_time  = time.monotonic()
    end_time    = start_time + duration_s if duration_s > 0 else float("inf")

    extra_headers = {}
    if credentials:
        extra_headers = credentials.sign_request("GET", "/trade-api/ws/v2")

    try:
        async with websockets.connect(
            config.WS_URL,
            additional_headers=extra_headers,
            ping_interval=20,
        ) as ws:
            # Subscribe
            sub = {
                "id":     1,
                "cmd":    "subscribe",
                "params": {
                    "channels":       ["orderbook_delta", "orderbook_snapshot", "trade"],
                    "market_tickers": tickers,
                },
            }
            await ws.send(json.dumps(sub))
            print("[recorder] Subscribed. Recording...")

            with open(output_path, "w", encoding="utf-8") as f:
                async for raw in ws:
                    if time.monotonic() >= end_time:
                        break

                    record_entry = {
                        "ts_us": int(time.time() * 1_000_000),
                        "raw":   raw,
                    }
                    f.write(json.dumps(record_entry) + "\n")
                    msg_count += 1

                    if msg_count % 100 == 0:
                        elapsed = time.monotonic() - start_time
                        print(f"[recorder] {msg_count} messages  {elapsed:.0f}s elapsed")

    except (ConnectionClosedError, KeyboardInterrupt):
        pass

    elapsed = time.monotonic() - start_time
    print(f"\n[recorder] Done. {msg_count} messages recorded in {elapsed:.1f}s → {output_path}\n")


# ── Replay engine ─────────────────────────────────────────────────────────────

def _iso(ts_us: int) -> str:
    return datetime.fromtimestamp(ts_us / 1_000_000, tz=timezone.utc).isoformat()


@dataclass
class SimPosition:
    """Contracts held on one market. ``cost_cents`` includes the fees paid to open."""
    side:       str
    contracts:  int
    cost_cents: int

    def release(self, contracts: int) -> int:
        """Remove ``contracts`` and return their share of the cost."""
        cost = self.cost_cents * contracts // self.contracts
        self.contracts  -= contracts
        self.cost_cents -= cost
        return cost


@dataclass
class RestingOrder:
    """A simulated GTC limit order waiting for the book to reach it."""
    signal:    Signal
    contracts: int
    record:    dict[str, Any]


class ReplayEngine:
    """
    Feeds recorded WebSocket messages through the strategy stack offline.

    Fill model (prices are in the order's own side, YES or NO):
      - An order that crosses the book fills at once at the touch: buys at the
        ask, sells at the bid.
      - A GTC order that does not cross rests, and fills at its limit price once
        the opposite side of the book reaches it.
      - An IOC or market order that does not cross is dropped.
      - Fees follow metrics/fees.py: the taker rate for orders that cross, the
        maker rate for orders that rested.

    P&L: buying NO against held YES (or the reverse) closes pairs worth 100c,
    as Kalshi nets them. Contracts still held at the end are not realised; the
    summary reports them separately, marked at the last bid.

    Not modelled: book depth, queue position, latency, market settlement, and
    the second leg of ``arb`` trades. Timers inside the strategies (such as stop
    escalation) run on wall-clock time, not recorded time.
    """

    def __init__(
        self,
        input_path:    str,
        speed:         float,
        strategy_name: str,
        strategy_kwargs: dict,
    ) -> None:
        self._path     = input_path
        self._speed    = speed           # 0 = max speed, N = N× real time
        self._strat_name = strategy_name
        self._strat_kwargs = strategy_kwargs

        # Counters
        self.signals_generated = 0
        self.signals_blocked   = 0
        self.simulated_fills   = 0
        self.total_pnl_cents   = 0

        # Per-ticker book state for fill simulation
        self._books: dict[str, OrderBook] = {}

        self._positions: dict[str, SimPosition] = {}
        self._resting: dict[str, RestingOrder] = {}   # order_id -> order
        self._order_seq = 0

        self._strategy = None
        self._circuit_breaker = None

    def _build_strategy(self):
        """Instantiate the selected strategy from kwargs."""
        name = self._strat_name

        if name == "kelly":
            from strategy.kelly_strategy import KellyStrategy
            strat = KellyStrategy()
            # Set model probabilities from --model-prob args
            for ticker, prob in self._strat_kwargs.get("model_probs", {}).items():
                strat.set_model_probability(ticker, float(prob))
            return strat

        elif name == "green_up":
            from strategy.factory import build_strategy

            return build_strategy(
                "green_up",
                self._strat_kwargs.get("tickers", []),
                entry_max=self._strat_kwargs.get("entry_max"),
                hedge_trigger=self._strat_kwargs.get("hedge_trigger"),
                hedge_offset=self._strat_kwargs.get("hedge_offset"),
                hedge_mode=self._strat_kwargs.get("hedge_mode"),
                stop_loss=self._strat_kwargs.get("stop_loss"),
                gu_entry_mode=self._strat_kwargs.get("gu_entry_mode"),
                gu_exit_mode=self._strat_kwargs.get("gu_exit_mode"),
                gu_limit_offset=self._strat_kwargs.get("gu_limit_offset"),
                gu_max_spread=self._strat_kwargs.get("gu_max_spread"),
                gu_no_entry_max=self._strat_kwargs.get("gu_no_entry_max", False),
                gu_hedge_style=self._strat_kwargs.get("gu_hedge_style"),
                gu_max_cycles=self._strat_kwargs.get("gu_max_cycles"),
            )

        elif name == "arb":
            from strategy.arbitrage_strategy import ArbitrageStrategy
            strat = ArbitrageStrategy()
            # Register complementary pairs if provided
            pairs = self._strat_kwargs.get("comp_pairs", [])
            for pair in pairs:
                parts = pair.split(":")
                if len(parts) == 2:
                    strat.register_complementary(parts[0], parts[1])
            return strat

        elif name == "high_prob":
            from strategy.factory import build_strategy
            tickers = self._strat_kwargs.get("tickers", [])
            model_probs = self._strat_kwargs.get("model_probs", {})
            return build_strategy(
                "high_prob",
                tickers,
                model_probs=model_probs,
                hp_min_yes_ask=self._strat_kwargs.get("hp_min_yes_ask"),
                hp_max_yes_ask=self._strat_kwargs.get("hp_max_yes_ask"),
                hp_entry_mode=self._strat_kwargs.get("hp_entry_mode"),
                hp_post_fill=self._strat_kwargs.get("hp_post_fill"),
                hp_stake_cents=self._strat_kwargs.get("hp_stake_cents"),
                hp_take_profit_pct=self._strat_kwargs.get("hp_take_profit_pct"),
                hp_take_profit_offset=self._strat_kwargs.get("hp_take_profit_offset"),
                hp_stop_loss=self._strat_kwargs.get("hp_stop_loss"),
                hp_stop_loss_cents=self._strat_kwargs.get("hp_stop_loss_cents"),
                hp_max_spread=self._strat_kwargs.get("hp_max_spread"),
                hp_tp_style=self._strat_kwargs.get("hp_tp_style"),
                hp_max_cycles=self._strat_kwargs.get("hp_max_cycles"),
                hp_exit_mode=self._strat_kwargs.get("hp_exit_mode"),
            )

        elif name == "mean_reversion":
            from strategy.factory import build_strategy
            tickers = self._strat_kwargs.get("tickers", [])
            return build_strategy("mean_reversion", tickers)

        else:
            raise ValueError(
                f"Unknown strategy: {name}. "
                "Choose: kelly, green_up, arb, high_prob, mean_reversion"
            )

    def _build_circuit_breaker(self):
        """Dummy async kill switch for replay (never actually kills anything)."""
        from risk.circuit_breaker import CircuitBreaker

        async def noop_kill():
            pass

        return CircuitBreaker(kill_switch=noop_kill)

    async def run(self) -> dict[str, Any]:
        """
        Run the full replay. Returns a summary dict on completion.
        """
        if not os.path.exists(self._path):
            print(f"[replay] ERROR: input file not found: {self._path}")
            return {}

        self._strategy        = self._build_strategy()
        self._circuit_breaker = self._build_circuit_breaker()

        # Count total messages for progress display
        with open(self._path, "r") as f:
            total_msgs = sum(1 for _ in f)

        print(f"\n[replay] Input:    {self._path}  ({total_msgs} messages)")
        print(f"[replay] Strategy: {self._strat_name}")
        print(f"[replay] Speed:    {'max' if self._speed == 0 else f'{self._speed}×'}\n")

        prev_ts_us:  int | None = None
        processed    = 0
        start_wall   = time.monotonic()
        signal_log   = []

        with open(self._path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue

                try:
                    entry  = json.loads(line)
                    ts_us  = entry["ts_us"]
                    raw    = entry["raw"]
                except (json.JSONDecodeError, KeyError):
                    continue

                # Speed-controlled sleep between messages
                if self._speed > 0 and prev_ts_us is not None:
                    real_gap_us  = ts_us - prev_ts_us
                    sleep_us     = real_gap_us / self._speed
                    if sleep_us > 0:
                        await asyncio.sleep(sleep_us / 1_000_000)
                prev_ts_us = ts_us

                # Parse and apply message to local book
                tick = self._apply_message(raw)
                if tick:
                    sig = await self._evaluate_tick(tick, ts_us)
                    if sig:
                        signal_log.append(sig)

                processed += 1
                if processed % 500 == 0:
                    pct = processed / total_msgs * 100
                    print(f"[replay] {processed}/{total_msgs}  ({pct:.0f}%)  "
                          f"signals={self.signals_generated}  fills={self.simulated_fills}  "
                          f"pnl=${self.total_pnl_cents/100:+.2f}")

        elapsed = time.monotonic() - start_wall
        return self._build_summary(signal_log, elapsed, total_msgs)

    def _apply_message(self, raw: str) -> dict | None:
        """
        Parse one WebSocket message and update local book state.
        Returns a normalised tick dict if the book changed, else None.
        """
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            return None

        msg_type = msg.get("type") or msg.get("msg")
        data      = msg.get("msg", msg)

        if msg_type == "orderbook_snapshot":
            return self._apply_snapshot(data)
        elif msg_type == "orderbook_delta":
            return self._apply_delta(data)
        elif msg_type == "trade":
            ticker = data.get("market_ticker", "")
            book   = self._books.get(ticker)
            if book:
                return self._book_to_tick(book)
        return None

    def _book_for(self, data: dict) -> OrderBook | None:
        ticker = data.get("market_ticker", "")
        if not ticker:
            return None
        return self._books.setdefault(ticker, OrderBook(ticker=ticker))

    def _apply_snapshot(self, data: dict) -> dict | None:
        book = self._book_for(data)
        if book is None:
            return None
        book.load_ws_snapshot(data)
        return self._book_to_tick(book)

    def _apply_delta(self, data: dict) -> dict | None:
        book = self._book_for(data)
        if book is None:
            return None
        book.apply_ws_delta(data)
        return self._book_to_tick(book)

    @staticmethod
    def _book_to_tick(book: OrderBook) -> dict | None:
        if book.best_bid is None and book.best_ask is None:
            return None
        return {
            **book.snapshot(),
            "event_type":    "delta",
            "updated_at_us": int(time.time() * 1_000_000),
        }

    async def _evaluate_tick(self, tick: dict, ts_us: int) -> dict | None:
        """
        Fill any resting orders the new book reaches, then run the tick through
        the strategy and circuit breaker and simulate the resulting order.
        """
        self._fill_resting_orders(tick["ticker"], ts_us)

        sig = self._strategy.evaluate(tick)
        if sig is None:
            return None

        self.signals_generated += 1

        if not self._circuit_breaker.approve(sig):
            self.signals_blocked += 1
            self._rollback(sig)
            return None

        return self._submit(sig, ts_us)

    # ── Simulated orders ──────────────────────────────────────────────────────

    @staticmethod
    def _action(sig: Signal) -> str:
        return (sig.meta or {}).get("action", "buy")

    @staticmethod
    def _phase(sig: Signal) -> str:
        return (sig.meta or {}).get("phase", "entry")

    @staticmethod
    def _is_ioc(sig: Signal) -> bool:
        meta = sig.meta or {}
        return meta.get("order_type") == "market" or meta.get("time_in_force") in ("ioc", "fok")

    def _touch(self, ticker: str, side: str, action: str) -> int | None:
        """Price an order would trade at right now, in its own side's cents."""
        book = self._books.get(ticker)
        if book is None:
            return None
        if side == "yes":
            return book.best_ask if action == "buy" else book.best_bid
        opposite = book.best_bid if action == "buy" else book.best_ask
        return None if opposite is None else 100 - opposite

    def _crosses(self, sig: Signal) -> bool:
        action = self._action(sig)
        touch  = self._touch(sig.ticker, sig.side.value, action)
        if touch is None:
            return False
        return sig.limit_price >= touch if action == "buy" else sig.limit_price <= touch

    def _order_contracts(self, sig: Signal) -> int:
        """Size the order as ExecutionManager does; sells never exceed what is held."""
        contracts = max(sig.size_cents // max(sig.limit_price or 1, 1), 1)
        if self._action(sig) == "sell":
            pos  = self._positions.get(sig.ticker)
            held = pos.contracts if pos and pos.side == sig.side.value else 0
            contracts = min(contracts, held)
        return contracts

    def _submit(self, sig: Signal, ts_us: int) -> dict:
        """Simulate one order: fill it now, rest it, or drop it."""
        self._resting.pop((sig.meta or {}).get("cancel_order_id"), None)

        self._order_seq += 1
        order_id  = f"sim_{self._order_seq}"
        contracts = self._order_contracts(sig)
        record = {
            "ts_us":       ts_us,
            "ts_readable": _iso(ts_us),
            "ticker":      sig.ticker,
            "side":        sig.side.value,
            "action":      self._action(sig),
            "limit_price": sig.limit_price,
            "fill_price":  None,
            "filled":      False,
            "contracts":   contracts,
            "size_cents":  sig.size_cents,
            "edge":        sig.edge,
            "edge_to_vig": sig.edge_to_vig,
            "strategy":    sig.strategy,
            "phase":       self._phase(sig),
        }

        crosses = contracts > 0 and self._crosses(sig)
        if not crosses and self._is_ioc(sig) and self._phase(sig) == "entry":
            self._rollback(sig)   # as live does, so the strategy can try again
            return record

        self._register(sig, order_id)
        order = RestingOrder(signal=sig, contracts=contracts, record=record)
        if crosses:
            price = self._touch(sig.ticker, sig.side.value, self._action(sig))
            self._fill(order_id, order, price, ts_us, is_taker=True)
        elif contracts > 0 and not self._is_ioc(sig):
            self._resting[order_id] = order
        return record

    def _fill_resting_orders(self, ticker: str, ts_us: int) -> None:
        for order_id, order in list(self._resting.items()):
            sig = order.signal
            if sig.ticker != ticker or not self._crosses(sig):
                continue
            del self._resting[order_id]
            order.contracts = min(order.contracts, self._order_contracts(sig))
            if order.contracts > 0:
                self._fill(order_id, order, sig.limit_price, ts_us, is_taker=False)

    def _fill(
        self, order_id: str, order: RestingOrder, price: int, ts_us: int, *, is_taker: bool,
    ) -> None:
        """Book a fill and pass it to the circuit breaker and strategy."""
        sig, contracts = order.signal, order.contracts
        side, action   = sig.side.value, self._action(sig)

        book_fill = self._book_buy if action == "buy" else self._book_sell
        pnl = book_fill(sig.ticker, side, price, contracts, is_taker=is_taker)

        self.simulated_fills += 1
        order.record.update(
            filled=True, fill_price=price, contracts=contracts, filled_at=_iso(ts_us),
        )
        if pnl is not None:
            self.total_pnl_cents += pnl
            order.record["simulated_pnl_cents"] = pnl
            order.record["simulated_pnl_usd"]   = round(pnl / 100, 2)

        self._sync_circuit_breaker()
        self._strategy.on_fill({
            "ticker":     sig.ticker,
            "side":       side,
            "action":     action,
            "price":      price,
            "contracts":  contracts,
            "size_cents": contracts * price,
            "order_id":   order_id,
        })

    def _register(self, sig: Signal, order_id: str) -> None:
        """Tell the strategy its order id, as main.py does after a submit."""
        strat, phase = self._strategy, self._phase(sig)
        if phase == "exit" and hasattr(strat, "register_tp_order"):
            strat.register_tp_order(sig.ticker, order_id, sig.limit_price)
        elif phase == "hedge" and hasattr(strat, "register_hedge_order"):
            strat.register_hedge_order(sig.ticker, order_id, sig.limit_price)
        elif phase == "stop_loss" and self._strat_name == "green_up":
            strat.register_stop_order(
                sig.ticker, order_id, sig.limit_price, ioc=self._is_ioc(sig),
            )
        elif phase == "stop_loss" and hasattr(strat, "register_stop_order"):
            strat.register_stop_order(sig.ticker, order_id)

    def _rollback(self, sig: Signal) -> None:
        """Let the strategy retry an order that never reached the book."""
        strat, phase = self._strategy, self._phase(sig)
        if phase == "entry" and hasattr(strat, "get_position"):
            pos = strat.get_position(sig.ticker)
            if pos and pos.state.value == "watching":
                pos.state = type(pos.state).SCANNING
        elif phase == "hedge" and hasattr(strat, "rollback_hedge"):
            strat.rollback_hedge(sig.ticker)
        elif phase == "stop_loss" and hasattr(strat, "rollback_stop"):
            strat.rollback_stop(sig.ticker)
        elif phase in ("exit", "stop_loss") and hasattr(strat, "rollback_exit"):
            strat.rollback_exit(sig.ticker, phase)

    # ── Simulated positions and P&L ───────────────────────────────────────────

    def _book_buy(
        self, ticker: str, side: str, price: int, contracts: int, *, is_taker: bool = True,
    ) -> int | None:
        """
        Buy contracts. Against a held opposite side, each YES+NO pair is worth
        exactly 100c, so the pair's profit is realised now and returned.
        """
        cost = price * contracts + trading_fee_cents(price, contracts, is_taker=is_taker)
        buy  = SimPosition(side, contracts, cost)
        pos  = self._positions.get(ticker)

        if pos is None:
            self._positions[ticker] = buy
            return None
        if pos.side == side:
            pos.contracts  += contracts
            pos.cost_cents += cost
            return None

        pairs = min(pos.contracts, contracts)
        pnl   = 100 * pairs - pos.release(pairs) - buy.release(pairs)
        if pos.contracts == 0:
            del self._positions[ticker]
            if buy.contracts > 0:
                self._positions[ticker] = buy
        return pnl

    def _book_sell(
        self, ticker: str, side: str, price: int, contracts: int, *, is_taker: bool = True,
    ) -> int:
        """Sell held contracts and return the realised P&L after fees."""
        pos = self._positions[ticker]
        fee = trading_fee_cents(price, contracts, is_taker=is_taker)
        pnl = price * contracts - fee - pos.release(contracts)
        if pos.contracts == 0:
            del self._positions[ticker]
        return pnl

    def _sync_circuit_breaker(self) -> None:
        """
        Give the breaker the current holdings so closed positions free their slot.

        Equity is passed as a constant: a recording has no account balance, so
        drawdown and loss limits are not simulated.
        """
        self._circuit_breaker.set_owned_tickers(set(self._positions))
        self._circuit_breaker.sync_from_portfolio(SimpleNamespace(
            portfolio_value_cents=0,
            positions=[
                SimpleNamespace(
                    ticker=ticker,
                    side=pos.side,
                    cost_basis=pos.cost_cents,
                    avg_entry_price=pos.cost_cents // pos.contracts,
                    mark_price=None,
                    unrealised_pnl=0,
                )
                for ticker, pos in self._positions.items()
            ],
        ))

    def _open_positions(self) -> list[dict[str, Any]]:
        """Contracts still held, marked at the last bid (0 when there is none)."""
        out = []
        for ticker, pos in self._positions.items():
            mark = self._touch(ticker, pos.side, "sell") or 0
            out.append({
                "ticker":     ticker,
                "side":       pos.side,
                "contracts":  pos.contracts,
                "cost_cents": pos.cost_cents,
                "mark_price": mark,
                "pnl_cents":  mark * pos.contracts - pos.cost_cents,
            })
        return out

    def _build_summary(
        self,
        signal_log: list[dict],
        elapsed:    float,
        total_msgs: int,
    ) -> dict[str, Any]:
        fills    = [s for s in signal_log if s.get("filled")]
        no_fills = [s for s in signal_log if not s.get("filled")]
        fill_rate = len(fills) / len(signal_log) * 100 if signal_log else 0.0

        by_phase: dict[str, int] = defaultdict(int)
        for s in signal_log:
            by_phase[s.get("phase", "entry")] += 1

        open_positions = self._open_positions()
        open_pnl       = sum(p["pnl_cents"] for p in open_positions)

        summary = {
            "input_file":        self._path,
            "strategy":          self._strat_name,
            "messages_replayed": total_msgs,
            "elapsed_seconds":   round(elapsed, 2),
            "speed_factor":      self._speed,
            "signals_generated": self.signals_generated,
            "signals_blocked":   self.signals_blocked,
            "simulated_fills":   self.simulated_fills,
            "fill_rate_pct":     round(fill_rate, 1),
            "signals_by_phase":  dict(by_phase),
            "total_pnl_cents":   self.total_pnl_cents,
            "total_pnl_usd":     round(self.total_pnl_cents / 100, 2),
            "open_positions":    open_positions,
            "open_pnl_cents":    open_pnl,
            "open_pnl_usd":      round(open_pnl / 100, 2),
            "signal_log":        signal_log,
        }

        print(f"\n{'═' * 65}")
        print(f"  REPLAY COMPLETE — {self._strat_name.upper()}")
        print(f"{'═' * 65}")
        print(f"  Messages replayed:   {total_msgs}")
        print(f"  Elapsed:             {elapsed:.1f}s")
        print(f"  Signals generated:   {self.signals_generated}")
        print(f"  Signals blocked:     {self.signals_blocked}")
        print(f"  Simulated fills:     {self.simulated_fills}  ({fill_rate:.1f}% fill rate)")
        print(f"  Realised net P&L:    ${self.total_pnl_cents/100:+.2f}")
        if open_positions:
            print(f"  Still open:          ${open_pnl/100:+.2f}  "
                  f"({len(open_positions)} position(s) at the last bid)")
        if by_phase:
            print(f"  Signals by phase:    {dict(by_phase)}")
        if fills:
            print(f"\n  FILLED SIGNALS (last 10)")
            for s in fills[-10:]:
                phase  = s.get("phase","entry")
                pnl    = s.get("simulated_pnl_usd")
                pnl_s  = f"  pnl=${pnl:+.2f}" if pnl is not None else ""
                print(f"  ✓ {s['filled_at'][:19]}  {s['ticker']:<30}  "
                      f"{s['side'].upper():<4}  {s['fill_price']}c  {phase}{pnl_s}")
        if no_fills:
            print(f"\n  UNFILLED ORDERS (last 5 — book never reached the limit)")
            for s in no_fills[-5:]:
                print(f"  ✗ {s['ts_readable'][:19]}  {s['ticker']:<30}  "
                      f"{s['side'].upper():<4}  limit={s['limit_price']}c")
        print(f"{'═' * 65}\n")

        return summary


# ── Info command ──────────────────────────────────────────────────────────────

def show_info(input_path: str) -> None:
    """Show statistics about a recording file without replaying."""
    if not os.path.exists(input_path):
        print(f"File not found: {input_path}")
        return

    msg_counts: dict[str, int] = defaultdict(int)
    tickers:    set[str]       = set()
    ts_first = ts_last = None
    total = 0

    with open(input_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
                ts    = entry.get("ts_us", 0)
                raw   = json.loads(entry.get("raw", "{}"))
                total += 1
                if ts_first is None:
                    ts_first = ts
                ts_last = ts
                msg_type = raw.get("type") or raw.get("msg", "")
                msg_counts[msg_type] += 1
                ticker = (raw.get("msg") or raw).get("market_ticker", "")
                if ticker:
                    tickers.add(ticker)
            except Exception:
                continue

    if not total:
        print("Empty or unreadable file.")
        return

    duration_s = (ts_last - ts_first) / 1_000_000 if ts_first and ts_last else 0
    start_dt   = datetime.fromtimestamp(ts_first / 1_000_000, tz=timezone.utc) if ts_first else None
    end_dt     = datetime.fromtimestamp(ts_last / 1_000_000, tz=timezone.utc) if ts_last else None

    print(f"\n  RECORDING INFO — {input_path}")
    print(f"  {'Total messages:':<30} {total:,}")
    print(f"  {'Duration:':<30} {duration_s:.0f}s  ({duration_s/60:.1f} min)")
    print(f"  {'Start:':<30} {start_dt.isoformat()[:19] if start_dt else '?'} UTC")
    print(f"  {'End:':<30} {end_dt.isoformat()[:19] if end_dt else '?'} UTC")
    print(f"  {'Tickers:':<30} {', '.join(sorted(tickers))}")
    print(f"  {'Message types:'}")
    for mtype, count in sorted(msg_counts.items(), key=lambda x: -x[1]):
        print(f"    {mtype or '(unknown)':<28} {count:,}")
    print()


# ── CLI ───────────────────────────────────────────────────────────────────────

async def _run_replay(args) -> None:
    model_probs = {}
    for mp in (args.model_prob or []):
        parts = mp.split(":")
        if len(parts) == 2:
            model_probs[parts[0]] = float(parts[1])

    tickers = list(model_probs.keys()) or (
        [args.tickers] if hasattr(args, "tickers") and args.tickers else []
    )

    engine = ReplayEngine(
        input_path=args.input,
        speed=args.speed,
        strategy_name=args.strategy,
        strategy_kwargs={
            "model_probs":     model_probs,
            "entry_max":       getattr(args, "entry_max", None),
            "hedge_trigger":   getattr(args, "hedge_trigger", None),
            "hedge_offset":    getattr(args, "hedge_offset", None),
            "hedge_mode":      getattr(args, "hedge_mode", "full_green"),
            "stop_loss":       getattr(args, "stop_loss", None),
            "gu_entry_mode":   getattr(args, "gu_entry_mode", None),
            "gu_exit_mode":    getattr(args, "gu_exit_mode", None),
            "gu_limit_offset": getattr(args, "gu_limit_offset", None),
            "gu_max_spread":   getattr(args, "gu_max_spread", None),
            "gu_no_entry_max": getattr(args, "gu_no_entry_max", False),
            "gu_hedge_style":  getattr(args, "gu_hedge_style", None),
            "gu_max_cycles":   getattr(args, "gu_max_cycles", None),
            "hp_min_yes_ask":  getattr(args, "hp_min_yes_ask", None),
            "hp_max_yes_ask":  getattr(args, "hp_max_yes_ask", None),
            "hp_entry_mode":   getattr(args, "hp_entry_mode", None),
            "hp_exit_mode":    getattr(args, "hp_exit_mode", None),
            "hp_post_fill":    getattr(args, "hp_post_fill", None),
            "hp_stake_cents":  getattr(args, "hp_stake_cents", None),
            "hp_take_profit_pct": getattr(args, "hp_take_profit_pct", None),
            "hp_take_profit_offset": getattr(args, "hp_take_profit_offset", None),
            "hp_stop_loss":    getattr(args, "hp_stop_loss", None),
            "hp_stop_loss_cents": getattr(args, "hp_stop_loss_cents", None),
            "hp_max_spread":   getattr(args, "hp_max_spread", None),
            "hp_tp_style":     getattr(args, "hp_tp_style", None),
            "hp_max_cycles":   getattr(args, "hp_max_cycles", None),
            "tickers":         tickers,
            "comp_pairs":      getattr(args, "comp_pairs", []) or [],
        },
    )
    summary = await engine.run()

    if getattr(args, "json", None) and summary:
        os.makedirs(os.path.dirname(args.json) if os.path.dirname(args.json) else ".", exist_ok=True)
        with open(args.json, "w") as f:
            json.dump(summary, f, indent=2, default=str)
        print(f"  Summary saved → {args.json}\n")


async def _run_record(args) -> None:
    credentials = None
    if os.getenv("KALSHI_API_KEY_ID"):
        from credentials.credential_manager import CredentialManager
        credentials = CredentialManager()

    tickers = args.tickers.split(",")
    await record(
        tickers=tickers,
        output_path=args.output,
        duration_s=args.duration,
        credentials=credentials,
    )


parser = argparse.ArgumentParser(
    description="Kalshi WebSocket recorder and strategy replayer",
    formatter_class=argparse.RawDescriptionHelpFormatter,
    epilog=__doc__,
)
sub = parser.add_subparsers(dest="cmd", required=True)

# record
p_rec = sub.add_parser("record", help="Record live WS messages to file")
p_rec.add_argument("--tickers",  required=True, help="Comma-separated tickers")
p_rec.add_argument("--output",   required=True, help="Output .jsonl file path")
p_rec.add_argument("--duration", type=int, default=0,
                   help="Seconds to record (0=until Ctrl-C)")

# replay
p_rep = sub.add_parser("replay", help="Replay recorded file through strategy stack")
p_rep.add_argument("--input",    required=True, help="Input .jsonl file path")
p_rep.add_argument("--strategy", required=True,
                   choices=["kelly", "green_up", "arb", "high_prob", "mean_reversion"])
p_rep.add_argument("--speed",    type=float, default=50.0,
                   help="Playback speed multiplier (0=max, default 50×)")
p_rep.add_argument("--model-prob", nargs="*", metavar="TICKER:PROB",
                   help="Model probabilities for Kelly e.g. PRES-2024-DEM:0.62")
p_rep.add_argument(
    "--entry-max", "--entry_max", "--entry-max-price", "--entry_max_price",
    type=int, default=None, dest="entry_max",
    help="Green-up: max YES ask to enter (cents; default 25 via factory)",
)
p_rep.add_argument(
    "--gu-no-entry-max",
    action="store_true",
    help="Green-up: disable entry max cap",
)
p_rep.add_argument(
    "--hedge-trigger", "--hedge_trigger",
    type=int, default=None, dest="hedge_trigger",
    help="Green-up: absolute YES bid hedge trigger (cents; default 68)",
)
p_rep.add_argument(
    "--hedge-offset", "--hedge_offset",
    type=int, default=None, dest="hedge_offset",
    help="Green-up: hedge when YES bid >= entry + N cents (relative mode)",
)
p_rep.add_argument("--hedge-mode",    default="full_green",
                   choices=["full_green","stake_back","partial"])
p_rep.add_argument("--stop-loss",     type=float, default=None,
                   help="Green-up stop: cents per contract below entry (default 10)")
p_rep.add_argument(
    "--gu-max-spread",
    type=int, default=None, dest="gu_max_spread",
    help="Green-up: skip entry when spread exceeds N cents (default 8)",
)
p_rep.add_argument(
    "--gu-entry-mode",
    default=None,
    choices=[
        "passive", "cross_spread", "market",
        "limit_at_ask", "limit_at_bid", "limit_at_mid", "limit_offset",
    ],
)
p_rep.add_argument(
    "--gu-exit-mode",
    default=None,
    choices=[
        "passive", "cross_spread", "market",
        "limit_at_ask", "limit_at_bid", "limit_at_mid", "limit_offset",
    ],
)
p_rep.add_argument(
    "--gu-limit-offset",
    type=int, default=None, dest="gu_limit_offset",
)
p_rep.add_argument(
    "--gu-hedge-style",
    default=None,
    choices=["trigger", "resting"],
    help="Green-up: trigger (default) or resting GTC hedge after entry fill",
)
p_rep.add_argument(
    "--gu-max-cycles",
    type=int, default=None, dest="gu_max_cycles",
)
p_rep.add_argument(
    "--hp-min-yes-ask", type=int, default=None, dest="hp_min_yes_ask",
)
p_rep.add_argument(
    "--hp-max-yes-ask", type=int, default=None, dest="hp_max_yes_ask",
)
p_rep.add_argument(
    "--hp-entry-mode",
    default=None,
    dest="hp_entry_mode",
    choices=[
        "passive", "cross_spread", "market",
        "limit_at_ask", "limit_at_bid", "limit_at_mid", "limit_offset",
    ],
)
p_rep.add_argument(
    "--hp-exit-mode",
    default=None,
    dest="hp_exit_mode",
    choices=[
        "passive", "cross_spread", "market",
        "limit_at_ask", "limit_at_bid", "limit_at_mid", "limit_offset",
    ],
)
p_rep.add_argument(
    "--hp-post-fill",
    default=None,
    dest="hp_post_fill",
    choices=["hold", "resting_take_profit", "resting_stop", "tp_and_stop"],
)
p_rep.add_argument(
    "--hp-stake-cents", type=int, default=None, dest="hp_stake_cents",
)
p_rep.add_argument(
    "--hp-take-profit-pct", type=float, default=None, dest="hp_take_profit_pct",
)
p_rep.add_argument(
    "--hp-take-profit-offset", type=int, default=None, dest="hp_take_profit_offset",
)
p_rep.add_argument(
    "--hp-stop-loss", type=float, default=None, dest="hp_stop_loss",
)
p_rep.add_argument(
    "--hp-stop-loss-cents", type=int, default=None, dest="hp_stop_loss_cents",
)
p_rep.add_argument(
    "--hp-max-spread", type=int, default=None, dest="hp_max_spread",
)
p_rep.add_argument(
    "--hp-tp-style",
    default=None,
    dest="hp_tp_style",
    choices=["fixed", "at_ask"],
)
p_rep.add_argument(
    "--hp-max-cycles",
    type=int, default=None, dest="hp_max_cycles",
)
p_rep.add_argument("--comp-pairs",    nargs="*",  metavar="T1:T2",
                   help="Complementary arb pairs e.g. PRES-DEM:PRES-REP")
p_rep.add_argument("--json",          default=None, metavar="FILE.json")

# info
p_inf = sub.add_parser("info", help="Show recording file statistics")
p_inf.add_argument("--input", required=True)


if __name__ == "__main__":
    args = parser.parse_args()
    print(f"[replay] ENV={config.ENV}")
    if args.cmd == "record":
        asyncio.run(_run_record(args))
    elif args.cmd == "replay":
        asyncio.run(_run_replay(args))
    elif args.cmd == "info":
        show_info(args.input)
