"""Practice-only parlay pricer: pricing, scoring, recording, and that it cannot trade."""

from __future__ import annotations

import ast
import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest
import websockets

from discovery import parlay_shadow as ps
from tools import parlay_shadow as tool

ROOT = Path(__file__).resolve().parent.parent
LAL = "KXNBAGAME-26DEC25LALBOS-LAL"
KC = "KXNFLGAME-26DEC25KCDEN-KC"


def _legs(*pairs):
    return [{"market_ticker": t, "event_ticker": t.rsplit("-", 1)[0], "side": s} for t, s in pairs]


def _rfq(rfq_id="r1", legs=None):
    return {
        "id": rfq_id,
        "creator_id": "someone",
        "market_ticker": "KXMVE-1",
        "created_ts": "2026-12-25T18:00:00Z",
        "contracts_fp": "10.00",
        "mve_selected_legs": _legs((LAL, "yes"), (KC, "no")) if legs is None else legs,
    }


def _ticker(ticker, bid, ask):
    return {"type": "ticker", "msg": {"market_ticker": ticker, "yes_bid_dollars": bid, "yes_ask_dollars": ask}}


class FakeClient:
    def __init__(self, markets=(), trades=()):
        self._markets, self._trades, self.asked = list(markets), list(trades), []

    async def markets(self, tickers):
        self.asked.append(list(tickers))
        return [m for m in self._markets if m["ticker"] in tickers]

    async def get(self, path, **params):
        assert path == "/markets/trades"
        return {"trades": self._trades}


# ── It cannot trade ──────────────────────────────────────────────────────────

