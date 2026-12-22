"""Combined stock/ETF adjustment-factor built-in provider contract tests."""
from __future__ import annotations

from datetime import datetime

import polars as pl
import pytest

from app.api import settings as settings_api
from app.data_providers import custom
from app.data_providers.custom import loader
from app.data_providers.custom.managed import ManagedProvider
from app.market_time import CN_TZ
from app.plugins.adj_factor_combined import provider as combined
from app.plugins.eltdx_etf import provider as eltdx_provider
from app.plugins.fuyao import provider as fuyao_provider
from app.services import index_sync, kline_sync, preferences
from app.tickflow import policy
from app.tickflow.capabilities import CapabilitySet
from app.tickflow.repository import DataStore, KlineRepository

STOCK = "600519.SH"
ETF = "512800.SH"
FACTOR_SCHEMA = {
    "symbol": pl.String,
    "trade_date": pl.Date,
    "ex_factor": pl.Float64,
    "dividend": pl.Float64,
    "bonus": pl.Float64,
    "allot": pl.Float64,
    "allot_price": pl.Float64,
    "prev_close": pl.Float64,
}


def _factor_frame(symbol: str) -> pl.DataFrame:
    return pl.DataFrame(
        [{
            "symbol": symbol,
            "trade_date": datetime(2026, 6, 1).date(),
            "ex_factor": 1.25,
            "dividend": 0.1,
            "bonus": 0.0,
            "allot": 0.0,
            "allot_price": 0.0,
            "prev_close": 10.0,
        }],
        schema=FACTOR_SCHEMA,
    )


def _empty_factor_frame() -> pl.DataFrame:
    return pl.DataFrame(schema=FACTOR_SCHEMA)


def _noop_progress(current: int, total: int) -> None:
    return None


class _Delegate:
    def __init__(self, result: pl.DataFrame, *, close_error: Exception | None = None):
        self.result = result
        self.close_error = close_error
        self.calls: list[tuple] = []
        self.closed = False

    def get_adj_factors(
        self,
        symbols,
        start_time,
        end_time,
        asset_type="stock",
        on_chunk_done=None,
    ):
        self.calls.append((symbols, start_time, end_time, asset_type, on_chunk_done))
        return self.result

    def close(self) -> None:
        self.closed = True
        if self.close_error is not None:
            raise self.close_error


def _combined_provider(
    *,
    stock: _Delegate | None = None,
    etf: _Delegate | None = None,
) -> combined.Provider:
    provider = combined.Provider()
    if stock is not None:
        provider._stock_provider = stock
    if etf is not None:
        provider._etf_provider = etf
    return provider


def _route_combined(monkeypatch, provider: combined.Provider) -> ManagedProvider:
    managed = ManagedProvider(provider)
    name = combined.Provider.name
    monkeypatch.setattr(preferences, "get_adj_factor_provider", lambda: name)
    monkeypatch.setattr(preferences, "get_etf_adj_factor_provider", lambda: name)
    monkeypatch.setattr(
        custom,
        "provider_has_dataset",
        lambda source, dataset: source == name and dataset == "adj_factor",
    )
    monkeypatch.setattr(
        custom,
        "get_provider",
        lambda source: managed if source == name else pytest.fail(f"unexpected source: {source}"),
    )
    return managed


@pytest.mark.parametrize("asset_type", ["stock", "index"])
def test_non_etf_requests_delegate_to_fuyao_without_changes(asset_type):
    frame = _factor_frame(STOCK)
    stock = _Delegate(frame)
    etf = _Delegate(_factor_frame(ETF))
    provider = _combined_provider(stock=stock, etf=etf)
    symbols = [STOCK]
    start_time = datetime(2026, 1, 2, 9, 30, tzinfo=CN_TZ)
    end_time = datetime(2026, 12, 18, 15, 0, tzinfo=CN_TZ)

    result = provider.get_adj_factors(
        symbols,
        start_time,
        end_time,
        asset_type=asset_type,
        on_chunk_done=_noop_progress,
    )

    assert result is frame
    assert etf.calls == []
    assert len(stock.calls) == 1
    got_symbols, got_start, got_end, got_asset_type, got_callback = stock.calls[0]
    assert got_symbols is symbols
    assert got_start is start_time
    assert got_end is end_time
    assert got_asset_type == asset_type
    assert got_callback is _noop_progress


