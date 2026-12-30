"""Real one-contract orders, against a fake Kalshi: nothing here reaches the internet."""

from __future__ import annotations

import base64
import http.client
import json
import re
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from credentials.credential_manager import CredentialManager
from strategy.favorite_dips import ORDER_PRICES, Settings
from tests.test_favorite_dips import FakeKalshi, candle
from tests.test_favorites_shadow import START, market
from tools import favorite_dips as practice
from tools import favorite_dips_live as live
from trading.order_client import AccessRefused, Answer, OrderClient

GAME = market("KXNBAGAME-X-A", 0.92, 0.93), market("KXNBAGAME-X-B", 0.07, 0.08)
A = "KXNBAGAME-X-A"
CREATE = "/portfolio/events/orders"


def iso(at: float) -> str:
    return datetime.fromtimestamp(at, timezone.utc).isoformat().replace("+00:00", "Z")


class Exchange(OrderClient):
    """Kalshi's order endpoints in memory. Every request passes through _once, as in real use."""

    def __init__(self, clock) -> None:
        super().__init__("demo", SimpleNamespace(env="demo"), sleep=lambda _: None)
        self.clock, self.book, self.held, self.sent, self.trouble = clock, {}, {}, [], []

    def _once(self, method, path, params, body):
        if method == "POST":
            self.sent.append(json.loads(body))
            trouble = self.trouble.pop(0) if self.trouble else None
            if isinstance(trouble, Answer):
                return trouble
            order = self.accept(self.sent[-1])
            if trouble == "accepted, answer lost":
                raise TimeoutError("timed out")
            if trouble == "never arrived":
                del self.book[order["order_id"]]
                raise ConnectionResetError()
            return Answer(201, {"order_id": order["order_id"], "fill_count": "0.00", "remaining_count": "1.00"})
        if method == "DELETE":
            assert params["market_ticker"] and params["exchange_index"] == -1
            order = self.book[path.rsplit("/", 1)[1]]
            if order["status"] != "resting":
                return Answer(404, {"error": {"code": "not_found"}})
            self.change(order, status="canceled")
            return Answer(200, {"reduced_by": "1.00"})
        if path == "/portfolio/positions":
            return Answer(200, {"market_positions": [
                {"ticker": t, "position_fp": n} for t, n in self.held.items()
                if t.rsplit("-", 1)[0] == params.get("event_ticker", t.rsplit("-", 1)[0])]})
        assert path == "/portfolio/orders"
        return Answer(200, {"orders": [dict(o) for o in self.book.values()
                                       if o["ticker"].rsplit("-", 1)[0] in params["event_ticker"].split(",")]})

    def accept(self, body):
        yes = float(body["price"])
        order = {"order_id": f"k{len(self.book) + 1}", "client_order_id": body["client_order_id"], "ticker": body["ticker"],
                 "outcome_side": {"bid": "yes", "ask": "no"}[body["side"]], "status": "resting",
                 "yes_price_dollars": f"{yes:.4f}", "no_price_dollars": f"{1 - yes:.4f}", "fill_count_fp": "0.00",
                 "maker_fees_dollars": "0.0000", "last_update_time": iso(self.clock[0])}
        self.book[order["order_id"]] = order
        return order

    def change(self, order, **more):
        order.update(more, last_update_time=iso(self.clock[0]))

    def at(self, price, ticker=A):
        return next(o for o in self.book.values() if o["ticker"] == ticker
                    and price == round(100 * float(o[f"{o['outcome_side']}_price_dollars"])))

    def fill(self, price, ticker=A, count="1.00", fee="0.0037"):
        self.change(self.at(price, ticker), status="executed" if count == "1.00" else "resting", fill_count_fp=count,
                    maker_fees_dollars=fee)


