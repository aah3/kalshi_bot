"""Runtime artifact paths belong under data/ with a one-release root fallback."""

import importlib
import sys

import pytest


def _real_config():
    """Other tests stub sys.modules['config']; reload the real module."""
    mod = sys.modules.get("config")
    if mod is not None and hasattr(mod, "resolve_runtime_path"):
        return mod
    sys.modules.pop("config", None)
    return importlib.import_module("config")


@pytest.fixture
def resolve_runtime_path():
    return _real_config().resolve_runtime_path


def test_bare_filename_lands_in_data(tmp_path, resolve_runtime_path):
    out = resolve_runtime_path("kalshi_bot_demo.db", cwd=tmp_path, data_dir="data")
    assert out == "data/kalshi_bot_demo.db"
    assert (tmp_path / "data").is_dir()


def test_explicit_data_prefix(tmp_path, resolve_runtime_path):
    out = resolve_runtime_path(
        "data/kalshi_bot_prod_gu_sports.db", cwd=tmp_path, data_dir="data"
    )
    assert out == "data/kalshi_bot_prod_gu_sports.db"


def test_legacy_root_fallback_when_data_file_missing(tmp_path, resolve_runtime_path):
    legacy = tmp_path / "kalshi_bot_prod_gu_sports.db"
    legacy.write_bytes(b"sqlite")
    out = resolve_runtime_path(
        "data/kalshi_bot_prod_gu_sports.db", cwd=tmp_path, data_dir="data"
    )
    assert out == "kalshi_bot_prod_gu_sports.db"


def test_data_dir_wins_over_legacy_root(tmp_path, resolve_runtime_path):
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "kalshi_bot_prod.db").write_bytes(b"new")
    (tmp_path / "kalshi_bot_prod.db").write_bytes(b"old")
    out = resolve_runtime_path("kalshi_bot_prod.db", cwd=tmp_path, data_dir="data")
    assert out == "data/kalshi_bot_prod.db"


def test_absolute_and_memory_unchanged(tmp_path, resolve_runtime_path):
    abs_db = tmp_path / "sandbox.db"
    assert resolve_runtime_path(str(abs_db), cwd=tmp_path) == str(abs_db)
    assert resolve_runtime_path(":memory:", cwd=tmp_path) == ":memory:"
    assert resolve_runtime_path("", cwd=tmp_path) == ""


def test_nested_non_data_relative_unchanged(tmp_path, resolve_runtime_path):
    assert (
        resolve_runtime_path("logs/portfolio.out.log", cwd=tmp_path, data_dir="data")
        == "logs/portfolio.out.log"
    )

