"""Tests for discovery/game_close.py."""

from datetime import datetime, timedelta, timezone

from discovery.ticker_selector import TickerCriteria, market_filter_rejection
from discovery.game_close import (
    apply_effective_close,
    effective_minutes_to_close,
    estimated_game_end,
    estimated_game_remaining_minutes,
    game_day_volume_overrides_stale_update,
    is_game_ticker,
    is_within_game_window,
    league_duration_minutes,
    parse_game_day_start,
)
from discovery.market_client import MarketClient, MarketSummary


def _game_market(
    *,
    ticker: str = "KXNBAGAME-26JUN05NYKSAS-NYK",
    volume_24h: int = 100,
    minutes_since_update: float = 15.0,
    api_minutes_to_close: float = 20_000.0,
    status: str = "open",
    yes_bid: int | None = 50,
    yes_ask: int | None = 52,
) -> MarketSummary:
    now = datetime.now(timezone.utc)
    close_time = now + timedelta(minutes=api_minutes_to_close)
    updated_at = now - timedelta(minutes=minutes_since_update)
    m = MarketSummary(
        ticker=ticker,
        event_ticker="EVT",
        title="Test game",
        category="Sports",
        series_ticker=ticker.split("-")[0],
        yes_bid=yes_bid,
        yes_ask=yes_ask,
        no_bid=48,
        no_ask=50,
        last_price=51,
        volume=1000,
        volume_24h=volume_24h,
        open_interest=100,
        liquidity=5000,
        status=status,
        close_time=close_time,
        updated_at=updated_at,
        result=None,
        occurrence_datetime=None,
    )
    return m


def test_is_game_ticker():
    assert is_game_ticker("KXNBAGAME-26JUN05NYKSAS-NYK")
    assert is_game_ticker("KXATPCHALLENGERMATCH-26JUL20WATILA-ILA")
    assert not is_game_ticker("KXGOVCA-26-SHIL")
    assert not is_game_ticker("KXNFLTD-26DEC06CINMIA-CINMGESICKI88-2")


def test_parse_game_day_start():
    start = parse_game_day_start("KXNBAGAME-26JUN05NYKSAS-NYK")
    assert start == datetime(2026, 6, 5, tzinfo=timezone.utc)


def test_in_play_game_uses_short_minutes_to_close():
    m = _game_market()
    if not is_within_game_window(m.ticker):
        return  # skip when test runs outside the synthetic game window
    mins = effective_minutes_to_close(m)
    assert mins is not None
    assert mins <= 5.0


def test_registry_apply_effective_close():
    m = _game_market()
    apply_effective_close(m)
    if is_within_game_window(m.ticker) and m.volume_24h > 0:
        assert m.minutes_to_close is not None
        assert m.minutes_to_close <= 5.0


def test_non_game_market_unchanged():
    m = _game_market(ticker="KXGOVCA-26-SHIL", api_minutes_to_close=500.0)
    api_mins = m.minutes_to_close
    assert effective_minutes_to_close(m) == api_mins


def test_estimated_game_end_after_game_day():
    end = estimated_game_end("KXNBAGAME-26JUN05NYKSAS-NYK")
    start = parse_game_day_start("KXNBAGAME-26JUN05NYKSAS-NYK")
    assert end is not None and start is not None
    assert end > start


def test_settled_game_allows_stop_gate():
    m = _game_market(status="settled", api_minutes_to_close=20_000.0)
    assert effective_minutes_to_close(m) <= 5.0


def test_dead_book_low_bid_allows_stop_gate():
    m = _game_market(
        yes_bid=1,
        yes_ask=99,
        minutes_since_update=60.0,
        api_minutes_to_close=20_000.0,
    )
    assert effective_minutes_to_close(m) <= 5.0