def test_code_has_no_way_to_send_quotes_or_orders():
    for name in ("tools/parlay_shadow.py", "discovery/parlay_shadow.py"):
        tree = ast.parse((ROOT / name).read_text(encoding="utf-8"))
        called = {n.func.attr for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
        assert not called & {"post", "put", "patch", "delete", "request", "ws_connect"}
        modules = {n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        modules |= {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        assert not any(m.split(".")[0] in {"execution", "trading", "orchestration"} for m in modules)
        paths = [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)]
        assert not any(p.startswith(("/communications", "/portfolio")) for p in paths)


def test_stream_messages_are_subscriptions_only():
    sent = tool.subscriptions()
    assert {m["cmd"] for m in sent} == {"subscribe"}
    assert [m["params"]["channels"] for m in sent] == [["communications"], ["ticker"]]


# ── Pricing ──────────────────────────────────────────────────────────────────

def test_skips_legs_from_the_same_game():
    same = _legs((LAL, "yes"), ("KXNBATOTAL-26DEC25LALBOS-220", "yes"))
    assert ps.skip_reason(same) == "same_game"
    assert ps.skip_reason(_legs((LAL, "yes"))) == "leg_count"
    assert ps.skip_reason(_legs((LAL, "yes"), (KC, "maybe"))) == "bad_leg"
    assert ps.skip_reason(_legs((LAL, "yes"), (KC, "no"))) is None


def test_no_side_flips_the_book():
    assert ps.side_prices(0.60, 0.62, "yes") == (0.60, 0.62)
    assert ps.side_prices(0.60, 0.62, "no") == pytest.approx((0.38, 0.40))
    assert ps.side_prices(0.0, 1.0, "yes") is None  # empty book


def test_quote_rounds_up_to_a_tenth_of_a_cent():
    assert ps.quote_price(0.25, 0.0) == pytest.approx(0.25)
    assert ps.quote_price(0.2501, 0.0) == pytest.approx(0.251)
    assert ps.quote_price(0.20, 0.10) == pytest.approx(0.22)


def test_first_sale_ignores_cash_outs_and_later_trades():
    at = datetime(2026, 12, 25, 18, 0, tzinfo=timezone.utc)
    trade = lambda t, side, p: {"created_time": t, "taker_outcome_side": side, "yes_price_dollars": p}
    trades = [
        trade("2026-12-25T21:00:00Z", "yes", "0.9000"),
        trade("2026-12-25T18:00:09Z", "yes", "0.2600"),
        trade("2026-12-25T18:00:05Z", "yes", "0.2500"),
        trade("2026-12-25T18:00:02Z", "no", "0.1000"),
        trade("2026-12-25T17:59:00Z", "yes", "0.0500"),
    ]
    assert ps.first_sale(trades, at) == 0.25
    assert ps.first_sale(trades[:1], at) is None


# ── Scoring ──────────────────────────────────────────────────────────────────

def _sale(day="d1", fair=0.20, recheck=0.20, paid=0.25, payout=0.0):
    return ps.Sale(day, fair, recheck, paid, payout)


def test_we_are_paid_our_price_not_the_winners():
    r = ps.score([_sale()], 0.10)
    assert (r.wins, r.avg_quote) == (1, pytest.approx(0.22))
    assert r.net_per_contract == pytest.approx(0.22 - 0.035 * 0.22 * 0.78)
    assert r.return_on_capital == pytest.approx(r.net_per_contract / 0.78)
    assert r.error is None


def test_matching_the_price_paid_is_not_a_win():
    assert ps.score([_sale(paid=0.20)], 0.0).wins == 0


def test_last_look_drops_wins_the_legs_moved_past():
    moved = [_sale(recheck=0.30)]
    assert ps.score(moved, 0.02).wins == 1
    assert ps.score(moved, 0.02, last_look=True).wins == 0


def test_error_needs_five_days():
    sales = [_sale(day=f"d{i}", payout=float(i == 0)) for i in range(5)]
    assert ps.score(sales[:4], 0.0).error is None
    assert ps.score(sales, 0.0).error > 0


# ── Recording ────────────────────────────────────────────────────────────────

def _records(folder):
    return [json.loads(line) for p in folder.glob("requests-*.jsonl") for line in p.read_text().splitlines()]


def test_records_prices_then_rechecks(tmp_path):
    async def run():
        rec = tool.Recorder(FakeClient(), recheck_seconds=0.05, out_dir=tmp_path)
        rec.handle(json.dumps(_ticker(LAL, "0.6000", "0.6200")))
        rec.handle(json.dumps(_ticker(KC, "0.7000", "0.7200")))
        rec.handle(json.dumps({"type": "rfq_created", "msg": _rfq()}))
        await asyncio.sleep(0.01)
        rec.handle(json.dumps(_ticker(LAL, "0.8000", "0.8200")))
        await rec.finish()

    asyncio.run(run())
    (row,) = _records(tmp_path)
    assert row["prices"] == [[0.60, 0.62], [0.28, 0.30]]
    assert row["recheck"] == [[0.80, 0.82], [0.28, 0.30]]
    assert row["looked_up"] == 0
    assert "someone" not in json.dumps(row)


def test_looks_up_legs_the_stream_has_not_sent(tmp_path):
    client = FakeClient([{"ticker": KC, "yes_bid_dollars": "0.7000", "yes_ask_dollars": "0.7200"}])

    async def run():
        rec = tool.Recorder(client, recheck_seconds=0, out_dir=tmp_path)
        rec.handle(json.dumps(_ticker(LAL, "0.6000", "0.6200")))
        rec.handle(json.dumps({"type": "rfq_created", "msg": _rfq()}))
        await rec.finish()

    asyncio.run(run())
    assert client.asked == [[KC]]
    assert _records(tmp_path)[0]["looked_up"] == 1


def test_lookup_does_not_replace_a_newer_live_price():
    board = tool.PriceBoard()
    board.update(_ticker(LAL, "0.60", "0.62")["msg"], at=10.0)
    board.update({"ticker": LAL, "yes_bid_dollars": "0.50", "yes_ask_dollars": "0.52"}, at=9.0)
    assert board.get(LAL) == (0.60, 0.62)


def test_per_minute_limit_and_skips(tmp_path, monkeypatch):
    monkeypatch.setattr(tool.time, "time", lambda: 1_000_000.0)

    async def run():
        rec = tool.Recorder(FakeClient(), per_minute=2, recheck_seconds=0, out_dir=tmp_path)
        rec.handle(json.dumps(_ticker(LAL, "0.60", "0.62")))
        rec.handle(json.dumps(_ticker(KC, "0.70", "0.72")))
        for i in range(5):
            rec.handle(json.dumps({"type": "rfq_created", "msg": _rfq(f"r{i}")}))
        rec.handle(json.dumps({"type": "rfq_created", "msg": _rfq(legs=[])}))
        await rec.finish()
        return rec.counts

    counts = asyncio.run(run())
    assert (counts["seen"], counts["priceable"], counts["recorded"]) == (6, 5, 2)
    assert counts["skip_not_parlay"] == 1


def test_stops_when_kalshi_refuses_the_stream(tmp_path):
    rec = tool.Recorder(FakeClient(), out_dir=tmp_path)
    with pytest.raises(tool.RefusedError):
        rec.handle(json.dumps({"id": 1, "type": "error", "msg": {"code": 9, "msg": "Authentication required"}}))


def test_stream_over_a_real_socket(tmp_path, monkeypatch):
    """Connect, sign, subscribe, record, against a local stand-in for Kalshi."""
    got = []

    class Creds:
        def sign_request(self, method, path):
            assert (method, path) == ("GET", "/trade-api/ws/v2")
            return {"KALSHI-ACCESS-KEY": "k"}

    async def server(ws, *_):
        for _ in range(2):
            got.append(json.loads(await ws.recv()))
        for message in (_ticker(LAL, "0.60", "0.62"), _ticker(KC, "0.70", "0.72"), {"type": "rfq_created", "msg": _rfq()}):
            await ws.send(json.dumps(message))
        await asyncio.sleep(0.2)

    async def run():
        async with websockets.serve(server, "127.0.0.1", 0) as srv:
            port = list(srv.sockets)[0].getsockname()[1]
            monkeypatch.setattr(tool.config, "PROD_WS_URL", f"ws://127.0.0.1:{port}")
            rec = tool.Recorder(FakeClient(), recheck_seconds=0, out_dir=tmp_path)
            with pytest.raises(websockets.exceptions.ConnectionClosed):
                await tool._stream(rec, Creds())
            await rec.finish()

    asyncio.run(run())
    assert got == tool.subscriptions()
    assert len(_records(tmp_path)) == 1


# ── Report ───────────────────────────────────────────────────────────────────

def _request(rfq_id="r1", at="2026-12-25T18:00:00Z", market="KXMVE-1"):
    return {"rfq_id": rfq_id, "market_ticker": market, "requested_at": at,
            "prices": [[0.49, 0.51], [0.39, 0.41]], "recheck": None, "priced_ms": 12}


def test_outcomes_wait_for_settlement():
    sale = {"created_time": "2026-12-25T18:00:05Z", "taker_outcome_side": "yes", "yes_price_dollars": "0.2500"}
    market = {"ticker": "KXMVE-1", "status": "active", "settlement_value_dollars": None, "volume_fp": "5.00"}
    assert asyncio.run(tool.fetch_outcomes(FakeClient([market], [sale]), [_request()], {})) == []
    market.update(status="finalized", settlement_value_dollars="0.0000")
    fresh = asyncio.run(tool.fetch_outcomes(FakeClient([market], [sale]), [_request()], {}))
    assert fresh == [{"rfq_id": "r1", "paid": 0.25, "payout": 0.0}]
    assert asyncio.run(tool.fetch_outcomes(FakeClient([market], [sale]), [_request()], {"r1": fresh[0]})) == []


def test_repeat_requests_for_one_sale_count_once():
    requests = [_request("r1"), _request("r2", at="2026-12-25T18:00:03Z")]
    outcomes = {r["rfq_id"]: {"rfq_id": r["rfq_id"], "paid": 0.25, "payout": 0.0} for r in requests}
    assert len(tool.build_sales(requests, outcomes)) == 1


def test_report_text():
    outcomes = {"r1": {"rfq_id": "r1", "paid": 0.25, "payout": 0.0}}
    text = tool.format_report([_request()], outcomes)
    assert "sold: 1" in text and "1 (100%)" in text and "n/a" in text
    assert "Nothing to score yet" in tool.format_report([_request()], {})
