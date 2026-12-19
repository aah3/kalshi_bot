import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from trading.kalshi_order_v2 import (
    build_create_order_v2_body,
    legacy_book_side,
    parse_create_order_v2_response,
    should_post_only,
    should_track_as_open_order,
    yes_price_cents_from_legacy,
)


def test_legacy_book_side_mapping():
    assert legacy_book_side("buy", "yes") == "bid"
    assert legacy_book_side("sell", "yes") == "ask"
    assert legacy_book_side("buy", "no") == "ask"
    assert legacy_book_side("sell", "no") == "bid"


def test_yes_price_cents_from_legacy_no_side():
    assert yes_price_cents_from_legacy(side="no", no_price=90) == 10
    assert yes_price_cents_from_legacy(side="yes", yes_price=25) == 25


def test_build_create_order_v2_body_buy_yes_market():
    body = build_create_order_v2_body(
        ticker="KXTEST",
        client_order_id="abc",
        action="buy",
        side="yes",
        contracts=1,
        time_in_force="immediate_or_cancel",
        yes_price=10,
    )
    assert body["side"] == "bid"
    assert body["count"] == "1.00"
    assert body["price"] == "0.1000"
    assert body["time_in_force"] == "immediate_or_cancel"
    assert body["self_trade_prevention_type"] == "taker_at_cross"


def test_build_create_order_v2_body_buy_no_hedge():
    body = build_create_order_v2_body(
        ticker="KXTEST",
        client_order_id="abc",
        action="buy",
        side="no",
        contracts=2,
        time_in_force="good_till_canceled",
        no_price=65,
    )
    assert body["side"] == "ask"
    assert body["price"] == "0.3500"


def test_build_create_order_v2_body_fractional_count():
    body = build_create_order_v2_body(
        ticker="KXTEST",
        client_order_id="abc",
        action="sell",
        side="no",
        contracts=0.69,
        time_in_force="immediate_or_cancel",
        no_price=40,
    )
    assert body["count"] == "0.69"
    assert body["side"] == "bid"
    assert body["price"] == "0.6000"


def test_parse_create_order_v2_response_top_level():
    order = parse_create_order_v2_response(
        {
            "order_id": "oid-1",
            "client_order_id": "cid-1",
            "fill_count": "1.00",
            "remaining_count": "0.00",
            "ts_ms": 123,
        }
    )
    assert order["order_id"] == "oid-1"
    assert order["status"] == "executed"


def test_parse_create_order_v2_response_legacy_wrapper():
    order = parse_create_order_v2_response(
        {"order": {"order_id": "legacy", "status": "resting"}}
    )
    assert order["order_id"] == "legacy"
    assert order["status"] == "resting"


def test_should_post_only_false_for_stop_loss_gtc():
    assert should_post_only("limit", "gtc", {"phase": "stop_loss"}) is False
    assert should_post_only("limit", "good_till_canceled", {"post_only": False}) is False
    assert should_post_only("market", "gtc", {"phase": "hedge"}) is False


def test_should_post_only_true_for_resting_hedge_and_entry():
    assert should_post_only("limit", "gtc", {"phase": "hedge"}) is True
    assert should_post_only("limit", "good_till_canceled", {"phase": "entry"}) is True
    assert should_post_only("limit", "ioc", {"phase": "entry"}) is False


def test_should_track_as_open_order():
    canceled = parse_create_order_v2_response(
        {"order_id": "c1", "fill_count": "0.00", "remaining_count": "0.00"}
    )
    executed = parse_create_order_v2_response(
        {"order_id": "e1", "fill_count": "1.00", "remaining_count": "0.00"}
    )
    resting = parse_create_order_v2_response(
        {"order_id": "r1", "fill_count": "0.00", "remaining_count": "1.00"}
    )
    assert canceled["status"] == "canceled"
    assert should_track_as_open_order(canceled) is False
    assert should_track_as_open_order(executed) is False
    assert should_track_as_open_order(resting) is True
    assert should_track_as_open_order({"order_id": "legacy"}) is True