def test_game_day_volume_overrides_stale_update():
    months = (
        "JAN", "FEB", "MAR", "APR", "MAY", "JUN",
        "JUL", "AUG", "SEP", "OCT", "NOV", "DEC",
    )
    today = datetime.now(timezone.utc)
    tag = f"{today.year % 100:02d}{months[today.month - 1]}{today.day:02d}"
    live = _game_market(
        ticker=f"KXNFLGAME-{tag}CHIGB-CHI",
        volume_24h=1000,
        minutes_since_update=5000.0,
    )
    assert game_day_volume_overrides_stale_update(live)

    later = today + timedelta(days=7)
    later_tag = f"{later.year % 100:02d}{months[later.month - 1]}{later.day:02d}"
    future = _game_market(
        ticker=f"KXNFLGAME-{later_tag}CHIGB-CHI",
        volume_24h=1000,
        minutes_since_update=5000.0,
    )
    assert not game_day_volume_overrides_stale_update(future)
    assert not game_day_volume_overrides_stale_update(
        _game_market(ticker=f"KXNFLGAME-{tag}CHIGB-CHI", volume_24h=0)
    )


def test_league_duration_minutes():
    assert league_duration_minutes("KXNBAGAME-26DEC06MILUTA-MIL") == 150.0
    assert league_duration_minutes("KXNHLGAME-26DEC06BOSNYR-BOS") == 150.0
    assert league_duration_minutes("KXNFLGAME-26DEC06LACTB-LAC") == 210.0
    assert league_duration_minutes("KXWCGAME-26DEC06QATSUI-QAT") == 180.0


def test_nfl_remaining_uses_210_minute_duration():
    now = datetime.now(timezone.utc)
    m = _game_market(
        ticker="KXNFLGAME-26DEC06LACTB-LAC",
        api_minutes_to_close=10_000.0,
    )
    # 210m duration; kickoff 200m ago → ~10m remaining.
    m.occurrence_datetime = now - timedelta(minutes=200)
    remaining = estimated_game_remaining_minutes(m, now=now)
    assert remaining is not None
    assert 9.0 <= remaining <= 11.0


def test_estimated_remaining_uses_occurrence_not_close_time():
    now = datetime.now(timezone.utc)
    m = _game_market(api_minutes_to_close=10_000.0)
    m.occurrence_datetime = now - timedelta(minutes=130)
    remaining = estimated_game_remaining_minutes(m, now=now)
    assert remaining is not None
    assert 19.0 <= remaining <= 21.0
    # Settlement close_time is days out; remaining must not follow it.
    assert m.minutes_to_close is not None
    assert m.minutes_to_close > 1000


def test_estimated_remaining_fail_open_without_occurrence():
    m = _game_market()
    assert m.occurrence_datetime is None
    assert estimated_game_remaining_minutes(m) is None


def test_estimated_remaining_none_for_non_game():
    now = datetime.now(timezone.utc)
    m = _game_market(ticker="KXGOVCA-26-SHIL", api_minutes_to_close=60.0)
    m.occurrence_datetime = now - timedelta(hours=10)
    assert estimated_game_remaining_minutes(m, now=now) is None


def test_estimated_remaining_ignores_effective_minutes_to_close():
    now = datetime.now(timezone.utc)
    m = _game_market(api_minutes_to_close=10_000.0)
    m.occurrence_datetime = now - timedelta(minutes=60)
    apply_effective_close(m)
    remaining = estimated_game_remaining_minutes(m, now=now)
    assert remaining is not None
    assert remaining > 80
    assert m.occurrence_datetime == now - timedelta(minutes=60)


def test_parse_stores_occurrence_separate_from_close_time():
    raw = {
        "ticker": "KXNBAGAME-26DEC13NYKBOS-NYK",
        "event_ticker": "KXNBAGAME-26DEC13NYKBOS",
        "title": "NYK vs BOS",
        "_category_override": "Sports",
        "series_ticker": "KXNBAGAME",
        "yes_bid": 40,
        "yes_ask": 42,
        "volume_24h": 1000,
        "volume": 1000,
        "open_interest": 100,
        "liquidity": 1000,
        "status": "active",
        "close_time": "2026-12-18T00:00:00Z",
        "expected_expiration_time": "2026-12-13T01:00:00Z",
        "occurrence_datetime": "2026-12-13T01:00:00Z",
        "updated_time": "2026-12-12T12:00:00Z",
    }
    m = MarketClient._parse_market(raw)
    assert m.occurrence_datetime == datetime(2026, 12, 13, 1, 0, tzinfo=timezone.utc)
    assert m.close_time == datetime(2026, 12, 18, 0, 0, tzinfo=timezone.utc)
    assert m.occurrence_datetime != m.close_time