class Run:
    def __init__(self, folder: Path, *markets: dict, cap: int = 2500) -> None:
        self.folder, self.cap, self.clock = folder, cap, [START - 60]
        self.kalshi, self.exchange = FakeKalshi(*[dict(m) for m in markets]), Exchange(self.clock)
        self.restart()

    def restart(self) -> None:
        self.test = live.LiveTest(self.folder, self.cap, self.exchange, self.kalshi, lambda: self.clock[0])
        self.test.list_games()

    def step(self, at: float) -> dict[int, live.LiveOrder]:
        self.clock[0] = at
        self.test.follow_orders()
        self.test.check_due()
        return self.orders

    def settle(self, i: int, yes_paid: float, at: float) -> dict[int, live.LiveOrder]:
        self.clock[0] = at
        for order in self.exchange.book.values():
            if order["ticker"] == self.kalshi.markets[i]["ticker"] and order["status"] == "resting":
                self.exchange.change(order, status="canceled")
        self.kalshi.settle(i, yes_paid, iso(at))
        return self.step(at + 120)

    @property
    def orders(self) -> dict[int, live.LiveOrder]:
        return {o.price: o for o in self.test.book.orders.values()}

    def report(self) -> str:
        return live.format_report(live.Book(self.folder, self.cap), live.read_lines(self.folder / "checks.jsonl"))


@pytest.fixture
def game(tmp_path) -> Run:
    run = Run(tmp_path, *GAME)
    run.step(START + 5)
    return run


# ── What is sent ─────────────────────────────────────────────────────────────

def test_sends_one_contract_at_70_and_80_as_resting_orders(game):
    for price, body in zip(ORDER_PRICES, game.exchange.sent, strict=True):
        assert body.pop("client_order_id").startswith(f"dips{price}-")
        assert body == {"ticker": A, "side": "bid", "count": "1.00", "price": f"0.{price}00", "post_only": True,
                        "time_in_force": "good_till_canceled", "self_trade_prevention_type": "taker_at_cross"}
    assert game.test.book.committed_cents == 71 + 81
    game.step(START + 60)
    assert len(game.exchange.sent) == 2


def test_no_side_is_sent_as_a_yes_sale_at_the_mirror_price(tmp_path):
    run = Run(tmp_path, market("KXEPLGAME-X-A", 0.80, 0.82), market("KXEPLGAME-X-TIE", 0.12, 0.13),
              market("KXEPLGAME-X-B", 0.05, 0.07))
    run.step(START + 5)
    assert [(b["ticker"], b["side"], b["price"]) for b in run.exchange.sent] == [
        ("KXEPLGAME-X-B", "ask", "0.3000"), ("KXEPLGAME-X-B", "ask", "0.2000")]
    run.exchange.fill(70, "KXEPLGAME-X-B")
    order = run.step(START + 60)[70]
    assert (order.side, order.status) == ("no", "filled")
    assert run.settle(2, 0.0, START + 9000)[70].end["profit_cents"] == 100 - 70 - 0.37


def test_picks_the_same_games_as_the_practice_program(tmp_path):
    markets = [market(f"KXNBAGAME-{name}-A", bid, ask) for name, bid, ask in
               (("P", 0.92, 0.93), ("Q", 0.88, 0.91), ("R", 0.86, 0.97), ("S", 0.95, 0.96))]
    (tmp_path / "practice").mkdir()
    run = Run(tmp_path, *markets)
    trader = practice.Trader(tmp_path / "practice", Settings(), run.kalshi, lambda: run.clock[0])
    trader.list_games()
    run.step(START + 5)
    trader.check_due()
    assert set(trader.account.open) == {o.ticker for o in run.test.book.orders.values()} == {
        "KXNBAGAME-P-A", "KXNBAGAME-S-A"}


# ── Money cap ────────────────────────────────────────────────────────────────

def test_cap_holds_even_if_every_order_fills_and_loses(tmp_path):
    names = [f"KXNBAGAME-{i:02}-A" for i in range(10)]
    run = Run(tmp_path, *[market(n, 0.92, 0.93) for n in names], cap=500)
    run.step(START + 5)
    assert 0 < len(run.exchange.sent) < 20 and run.test.book.committed_cents <= 500
    for order in run.exchange.book.values():
        run.exchange.change(order, status="executed", fill_count_fp="1.00", maker_fees_dollars="0.0100")
    for i in range(10):
        run.settle(i, 0.0, START + 9000 + i)
    assert -500 <= run.test.book.net_cents < -400
    assert not run.test.book.has_room(70)
    assert "skipped, money cap" in run.report()


def test_winnings_do_not_raise_the_cap(game):
    game.exchange.fill(70)
    game.settle(0, 1.0, START + 9000)
    assert game.test.book.net_cents == pytest.approx(29.63)
    game.test.book.cap_cents = 70
    assert not game.test.book.has_room(70)


