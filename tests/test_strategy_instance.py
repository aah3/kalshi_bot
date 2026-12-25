"""Tests for StrategyInstance schema, loader, adapter, and universe diff."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from orchestration.strategy_instance import (
    StrategyInstanceError,
    load_strategy_instance,
    parse_strategy_instance,
)
from orchestration.instance_adapter import (
    build_strategy_kwargs,
    criteria_from_instance,
)
from orchestration.universe_manager import UniverseManager
from strategy.green_up_strategy import GreenUpStrategy, PositionState
from strategy.position_limits import ticker_is_protected


def _minimal_gu(**overrides):
    base = {
        "id": "gu_test",
        "strategy": "green_up",
        "universe": {
            "mode": "discover",
            "refresh_seconds": 60,
            "max_watchlist": 3,
            "discover": {
                "category": "Sports",
                "preset": "green_up",
                "top_n": 3,
                "max_yes_ask": 30,
            },
        },
        "strategy_params": {
            "entry_max": 30,
            "hedge_trigger": 44,
            "hedge_mode": "stake_back",
            "gu_entry_mode": "limit_offset",
            "gu_limit_offset": -2,
            "gu_max_cycles": 0,
        },
        "risk": {"max_concurrent_positions": 2},
        "persistence": {
            "db_path": "test_gu.db",
            "log_file": "test_gu.jsonl",
        },
        "lifecycle": {"on_flat": "keep_running"},
        "runtime": {"quiet": True, "monitor_interval": 30},
    }
    base.update(overrides)
    return base


def test_parse_green_up_instance():
    inst = parse_strategy_instance(_minimal_gu())
    assert inst.id == "gu_test"
    assert inst.strategy == "green_up"
    assert inst.universe.refresh_seconds == 60
    assert inst.universe.max_watchlist == 3
    assert inst.strategy_params["entry_max"] == 30
    assert inst.lifecycle.on_flat == "keep_running"


def test_invalid_risk_scope_rejected():
    data = _minimal_gu()
    data["risk"] = {"scope": "bot_only"}
    try:
        parse_strategy_instance(data)
        assert False, "expected StrategyInstanceError"
    except StrategyInstanceError as exc:
        assert "risk.scope" in str(exc)


def test_unknown_strategy_params_rejected():
    data = _minimal_gu()
    data["strategy_params"]["hp_stake_cents"] = 100
    try:
        parse_strategy_instance(data)
        assert False, "expected StrategyInstanceError"
    except StrategyInstanceError as exc:
        assert "hp_stake_cents" in str(exc)


def test_static_requires_tickers():
    data = _minimal_gu()
    data["universe"] = {"mode": "static", "static_tickers": []}
    try:
        parse_strategy_instance(data)
        assert False, "expected StrategyInstanceError"
    except StrategyInstanceError as exc:
        assert "static_tickers" in str(exc)


def test_load_yaml_and_json_roundtrip():
    data = _minimal_gu()
    with tempfile.TemporaryDirectory() as tmp:
        yaml_path = Path(tmp) / "inst.yaml"
        json_path = Path(tmp) / "inst.json"
        try:
            import yaml
        except ImportError:
            yaml = None
        if yaml is not None:
            yaml_path.write_text(yaml.dump(data), encoding="utf-8")
            loaded = load_strategy_instance(yaml_path)
            assert loaded.id == "gu_test"
            assert loaded.strategy_params["hedge_mode"] == "stake_back"
        json_path.write_text(json.dumps(data), encoding="utf-8")
        loaded_j = load_strategy_instance(json_path)
        assert loaded_j.id == "gu_test"


def test_portfolio_select_by_id():
    portfolio = {
        "instances": [
            _minimal_gu(id="a", enabled=False),
            _minimal_gu(id="b", strategy="high_prob", strategy_params={
                "hp_min_yes_ask": 70,
                "hp_entry_mode": "passive",
            }),
        ]
    }
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "portfolio.json"
        path.write_text(json.dumps(portfolio), encoding="utf-8")
        inst = load_strategy_instance(path, instance_id="b")
        assert inst.id == "b"
        assert inst.strategy == "high_prob"
        # First enabled when no id
        inst2 = load_strategy_instance(path)
        assert inst2.id == "b"


def test_build_strategy_kwargs_and_criteria():
    inst = parse_strategy_instance(_minimal_gu())
    kwargs = build_strategy_kwargs(inst)
    assert kwargs["entry_max"] == 30
    assert kwargs["hedge_mode"] == "stake_back"
    assert kwargs["gu_limit_offset"] == -2

    criteria = criteria_from_instance(inst)
    assert criteria is not None
    assert criteria.category  # resolved
    assert criteria.max_yes_ask == 30
    assert criteria.screener_strategy == "green_up"


def test_example_demo_yaml_loads():
    root = Path(__file__).resolve().parents[1]
    path = root / "config" / "instances" / "gu_sports_underdog.demo.yaml"
    if not path.exists():
        return
    try:
        import yaml  # noqa: F401
    except ImportError:
        return
    inst = load_strategy_instance(path)
    assert inst.id == "gu_sports_underdog"
    assert inst.universe.refresh_seconds == 900
    assert inst.strategy_params["hedge_mode"] == "stake_back"
    assert inst.strategy_params["gu_entry_mode"] == "cross_spread"
    assert inst.universe.discover.live_only is False


def test_example_prod_yaml_loads():
    root = Path(__file__).resolve().parents[1]
    path = root / "config" / "instances" / "gu_sports_underdog.prod.yaml"
    if not path.exists():
        return
    try:
        import yaml  # noqa: F401
    except ImportError:
        return
    inst = load_strategy_instance(path)
    assert inst.id == "gu_sports_underdog_prod"
    assert inst.risk.max_position_cents == 300
    assert inst.risk.max_concurrent_positions == 1
    assert inst.risk.daily_loss_limit_cents == 500
    assert inst.risk.max_drawdown_pct == 0.50
    assert inst.risk.scope == "sleeve"
    assert inst.universe.discover.live_only is True
    assert inst.universe.discover.game_only is True
    assert "KXNCAAMBGAME" in inst.universe.discover.series_prefixes
    assert "KXNCAAFGAME" not in inst.universe.discover.series_prefixes
    assert inst.strategy_params["gu_entry_mode"] == "cross_spread"
    assert inst.persistence.db_path == "data/kalshi_bot_prod_gu_sports.db"
    criteria = criteria_from_instance(inst)
    assert criteria is not None
    assert criteria.game_only is True
    assert "KXNCAAMBGAME" in criteria.series_prefixes
    assert "KXNCAAFGAME" not in criteria.series_prefixes


def test_example_hp_prod_yaml_loads():
    root = Path(__file__).resolve().parents[1]
    path = root / "config" / "instances" / "hp_sports_favorites.prod.yaml"
    if not path.exists():
        return
    try:
        import yaml  # noqa: F401
    except ImportError:
        return
    inst = load_strategy_instance(path)
    assert inst.id == "hp_sports_favorites_prod"
    assert inst.strategy == "high_prob"
    assert inst.risk.max_position_cents == 300
    assert inst.risk.max_concurrent_positions == 1
    assert inst.risk.scope == "sleeve"
    assert inst.persistence.db_path == "data/kalshi_bot_prod_hp_sports.db"
    assert "KXNCAAFGAME" in inst.universe.discover.series_prefixes
    assert "KXNCAAMBGAME" not in inst.universe.discover.series_prefixes
    criteria = criteria_from_instance(inst)
    assert criteria is not None
    assert "KXNFLGAME" in criteria.series_prefixes


def test_hp_prod_yaml_buys_up_to_84c_only():
    from strategy.factory import build_strategy

    root = Path(__file__).resolve().parents[1]
    inst = load_strategy_instance(
        root / "config" / "instances" / "hp_sports_favorites.prod.yaml"
    )
    for ask, enters in ((84, True), (85, False)):
        strat = build_strategy(inst.strategy, ["T"], **build_strategy_kwargs(inst))
        strat.add_watch_ticker("T")
        tick = {"ticker": "T", "best_bid": ask - 1, "best_ask": ask, "spread": 1}
        assert (strat.evaluate(tick) is not None) is enters, ask


def test_runtime_max_minutes_from_yaml():
    data = _minimal_gu()
    data["runtime"] = {"quiet": True, "max_runtime_minutes": 90}
    inst = parse_strategy_instance(data)
    assert inst.runtime.max_runtime_minutes == 90


def test_ticker_is_protected_green_up():
    strat = GreenUpStrategy(entry_max_price=30)
    strat.add_watch_ticker("AAA")
    assert not ticker_is_protected(strat, "AAA")
    pos = strat.get_position("AAA")
    assert pos is not None
    pos.state = PositionState.ENTERED
    assert ticker_is_protected(strat, "AAA")
    pos.state = PositionState.HEDGED
    assert ticker_is_protected(strat, "AAA")
    pos.state = PositionState.SCANNING
    assert not ticker_is_protected(strat, "AAA")
    assert ticker_is_protected(
        strat, "AAA", blotter_open_tickers={"AAA"}
    )


def test_remove_watch_ticker_refuses_entered():
    strat = GreenUpStrategy(entry_max_price=30)
    strat.add_watch_ticker("AAA")
    strat.get_position("AAA").state = PositionState.ENTERED
    assert strat.remove_watch_ticker("AAA") is False
    strat.get_position("AAA").state = PositionState.SCANNING
    assert strat.remove_watch_ticker("AAA") is True
    assert strat.get_position("AAA") is None


def test_universe_diff_drop_if_flat_protects_open():
    inst = parse_strategy_instance(_minimal_gu())
    strat = GreenUpStrategy(entry_max_price=30)
    for t in ("OLD1", "OLD2", "KEEP"):
        strat.add_watch_ticker(t)
    strat.get_position("OLD1").state = PositionState.ENTERED

    ingestor = SimpleNamespace(
        tickers=["OLD1", "OLD2", "KEEP"],
        add_tickers=lambda xs: xs,
        remove_tickers=lambda xs: xs,
    )
    mgr = UniverseManager(
        instance=inst,
        criteria=None,
        strategy=strat,
        ingestor=ingestor,
        watching=["OLD1", "OLD2", "KEEP"],
    )
    diff = mgr.compute_diff(["KEEP", "NEW1", "NEW2"])
    assert "NEW1" in diff.added or "NEW2" in diff.added
    assert "OLD1" in diff.protected
    assert "OLD1" in diff.desired
    assert "OLD2" in diff.dropped


def test_universe_diff_seeds_stopped_parent_leftover():
    inst = parse_strategy_instance(_minimal_gu())
    strat = GreenUpStrategy(entry_max_price=30)
    leftover = "KXNCAAFGAME-26DEC19BSUTEX-BSU"
    blotter = SimpleNamespace(
        live_inventory_summary=lambda: [
            {"ticker": leftover, "trade_id": "T-0039", "status": "stopped"}
        ],
        open_positions_summary=lambda: [],
    )
    ingestor = SimpleNamespace(
        tickers=["HOF"],
        add_tickers=lambda xs: xs,
        remove_tickers=lambda xs: xs,
    )
    mgr = UniverseManager(
        instance=inst,
        criteria=None,
        strategy=strat,
        ingestor=ingestor,
        watching=["HOF"],
        blotter=blotter,
    )
    diff = mgr.compute_diff(["HOF"])
    assert leftover in diff.protected
    assert leftover in diff.added
    assert leftover in diff.desired


def test_universe_diff_seeds_blotter_leftover_not_watching():
    inst = parse_strategy_instance(_minimal_gu())
    strat = GreenUpStrategy(entry_max_price=30)
    for t in ("HOF", "COV", "TIE"):
        strat.add_watch_ticker(t)
    leftover = "KXNCAAFGAME-26DEC19BSUTEX-BSU"
    blotter = SimpleNamespace(
        open_positions_summary=lambda: [
            {"ticker": leftover, "trade_id": "T-0039", "status": "open"}
        ]
    )
    ingestor = SimpleNamespace(
        tickers=["HOF", "COV", "TIE"],
        add_tickers=lambda xs: xs,
        remove_tickers=lambda xs: xs,
    )
    mgr = UniverseManager(
        instance=inst,
        criteria=None,
        strategy=strat,
        ingestor=ingestor,
        watching=["HOF", "COV", "TIE"],
        blotter=blotter,
    )
    diff = mgr.compute_diff(["HOF", "COV", "TIE"])
    assert leftover in diff.protected
    assert leftover in diff.added
    assert leftover in diff.desired


def test_merge_args_sets_discover_flags():
    from orchestration.instance_adapter import _merge_args_from_instance

    inst = parse_strategy_instance(_minimal_gu())
    args = argparse.Namespace(
        strategy="high_prob",
        monitor_interval=None,
        quiet=False,
        auto_take_profit=False,
        exit_when_flat=False,
        exit_on_settle=False,
        max_runtime_minutes=None,
        max_concurrent_positions=None,
        discover=False,
        discover_category=None,
        discover_top=None,
        discover_min_volume=None,
        discover_min_yes_ask=None,
        discover_max_yes_ask=None,
        discover_max_spread=None,
        discover_activity_hours=None,
        discover_max_minutes_to_close=None,
        discover_rank_by=None,
        discover_min_fee_roi=None,
        discover_tag=None,
        discover_sport=None,
        discover_competition=None,
        discover_scope=None,
        discover_series=None,
        discover_preset=None,
        discover_full_scan=False,
        discover_no_tradeable_filter=False,
        no_live_only=False,
        tickers=None,
        entry_max=None,
        hedge_trigger=None,
        hedge_offset=None,
        hedge_mode=None,
        stop_loss=None,
        gu_no_entry_max=False,
        gu_entry_mode=None,
        gu_exit_mode=None,
        gu_limit_offset=None,
        gu_max_spread=None,
        gu_hedge_style=None,
        gu_max_cycles=None,
        model_prob=None,
        comp_pairs=None,
        hp_min_yes_ask=None,
        hp_max_yes_ask=None,
        hp_entry_mode=None,
        hp_exit_mode=None,
        hp_post_fill=None,
        hp_stake_cents=None,
        hp_take_profit_pct=None,
        hp_take_profit_offset=None,
        hp_stop_loss=None,
        hp_stop_loss_cents=None,
        hp_max_spread=None,
        hp_tp_style=None,
        hp_max_cycles=None,
        mr_lookback=None,
        mr_min_samples=None,
        mr_entry_deviation=None,
        mr_take_profit_offset=None,
        mr_stop_loss_cents=None,
        mr_min_volatility=None,
        mr_entry_max=None,
        mr_entry_min=None,
        mr_short_min_yes_ask=None,
        mr_short_max_yes_ask=None,
        mr_stake_cents=None,
        mr_max_spread=None,
        mr_trade_direction=None,
        mr_exit_target=None,
        mr_entry_mode=None,
        mr_exit_mode=None,
        mr_post_fill=None,
        mr_max_cycles=None,
        mr_limit_offset=None,
    )
    _merge_args_from_instance(inst, args)
    assert args.strategy == "green_up"
    assert args.discover is True
    assert args.discover_category == "Sports"
    assert args.entry_max == 30
    assert args._instance_id == "gu_test"
    assert args.quiet is True


def test_instance_live_windows_rebind_entry_gates(monkeypatch):
    import config
    from orchestration.instance_adapter import _merge_args_from_instance

    monkeypatch.setattr(config, "LIVE_MAX_MINUTES_TO_CLOSE", 180.0)
    monkeypatch.setattr(config, "LIVE_MAX_MINUTES_SINCE_UPDATE", 60.0)
    data = _minimal_gu()
    data["universe"]["discover"]["live_only"] = True
    data["universe"]["discover"]["max_minutes_to_close"] = 10080
    data["universe"]["discover"]["activity_hours"] = 2
    inst = parse_strategy_instance(data)
    args = argparse.Namespace(
        strategy="green_up",
        monitor_interval=None,
        quiet=False,
        auto_take_profit=False,
        exit_when_flat=False,
        exit_on_settle=False,
        max_runtime_minutes=None,
        max_concurrent_positions=None,
        discover=False,
        discover_category=None,
        discover_top=None,
        discover_min_volume=None,
        discover_min_yes_ask=None,
        discover_max_yes_ask=None,
        discover_max_spread=None,
        discover_activity_hours=None,
        discover_max_minutes_to_close=None,
        discover_rank_by=None,
        discover_min_fee_roi=None,
        discover_tag=None,
        discover_sport=None,
        discover_competition=None,
        discover_scope=None,
        discover_series=None,
        discover_preset=None,
        discover_full_scan=False,
        discover_no_tradeable_filter=False,
        no_live_only=False,
        tickers=None,
        entry_max=None,
        hedge_trigger=None,
        hedge_offset=None,
        hedge_mode=None,
        stop_loss=None,
        gu_no_entry_max=False,
        gu_entry_mode=None,
        gu_exit_mode=None,
        gu_limit_offset=None,
        gu_max_spread=None,
        gu_hedge_style=None,
        gu_max_cycles=None,
        model_prob=None,
        comp_pairs=None,
    )
    _merge_args_from_instance(inst, args)
    assert args.no_live_only is False
    assert config.LIVE_MAX_MINUTES_TO_CLOSE == 10080.0
    assert config.LIVE_MAX_MINUTES_SINCE_UPDATE == 120.0


def test_static_instance_rebinds_live_windows(monkeypatch):
    import config
    from orchestration.instance_adapter import _merge_args_from_instance

    monkeypatch.setattr(config, "LIVE_MAX_MINUTES_TO_CLOSE", 180.0)
    monkeypatch.setattr(config, "LIVE_MAX_MINUTES_SINCE_UPDATE", 60.0)
    data = _minimal_gu()
    data["universe"]["mode"] = "static"
    data["universe"]["static_tickers"] = ["KXNFLGAME-26SEP20SEAARI-ARI"]
    data["universe"]["discover"]["live_only"] = True
    data["universe"]["discover"]["max_minutes_to_close"] = 10080
    data["universe"]["discover"]["activity_hours"] = 2
    inst = parse_strategy_instance(data)
    args = argparse.Namespace(
        strategy="green_up",
        monitor_interval=None,
        quiet=False,
        auto_take_profit=False,
        exit_when_flat=False,
        exit_on_settle=False,
        max_runtime_minutes=None,
        max_concurrent_positions=None,
        discover=False,
        tickers=None,
        entry_max=None,
        hedge_trigger=None,
        hedge_offset=None,
        hedge_mode=None,
        stop_loss=None,
        gu_no_entry_max=False,
        gu_entry_mode=None,
        gu_exit_mode=None,
        gu_limit_offset=None,
        gu_max_spread=None,
        gu_hedge_style=None,
        gu_max_cycles=None,
        model_prob=None,
        comp_pairs=None,
        no_live_only=False,
    )
    _merge_args_from_instance(inst, args)
    assert args.discover is False
    assert args.tickers == "KXNFLGAME-26SEP20SEAARI-ARI"
    assert config.LIVE_MAX_MINUTES_TO_CLOSE == 10080.0
    assert config.LIVE_MAX_MINUTES_SINCE_UPDATE == 120.0


def test_apply_risk_sleeve_drawdown_is_min_of_yaml_and_env():
    """YAML 50% only takes effect when the env ceiling is also >= 50%."""
    import config
    from orchestration.instance_adapter import _apply_risk_sleeve

    data = _minimal_gu()
    data["risk"] = {
        "max_position_cents": 100,
        "max_concurrent_positions": 1,
        "daily_loss_limit_cents": 500,
        "max_drawdown_pct": 0.50,
        "scope": "sleeve",
    }
    inst = parse_strategy_instance(data)
    prev_dd = config.MAX_DRAWDOWN_PCT
    prev_pos = config.MAX_POSITION_CENTS
    prev_daily = config.DAILY_LOSS_LIMIT_CENTS
    prev_conc = config.MAX_CONCURRENT_POSITIONS
    prev_scope = getattr(config, "RISK_SCOPE", "account")
    try:
        config.MAX_DRAWDOWN_PCT = 0.05
        config.MAX_POSITION_CENTS = 100
        config.DAILY_LOSS_LIMIT_CENTS = 500
        _apply_risk_sleeve(inst)
        assert config.MAX_DRAWDOWN_PCT == 0.05

        config.MAX_DRAWDOWN_PCT = 0.50
        _apply_risk_sleeve(inst)
        assert abs(config.MAX_DRAWDOWN_PCT - 0.50) < 1e-9
        assert config.RISK_SCOPE == "sleeve"
    finally:
        config.MAX_DRAWDOWN_PCT = prev_dd
        config.MAX_POSITION_CENTS = prev_pos
        config.DAILY_LOSS_LIMIT_CENTS = prev_daily
        config.MAX_CONCURRENT_POSITIONS = prev_conc
        config.RISK_SCOPE = prev_scope


if __name__ == "__main__":
    test_parse_green_up_instance()
    test_invalid_risk_scope_rejected()
    test_unknown_strategy_params_rejected()
    test_static_requires_tickers()
    test_load_yaml_and_json_roundtrip()
    test_portfolio_select_by_id()
    test_build_strategy_kwargs_and_criteria()
    test_example_demo_yaml_loads()
    test_example_prod_yaml_loads()
    test_example_hp_prod_yaml_loads()
    test_runtime_max_minutes_from_yaml()
    test_ticker_is_protected_green_up()
    test_remove_watch_ticker_refuses_entered()
    test_universe_diff_drop_if_flat_protects_open()
    test_universe_diff_seeds_blotter_leftover_not_watching()
    test_merge_args_sets_discover_flags()
    test_apply_risk_sleeve_drawdown_is_min_of_yaml_and_env()
    print("ok")