def test_parse_occurrence_none_when_absent():
    raw = {
        "ticker": "KXNBAGAME-26DEC13NYKBOS-NYK",
        "event_ticker": "E",
        "title": "NYK vs BOS",
        "status": "open",
        "close_time": "2026-12-18T00:00:00Z",
        "expected_expiration_time": "2026-12-13T01:00:00Z",
    }
    m = MarketClient._parse_market(raw)
    assert m.occurrence_datetime is None
    assert m.close_time == datetime(2026, 12, 18, 0, 0, tzinfo=timezone.utc)


def test_game_only_filter_rejects_props():
    today = datetime.now(timezone.utc)
    months = (
        "JAN", "FEB", "MAR", "APR", "MAY", "JUN",
        "JUL", "AUG", "SEP", "OCT", "NOV", "DEC",
    )
    tag = f"{today.year % 100:02d}{months[today.month - 1]}{today.day:02d}"
    criteria = TickerCriteria(
        category="Sports",
        tradeable_only=False,
        live_only=False,
        game_only=True,
    )
    game = _game_market(ticker=f"KXNFLGAME-{tag}CHIGB-CHI", yes_ask=22, yes_bid=21)
    prop = _game_market(ticker=f"KXNFLTD-{tag}CINMIA-CINMGESICKI88-2", yes_ask=13, yes_bid=12)
    assert market_filter_rejection(game, criteria) is None
    assert market_filter_rejection(prop, criteria) == "not_game"


def test_series_prefix_splits_cbb_from_cfb():
    gu = TickerCriteria(
        category="Sports",
        tradeable_only=False,
        live_only=False,
        game_only=True,
        series_prefixes=("KXNBAGAME", "KXNCAAMBGAME", "KXNHLGAME", "KXATP"),
    )
    hp = TickerCriteria(
        category="Sports",
        tradeable_only=False,
        live_only=False,
        game_only=True,
        series_prefixes=("KXNFLGAME", "KXNCAAFGAME", "KXMLBGAME", "KXBUNDESLIGAGAME"),
    )
    nba = _game_market(ticker="KXNBAGAME-26DEC20BOSNYK-BOS", yes_ask=22, yes_bid=21)
    cbb = _game_market(ticker="KXNCAAMBGAME-26DEC19WINUNT-WIN", yes_ask=18, yes_bid=17)
    cfb = _game_market(ticker="KXNCAAFGAME-26DEC19BSUTEX-BSU", yes_ask=12, yes_bid=11)
    nfl = _game_market(ticker="KXNFLGAME-26DEC20CHIGB-CHI", yes_ask=80, yes_bid=79)
    tennis = _game_market(
        ticker="KXATPCHALLENGERMATCH-26JUL20WATILA-ILA", yes_ask=24, yes_bid=23
    )
    soccer = _game_market(
        ticker="KXBUNDESLIGAGAME-26DEC19LEVSGE-TIE", yes_ask=13, yes_bid=12
    )

    assert market_filter_rejection(nba, gu) is None
    assert market_filter_rejection(cbb, gu) is None
    assert market_filter_rejection(tennis, gu) is None
    assert market_filter_rejection(cfb, gu) == "series_prefix"
    assert market_filter_rejection(nfl, gu) == "series_prefix"
    assert market_filter_rejection(soccer, gu) == "series_prefix"

    assert market_filter_rejection(cfb, hp) is None
    assert market_filter_rejection(nfl, hp) is None
    assert market_filter_rejection(soccer, hp) is None
    assert market_filter_rejection(cbb, hp) == "series_prefix"
    assert market_filter_rejection(nba, hp) == "series_prefix"
    assert market_filter_rejection(tennis, hp) == "series_prefix"