@pytest.mark.parametrize("text", ["max_loss_dollars: 0", "max_loss_dollars: 101", "max_loss_dollars: yes", "", "contracts: 5",
                                  "max_loss_dollars: 25\ncontracts: 5", "max_loss_dollars: .nan"])
def test_bad_settings_are_refused(tmp_path, text):
    (tmp_path / "s.yaml").write_text(text)
    with pytest.raises(ValueError):
        live.load_cap_cents(tmp_path / "s.yaml")


def test_shipped_cap():
    assert live.load_cap_cents(live.SETTINGS_FILE) == 2500


# ── Lost answers and restarts ────────────────────────────────────────────────

def test_lost_answer_is_looked_up_and_never_sent_again(tmp_path):
    run = Run(tmp_path, *GAME)
    run.exchange.trouble = ["accepted, answer lost"]
    assert run.step(START + 5)[70].status == "sent"
    assert run.test.book.committed_cents == 71 + 81      # it may be live, so it counts
    assert run.step(START + 60)[70].status == "waiting"
    assert len(run.exchange.sent) == 2


def test_order_that_never_arrived_is_given_up_and_frees_its_money(tmp_path):
    run = Run(tmp_path, *GAME)
    run.exchange.trouble = ["never arrived"]
    for minute in range(5):
        assert run.step(START + 5 + 60 * minute)[70].status == "sent"
    assert run.step(START + 5 + 300)[70].status == "missing"
    assert run.test.book.committed_cents == 81 and len(run.exchange.sent) == 2
    run.settle(0, 0.0, START + 9000)
    assert "not compared, never placed: 1" in run.report()


@pytest.mark.parametrize("code, outcome", [
    (Answer(409, {"error": {"code": "order_already_exists"}}), "sent"),
    (Answer(503, {}), "sent"),
    (Answer(409, {"error": {"code": "trading_is_paused"}}), "refused"),
    (Answer(400, {"error": {"code": "insufficient_balance"}}), "refused"),
])
def test_answers_that_are_not_a_yes(tmp_path, code, outcome):
    run = Run(tmp_path, *GAME)
    run.exchange.trouble = [code]
    assert run.step(START + 5)[70].status == outcome
    assert len(run.exchange.sent) == 2


def test_busy_answer_is_tried_again_with_the_same_id(tmp_path):
    run = Run(tmp_path, *GAME)
    run.exchange.trouble = [Answer(429, {})]
    assert run.step(START + 5)[70].status == "waiting"
    assert len({b["client_order_id"] for b in run.exchange.sent}) == 2 and len(run.exchange.book) == 2


def test_crash_right_after_sending_does_not_order_twice(tmp_path, monkeypatch):
    run = Run(tmp_path, *GAME)
    accept = run.exchange.accept

    def crash(body):
        accept(body)
        raise KeyboardInterrupt

    monkeypatch.setattr(run.exchange, "accept", crash)
    with pytest.raises(KeyboardInterrupt):
        run.step(START + 5)
    monkeypatch.undo()
    with (tmp_path / "orders.jsonl").open("a") as fh:
        fh.write('{"type":"sta')      # and the last line was cut off
    run.restart()
    assert run.step(START + 60)[70].status == "waiting"
    assert len(run.exchange.sent) == 1
    run.restart()
    assert run.orders[70].status == "waiting"


def test_refused_key_stops_the_program(tmp_path):
    run = Run(tmp_path, *GAME)
    run.exchange.trouble = [Answer(403, {"error": {"code": "permission_denied"}})]
    with pytest.raises(AccessRefused):
        run.step(START + 5)
    assert len(run.exchange.sent) == 1


def test_an_order_that_differs_from_ours_is_canceled_and_stops_the_program(game):
    order = game.exchange.at(70)
    order["outcome_side"] = "no"
    with pytest.raises(live.Halt):
        game.step(START + 60)
    assert order["status"] == "canceled" and len(game.exchange.sent) == 2
    game.restart()
    assert game.test.cancel_waiting() == 0
    assert game.exchange.at(80)["status"] == "canceled"


# ── Your own positions ───────────────────────────────────────────────────────

