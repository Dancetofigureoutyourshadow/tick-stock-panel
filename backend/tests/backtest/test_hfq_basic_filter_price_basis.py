"""Absolute HFQ entry filters use exchange prices, leaving signal prices intact."""
from __future__ import annotations

from datetime import date
from types import SimpleNamespace

import numpy as np
import polars as pl
import pytest
from tivelo_backtest.research.matrix import LEGACY_PRICE_SCALE

from app.backtest.dynamic_daily import REPLAY_SCALE
from app.backtest.engine import BacktestEngine
from app.backtest.matrix import build_basic_filter_mask, build_market_data_matrix
from app.backtest.price_basis import BackwardAdjustment
from app.backtest.strategy import _basic_filter_dependencies
from app.repository import enriched_dirname
from app.strategy.engine import StrategyEngine


def _panel(marker=LEGACY_PRICE_SCALE):
    frame = pl.DataFrame({
        "symbol": ["600001.SH", "600002.SH", "600003.SH"],
        "date": [date(2024, 1, 2)] * 3,
        "open": [200.0, 20.0, 300.0],
        "high": [200.0, 20.0, 300.0],
        "low": [200.0, 20.0, 300.0],
        "close": [200.0, 20.0, 300.0],
        "raw_close": [10.0, 50.0, 5.0],
        "volume": [1000.0] * 3,
        "total_shares": [1e8] * 3,
        "float_shares": [5e7] * 3,
        "amount": [1e6] * 3,
    })
    return frame.with_columns(pl.Series(marker, [20.0, 0.4, 60.0])) if marker else frame


FILTERS = [
    ({"price_min": 8.0}, [True, True, False]),
    ({"price_max": 20.0}, [True, False, True]),
    ({"market_cap_min": 8e8}, [True, True, False]),
    ({"market_cap_max": 20e8}, [True, False, True]),
    ({"float_cap_min": 4e8}, [True, True, False]),
    ({"float_cap_max": 10e8}, [True, False, True]),
]


@pytest.mark.parametrize("config,expected", FILTERS)
@pytest.mark.parametrize("path", ["panel", "matrix"])
def test_hfq_absolute_filters_use_same_day_raw_price(config, expected, path, tmp_path):
    frame = _panel()
    original = frame["close"].to_list()
    if path == "panel":
        result = frame.select(StrategyEngine._basic_filter_expr(frame, config)).to_series().to_list()
    else:
        market = build_market_data_matrix(frame, field_columns=set(frame.columns), data_dir=tmp_path)
        result = build_basic_filter_mask(market, config)[0].tolist()
        np.testing.assert_array_equal(market.close[0], original)
    assert result == expected
    assert frame["close"].to_list() == original


@pytest.mark.parametrize("path", ["panel", "matrix"])
def test_qfq_filter_price_contract_is_unchanged(path, tmp_path):
    frame = _panel(marker=None)
    config = {"price_max": 50.0}
    if path == "panel":
        actual = frame.select(StrategyEngine._basic_filter_expr(frame, config)).to_series().to_list()
    else:
        market = build_market_data_matrix(frame, field_columns=set(frame.columns), data_dir=tmp_path)
        actual = build_basic_filter_mask(market, config)[0].tolist()
    assert actual == [False, True, False]


@pytest.mark.parametrize("path", ["panel", "matrix"])
def test_dynamic_filter_uses_raw_price(path, tmp_path):
    frame = _panel(marker=REPLAY_SCALE)
    if path == "panel":
        actual = frame.select(StrategyEngine._basic_filter_expr(frame, {"price_max": 20})).to_series().to_list()
    else:
        market = build_market_data_matrix(frame, field_columns=set(frame.columns), data_dir=tmp_path)
        actual = build_basic_filter_mask(market, {"price_max": 20})[0].tolist()
    assert actual == [True, False, True]


@pytest.mark.parametrize("config,_expected", FILTERS)
def test_absolute_filter_dependencies_load_raw_close(config, _expected):
    assert "raw_close" in _basic_filter_dependencies(config)


def test_disabled_or_non_price_filters_do_not_add_raw_dependency():
    assert "raw_close" not in _basic_filter_dependencies({"enabled": False, "price_min": 3})
    assert "raw_close" not in _basic_filter_dependencies({"amount_min": 1})


def test_hfq_panel_filter_rejects_missing_raw_price():
    frame = _panel().drop("raw_close")
    with pytest.raises(ValueError, match="raw_close"):
        StrategyEngine._basic_filter_expr(frame, {"market_cap_min": 1})


def test_hfq_matrix_filter_rejects_missing_raw_price(tmp_path):
    frame = _panel()
    market = build_market_data_matrix(
        frame, field_columns={LEGACY_PRICE_SCALE, "total_shares"}, data_dir=tmp_path,
    )
    with pytest.raises(ValueError, match="raw_close"):
        build_basic_filter_mask(market, {"market_cap_min": 1})


@pytest.mark.parametrize("path", ["panel", "matrix"])
def test_non_price_filter_does_not_require_raw_price(path, tmp_path):
    frame = _panel().drop("raw_close")
    if path == "panel":
        actual = frame.select(StrategyEngine._basic_filter_expr(frame, {"amount_min": 1})).to_series().to_list()
    else:
        market = build_market_data_matrix(frame, field_columns=set(frame.columns), data_dir=tmp_path)
        actual = build_basic_filter_mask(market, {"amount_min": 1})[0].tolist()
    assert actual == [True, True, True]


def test_hfq_builder_does_not_copy_adjusted_close_into_raw_close(tmp_path):
    frame = _panel().drop("raw_close")
    with pytest.raises(ValueError, match="raw_close"):
        build_market_data_matrix(frame, field_columns={"raw_close", LEGACY_PRICE_SCALE}, data_dir=tmp_path)


