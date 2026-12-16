from datetime import date
from unittest.mock import Mock

import polars as pl
import pytest

from app.services import quote_service


class _WarmRepository:
    def __init__(self, frame: pl.DataFrame, cache_date: date) -> None:
        self.frame = frame
        self.cache_date = cache_date
        self.flush_live_enriched_asset = Mock()

    def get_live_agg(self, *, refresh: bool = True):
        assert refresh is False
        return pl.DataFrame()

    def get_enriched_latest(self, **_kwargs):
        return self.frame, self.cache_date

    def start_enriched_warmup(self, **_kwargs) -> None:
        pass


@pytest.fixture
def snapshot():
    return pl.DataFrame({
        "symbol": ["600000.SH"], "date": [date(2026, 12, 9)], "open": [10.0],
        "high": [11.0], "low": [9.0], "close": [10.5], "volume": [100.0],
        "amount": [1050.0], "quote_ts": [1796782440000],
    })


def test_stock_full_rebuild_reuses_ready_warmup(snapshot, monkeypatch, caplog):
    today = snapshot["date"][0]
    cached = snapshot.with_columns(pl.col(name).alias(f"raw_{name}") for name in ("close", "high", "low"))
    repository = _WarmRepository(cached, today)
    service = quote_service.QuoteService()
    service.set_repo(repository)
    monkeypatch.setattr(quote_service, "cn_today", lambda: today)
    with caplog.at_level("INFO", logger=quote_service.__name__):
        service._flush_live_enriched(snapshot)
    assert "复用 warmup" in caplog.text
    repository.flush_live_enriched_asset.assert_not_called()


@pytest.mark.parametrize("change", [
    {"close": 10.6}, {"high": 11.2}, {"volume": 101.0}, {"quote_ts": 1796782560000},
    {"symbol": "600001.SH"}, {"quote_ts": None},
])
def test_warmup_rejects_changed_quotes(snapshot, change):
    cached = snapshot.with_columns(pl.col(name).alias(f"raw_{name}") for name in ("close", "high", "low"))
    updated = snapshot.with_columns(pl.lit(value).alias(name) for name, value in change.items())
    assert not quote_service._same_stock_snapshot(updated, cached)
    assert not quote_service._same_stock_snapshot(snapshot, cached.drop("raw_close"))