@pytest.mark.parametrize("ticker", [A, "KXNBAGAME-X-B"])
def test_a_game_you_already_hold_is_left_alone(tmp_path, ticker):
    run = Run(tmp_path, *GAME)
    run.exchange.held = {ticker: "-3.00"}
    run.step(START + 5)
    assert not run.exchange.sent and "skipped, own position: 1" in run.report()


def test_waiting_orders_are_taken_back_if_you_buy_the_other_side(game):
    game.exchange.held = {A: "5.00"}
    assert game.step(START + 60)[70].status == "waiting"
    game.exchange.held = {A: "-5.00"}
    assert {o.status for o in game.step(START + 120).values()} == {"canceled"}
    game.settle(0, 1.0, START + 9000)
    assert "not compared, canceled before the end: 1" in game.report()


def test_cancel_takes_back_only_orders_of_this_test(game):
    mine = game.exchange.accept({"client_order_id": "by-hand", "ticker": A, "side": "bid", "price": "0.5000"})
    game.exchange.fill(80)
    assert game.test.cancel_waiting() == 0
    assert mine["status"] == "resting" and game.orders[70].status == "canceled" and game.orders[80].status == "filled"


# ── Real fills against price fills ───────────────────────────────────────────

def test_only_kalshi_decides_what_filled(game):
    game.kalshi.candles[A] = [candle(START + 600, ask_low=0.65)]
    game.exchange.fill(80)
    orders = game.step(START + 700)
    assert orders[70].price_fill == orders[80].price_fill == START + 600
    assert (orders[70].status, orders[80].status) == ("waiting", "filled")
    game.settle(0, 1.0, START + 9000)
    text = game.report()
    assert "says 1 filled, ours really did in 0 of those" in text and "filled by price only: 1, won 1" in text
    assert "100.0% of 1, against 83.2%" in text and "+19.6c per contract" in text


def test_time_with_a_dropped_zero_does_not_hold_up_the_program(game):
    order = game.exchange.at(70)
    order.update(status="canceled", last_update_time="2026-12-29T21:12:38.46444Z")
    assert game.step(START + 120)[70].status == "canceled"


def test_loser_counts_as_filled_by_price_and_lost_money_is_booked(game):
    game.exchange.fill(70)
    game.exchange.fill(80)
    orders = game.settle(0, 0.0, START + 9000)
    assert [orders[p].end["profit_cents"] for p in ORDER_PRICES] == [-70.37, -80.37]
    assert orders[70].price_fill == START + 9000
    game.restart()
    assert game.test.book.net_cents == -150.74 and not game.test.book.open


def test_part_of_a_contract(game):
    game.exchange.fill(70, count="0.40", fee="0.0015")
    order = game.step(START + 60)[70]
    assert (order.status, order.filled, order.cost_cents) == ("waiting", 0.4, 71)
    assert game.settle(0, 1.0, START + 9000)[70].end["profit_cents"] == pytest.approx(0.4 * 30 - 0.15)


def test_a_game_is_not_closed_while_its_order_still_looks_open(game):
    game.kalshi.settle(0, 1.0, iso(START + 9000))
    assert game.step(START + 9100)[70].end is None
    for order in game.exchange.book.values():
        game.exchange.change(order, status="canceled")
    assert game.step(START + 9200)[70].end["profit_cents"] == 0


# ── Starting it ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("answer, started", [("YES", True), ("yes", False), ("", False)])
def test_needs_a_typed_yes(tmp_path, capsys, answer, started):
    assert live.confirm(live.Book(tmp_path, 2500), "cash", lambda _: answer) is started
    assert "can lose at most $25.00" in capsys.readouterr().out


@pytest.mark.parametrize("error, saved", [
    (KeyboardInterrupt(), "stopped with Ctrl+C"),
    (live.Halt("Kalshi shows a different order"), "STOPPED: Kalshi shows a different order."),
    (AccessRefused("no key"), "STOPPED: no key."),
    (TypeError("bad answer"), "TypeError: bad answer"),
])
def test_why_it_stopped_is_saved(game, monkeypatch, capsys, error, saved):
    def fail():
        raise error

    monkeypatch.setattr(live, "live_dir", lambda: game.folder)
    monkeypatch.setattr(live, "confirm", lambda *_: True)
    monkeypatch.setattr(live, "LiveTest", lambda *_: game.test)
    monkeypatch.setattr(live, "cash_lines", lambda *_: "cash: $123")
    monkeypatch.setattr(game.test, "follow_orders", fail)
    with pytest.raises((KeyboardInterrupt, SystemExit, TypeError)):
        live.run(2500, game.exchange, 0)
    log = (game.folder / "log.txt").read_text(encoding="utf-8")
    assert "started" in log and saved in log and "2 orders are still waiting" in log
    assert "$123" not in log
    assert "2 orders are still waiting" in capsys.readouterr().out
    assert len(game.exchange.sent) == 2