def test_etf_requests_delegate_to_eltdx_etf_without_changes():
    frame = _factor_frame(ETF)
    stock = _Delegate(_factor_frame(STOCK))
    etf = _Delegate(frame)
    provider = _combined_provider(stock=stock, etf=etf)
    symbols = [ETF]
    start_time = datetime(2026, 1, 2, 9, 30, tzinfo=CN_TZ)
    end_time = datetime(2026, 12, 18, 15, 0, tzinfo=CN_TZ)

    result = provider.get_adj_factors(
        symbols,
        start_time,
        end_time,
        asset_type="etf",
        on_chunk_done=_noop_progress,
    )

    assert result is frame
    assert stock.calls == []
    assert len(etf.calls) == 1
    got_symbols, got_start, got_end, got_asset_type, got_callback = etf.calls[0]
    assert got_symbols is symbols
    assert got_start is start_time
    assert got_end is end_time
    assert got_asset_type == "etf"
    assert got_callback is _noop_progress


def test_close_releases_both_children_even_if_first_close_fails():
    stock = _Delegate(
        _factor_frame(STOCK),
        close_error=RuntimeError("stock close failed"),
    )
    etf = _Delegate(_factor_frame(ETF))
    provider = _combined_provider(stock=stock, etf=etf)

    with pytest.raises(RuntimeError, match="stock close failed"):
        provider.close()

    assert stock.closed is True
    assert etf.closed is True


def test_availability_ok_only_when_both_subproviders_are_ready(monkeypatch):
    monkeypatch.setattr(fuyao_provider, "availability", lambda: (True, "ok"))
    monkeypatch.setattr(eltdx_provider, "availability", lambda: (True, "ok"))

    assert combined.availability() == (True, "ok")


@pytest.mark.parametrize(
    ("fuyao_result", "eltdx_result", "expected", "not_expected"),
    [
        (
            (False, "缺少扶摇 API Key"),
            (True, "ok"),
            ("扶摇不可用", "缺少扶摇 API Key"),
            ("通达信 ETF 权息不可用",),
        ),
        (
            (True, "ok"),
            (False, "ELTDX 行情库不可用"),
            ("通达信 ETF 权息不可用", "ELTDX 行情库不可用"),
            ("扶摇不可用",),
        ),
        (
            (False, "缺少扶摇 API Key"),
            (False, "ELTDX 行情库不可用"),
            (
                "扶摇不可用",
                "缺少扶摇 API Key",
                "通达信 ETF 权息不可用",
                "ELTDX 行情库不可用",
            ),
            (),
        ),
    ],
)
def test_availability_reports_every_unavailable_subprovider(
    monkeypatch,
    fuyao_result,
    eltdx_result,
    expected,
    not_expected,
):
    monkeypatch.setattr(fuyao_provider, "availability", lambda: fuyao_result)
    monkeypatch.setattr(
        eltdx_provider,
        "availability",
        lambda: eltdx_result,
    )

    ok, reason = combined.availability()

    assert ok is False
    for fragment in expected:
        assert fragment in reason
    for fragment in not_expected:
        assert fragment not in reason