def _adjustment():
    adjustment = object.__new__(BackwardAdjustment)
    adjustment.cumulative = pl.DataFrame({
        "symbol": ["600001.SH", "600002.SH", "600003.SH"],
        "trade_date": [date(2024, 1, 1)] * 3,
        "cum": [20.0, 0.4, 60.0],
    })
    adjustment.totals = adjustment.cumulative.select("symbol", pl.col("cum").alias("total"))
    return adjustment


@pytest.mark.parametrize("path", ["panel", "matrix"])
@pytest.mark.parametrize("bad_raw", [None, float("nan"), float("inf"), 0.0, -1.0])
def test_hfq_projection_rejects_invalid_observed_raw_prices(path, bad_raw, tmp_path):
    frame = _panel(marker=None).with_columns(pl.lit(bad_raw).cast(pl.Float64).alias("raw_close"))
    value = frame if path == "panel" else build_market_data_matrix(
        frame, field_columns={"raw_close"}, data_dir=tmp_path,
    )
    with pytest.raises(ValueError, match="raw_close"):
        getattr(_adjustment(), path)(value)


@pytest.mark.parametrize("path", ["panel", "matrix"])
def test_hfq_projection_rejects_one_missing_raw_among_valid_rows(path, tmp_path):
    frame = _panel(marker=None).with_columns(pl.Series("raw_close", [10.0, None, 5.0]))
    value = frame if path == "panel" else build_market_data_matrix(
        frame, field_columns={"raw_close"}, data_dir=tmp_path,
    )
    with pytest.raises(ValueError, match=r"600002\.SH"):
        getattr(_adjustment(), path)(value)


@pytest.mark.parametrize("path", ["panel", "matrix"])
def test_hfq_projection_retains_signal_prices_and_raw_absolute_filters(path, tmp_path):
    frame = _panel(marker=None).with_columns(
        pl.Series("close", [1.0, 25.0, 2.5]),
    ).with_columns(pl.col("close").alias(name) for name in ("open", "high", "low"))
    adjustment = _adjustment()
    adjustment.cumulative = adjustment.cumulative.with_columns(pl.Series("cum", [2.0, 1.0, 3.0]))
    adjustment.totals = adjustment.totals.with_columns(pl.Series("total", [20.0, 2.0, 6.0]))
    if path == "panel":
        projected = adjustment.panel(frame)
        np.testing.assert_allclose(projected["close"], [20, 50, 15])
        np.testing.assert_allclose(projected["raw_close"], [10, 50, 5])
        eligible = projected.select(StrategyEngine._basic_filter_expr(projected, {"price_max": 20})).to_series().to_list()
    else:
        market = build_market_data_matrix(frame, field_columns={"raw_close"}, data_dir=tmp_path)
        projected = adjustment.matrix(market)
        np.testing.assert_allclose(projected.close[0], [20, 50, 15])
        np.testing.assert_allclose(projected.field("raw_close")[0], [10, 50, 5])
        np.testing.assert_allclose(market.close[0], [1, 25, 2.5])
        eligible = build_basic_filter_mask(projected, {"price_max": 20})[0].tolist()
    assert eligible == [True, False, True]


@pytest.mark.parametrize("path", ["panel", "matrix"])
@pytest.mark.parametrize("empty", [True, False])
def test_hfq_with_no_matching_events_retains_explicit_price_basis(path, empty, tmp_path):
    frame = _panel(marker=None)
    adjustment = _adjustment()
    if empty:
        adjustment.cumulative = adjustment.cumulative.head(0)
        adjustment.totals = adjustment.totals.head(0)
    else:
        adjustment.cumulative = adjustment.cumulative.with_columns(pl.lit("other").alias("symbol"))
        adjustment.totals = adjustment.totals.with_columns(pl.lit("other").alias("symbol"))
    if path == "panel":
        projected = adjustment.panel(frame)
        assert LEGACY_PRICE_SCALE in projected.columns
        np.testing.assert_array_equal(projected[LEGACY_PRICE_SCALE], [1, 1, 1])
    else:
        market = build_market_data_matrix(frame, field_columns={"raw_close"}, data_dir=tmp_path)
        projected = adjustment.matrix(market)
        np.testing.assert_array_equal(projected.field(LEGACY_PRICE_SCALE), [[1, 1, 1]])


@pytest.mark.parametrize("path", ["panel", "matrix"])
def test_hfq_engine_rejects_missing_source_raw_before_projection(path, tmp_path, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "backtest_matrix_disk_cache_enabled", False)
    root = tmp_path / enriched_dirname("stock") / "date=2024-01-02"
    root.mkdir(parents=True)
    _panel(marker=None).drop("raw_close").write_parquet(root / "part.parquet")
    repo = SimpleNamespace(
        store=SimpleNamespace(data_dir=tmp_path),
        get_instruments_asset=lambda _: pl.DataFrame(),
    )
    plan = SimpleNamespace(
        execution_backend="matrix_native",
        base_columns=frozenset({"symbol", "date", "open", "high", "low", "close", "volume", "raw_close"}),
        instrument_columns=frozenset(),
        matrix_columns=frozenset(),
        fundamental_columns=frozenset(),
    )
    method = (
        BacktestEngine(repo).load_panel_for_backtest
        if path == "panel"
        else BacktestEngine(repo).load_market_data_matrix_for_backtest
    )
    with pytest.raises(ValueError, match="raw_close"):
        method(
            None, date(2024, 1, 2), date(2024, 1, 2), plan, price_basis="hfq",
        )