def test_log_keeps_messages_of_shared_code_and_a_bad_file_does_not_stop_it(tmp_path, capsys):
    with live.saved_output(tmp_path):
        print("[favorites] GAME: TimeoutError()")
    log = (tmp_path / "log.txt").read_text(encoding="utf-8")
    assert "GAME: TimeoutError()" in log and "finished" in log
    (tmp_path / "log.txt").unlink()
    (tmp_path / "log.txt").mkdir()      # cannot be written
    with live.saved_output(tmp_path):
        print("still running")
    assert "still running" in capsys.readouterr().out


def test_long_log_is_set_aside_at_the_next_start(tmp_path, monkeypatch):
    monkeypatch.setattr(live, "LOG_LIMIT", 10)
    (tmp_path / "log.txt").write_text("older messages")
    with live.saved_output(tmp_path):
        pass
    assert (tmp_path / "log.old.txt").read_text() == "older messages"
    assert "started" in (tmp_path / "log.txt").read_text()


def test_an_answer_cut_short_is_tried_again(capsys):
    def cut_short():
        raise http.client.IncompleteRead(b"{")

    assert live.attempt(cut_short) is False
    assert "IncompleteRead" in capsys.readouterr().out


def test_demo_check_passes_on_a_working_exchange(monkeypatch, capsys):
    exchange = Exchange([START])
    real = exchange._once
    monkeypatch.setattr(exchange, "cash", lambda: {0: 100.0})

    def once(method, path, params, body):
        if path == "/markets":
            return Answer(200, {"markets": [market(A, 0.40, 0.42)]})
        answer = real(method, path, params, body)
        for order in answer.data.get("orders", []):
            order["remaining_count_fp"] = "1.00"
        return answer

    monkeypatch.setattr(exchange, "_once", once)
    live.demo_check(exchange)
    assert [(b["side"], b["price"]) for b in exchange.sent] == [("bid", "0.0100"), ("ask", "0.9900")]
    assert "All good" in capsys.readouterr().out


def test_signed_request_and_wrong_clock_over_http(monkeypatch):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    monkeypatch.setenv("KALSHI_DEMO_API_KEY_ID", "key")
    monkeypatch.setenv("KALSHI_DEMO_PRIVATE_KEY_B64", base64.b64encode(key).decode())
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            seen.append((self.path, self.headers["KALSHI-ACCESS-KEY"], int(self.headers["KALSHI-ACCESS-TIMESTAMP"]), body))
            self.send_response_only(401 if len(seen) == 1 else 201)
            self.send_header("Date", "Sun, 27 Dec 2026 12:00:00 GMT")
            self.end_headers()
            self.wfile.write(b'{"order_id":"k1"}')

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    client = OrderClient("demo", CredentialManager("demo"))
    client._base = f"http://127.0.0.1:{server.server_port}/trade-api/v2"
    sent = client.buy(A, "yes", 70, "id-1")
    server.shutdown()
    assert (sent.outcome, sent.order_id) == ("placed", "k1")
    assert [(path, key) for path, key, *_ in seen] == [("/trade-api/v2" + CREATE, "key")] * 2
    assert abs(seen[1][2] / 1000 - datetime(2026, 12, 27, 12, tzinfo=timezone.utc).timestamp()) < 30
    assert seen[0][3] == seen[1][3] and json.loads(seen[0][3])["client_order_id"] == "id-1"


def test_program_has_no_way_to_sell_or_to_buy_more():
    source = Path(live.__file__).read_text(encoding="utf-8")
    client = Path(OrderClient.__module__.replace(".", "/") + ".py")
    client = (Path(live.__file__).resolve().parent.parent / client).read_text(encoding="utf-8")
    assert client.count('"POST"') == 1 and 'action="buy"' in client and "contracts=1," in client
    assert not re.search(r"action\s*=\s*.sell|contracts\s*=\s*[^1]", client + source)