def test_etf_confirmed_empty_advances_coverage_without_tickflow_fallback(
    tmp_path, monkeypatch,
):
    empty = _empty_factor_frame()
    stock = _Delegate(_factor_frame(STOCK))
    etf = _Delegate(empty)
    provider = _combined_provider(stock=stock, etf=etf)
    managed = _route_combined(monkeypatch, provider)
    monkeypatch.setattr(kline_sync, "_tickflow_has_capability", lambda _cap: True)
    monkeypatch.setattr(
        kline_sync,
        "get_client",
        lambda: pytest.fail("confirmed-empty ETF factors must not fall back to TickFlow"),
    )
    now = datetime(2026, 12, 18, 16, 0, tzinfo=CN_TZ)
    repo = KlineRepository(DataStore(tmp_path))
    monkeypatch.setattr(index_sync.etf_adjustment.etf_distributions, "local_price_events", lambda *args: [])

    try:
        written, affected = index_sync.sync_etf_adj_factor(
            [ETF],
            repo,
            CapabilitySet(),
            start_time=now,
            end_time=now,
        )
    finally:
        repo.store.close()
        managed.close()

    assert (written, affected) == (0, [])
    assert etf.calls[0][3] == "etf"
    assert stock.calls == []
    path = tmp_path / "adj_factor_etf" / "all.parquet"
    assert path.is_file()
    assert pl.read_parquet(path).is_empty()
    assert pl.read_parquet_metadata(path)["etf_through"] == now.date().isoformat()


def test_fetch_adj_factor_single_accepts_confirmed_empty_etf(monkeypatch):
    empty = _empty_factor_frame()
    stock = _Delegate(_factor_frame(STOCK))
    etf = _Delegate(empty)
    provider = _combined_provider(stock=stock, etf=etf)
    managed = _route_combined(monkeypatch, provider)
    monkeypatch.setattr(kline_sync, "_tickflow_has_capability", lambda _cap: True)
    monkeypatch.setattr(
        kline_sync,
        "get_client",
        lambda: pytest.fail("confirmed-empty ETF factors must not fall back to TickFlow"),
    )

    try:
        result = kline_sync.fetch_adj_factor_single(
            ETF,
            asset_type="etf",
            capset=CapabilitySet(),
            strict=True,
        )
    finally:
        managed.close()

    assert result is empty
    assert result.is_empty()
    assert stock.calls == []
    assert etf.calls[0][0] == [ETF]
    assert etf.calls[0][3] == "etf"


def test_plugin_is_listed_in_settings_and_accepted_as_adj_factor_route(monkeypatch):
    name = combined.Provider.name
    monkeypatch.setattr(fuyao_provider, "availability", lambda: (True, "ok"))
    monkeypatch.setattr(eltdx_provider, "availability", lambda: (True, "ok"))
    monkeypatch.setattr(loader, "_PROVIDERS", {})
    monkeypatch.setattr(loader, "_PLUGIN_STATUS", {})

    loader.load_bundled_manifest(name)
    handle = loader._PROVIDERS[name]
    try:
        listed = settings_api.list_data_sources()
        plugin = next(item for item in listed["plugins"] if item["name"] == name)
        assert plugin["available"] is True
        assert plugin["display_name"] == combined.DISPLAY_NAME
        assert plugin["datasets"] == ["adj_factor"]
        assert custom.provider_has_dataset(name, "adj_factor") is True
        assert custom.provider_has_dataset(name, "daily") is False
        assert custom.get_provider(name).confirmed_empty_assets == frozenset({"etf"})

        monkeypatch.setattr(preferences, "load", lambda: {"adj_factor_provider": name})
        assert preferences.get_adj_factor_provider() == name
        assert preferences.get_etf_adj_factor_provider() == name

        for getter in (
            "get_realtime_data_provider",
            "get_daily_data_provider",
            "get_minute_data_provider",
            "get_full_minute_data_provider",
            "get_depth5_data_provider",
            "get_financial_provider",
            "get_st_data_provider",
        ):
            monkeypatch.setattr(preferences, getter, lambda: "tickflow")
        monkeypatch.setattr(preferences, "get_adj_factor_provider", lambda: name)
        monkeypatch.setattr(policy, "base_tier_name", lambda: "none")

        matrix = settings_api.get_capability_matrix()
        adj_factor = next(cap for cap in matrix["capabilities"] if cap["id"] == "adj_factor")
        assert adj_factor["effective"] == name
        assert adj_factor["effective_display"] == combined.DISPLAY_NAME
        assert name in [candidate["name"] for candidate in adj_factor["candidates"]]
        assert adj_factor["usable"] is True
    finally:
        handle.close()
