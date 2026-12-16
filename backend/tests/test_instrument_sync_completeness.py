"""交易所失败或返回空表时，不能发布残缺的个股基准表。"""
from collections import Counter
from datetime import date
from types import SimpleNamespace

import polars as pl
import pytest

from app.jobs import daily_pipeline
from app.services import instrument_sync, pipeline_jobs


def item(exchange):
    symbol = {"SH": "600000.SH", "SZ": "000001.SZ", "BJ": "920001.BJ"}[exchange]
    return {"symbol": symbol, "exchange": exchange, "type": "stock", "name": symbol}


@pytest.fixture
def existing(tmp_path):
    path = tmp_path / "instruments/instruments.parquet"
    path.parent.mkdir()
    pl.DataFrame([{**item(ex), "as_of": date(2026, 12, 8)} for ex in ("SH", "SZ", "BJ")]).write_parquet(path)
    return path, path.read_bytes()


def sdk(monkeypatch, fetch):
    monkeypatch.setattr(instrument_sync, "_fetch_instruments_via_provider", lambda: None)
    monkeypatch.setattr(instrument_sync, "get_client", lambda: SimpleNamespace(
        exchanges=SimpleNamespace(get_instruments=fetch),
    ))
    monkeypatch.setattr(instrument_sync.tf_client, "current_mode", lambda: "free")


def test_retries_failed_exchange_before_publishing(existing, monkeypatch):
    path, before = existing
    calls = Counter()
    delays = []
    monkeypatch.setattr("time.sleep", delays.append)

    def fetch(exchange, **_kwargs):
        assert path.read_bytes() == before
        calls[exchange] += 1
        if exchange == "SZ" and calls[exchange] == 1:
            raise RuntimeError("503")
        if exchange == "SZ" and calls[exchange] == 2:
            return []
        return [item(exchange)]

    sdk(monkeypatch, fetch)
    assert instrument_sync.sync_instruments(path.parents[1]) == 3
    assert calls == {"SH": 1, "SZ": 3, "BJ": 1}
    assert delays == [1, 2]
    assert pl.read_parquet(path)["as_of"].to_list() == [instrument_sync.cn_today()] * 3


@pytest.mark.parametrize("exchange", ["SH", "SZ", "BJ"])
@pytest.mark.parametrize("failure", ["exception", "empty", "wrong_exchange", "duplicate", "no_symbol"])
def test_incomplete_response_never_overwrites_previous_table(existing, monkeypatch, exchange, failure):
    path, before = existing
    calls = Counter()
    monkeypatch.setattr("time.sleep", lambda _: None)

    def fetch(ex, **_kwargs):
        calls[ex] += 1
        if ex != exchange:
            return [item(ex)]
        if failure == "exception":
            raise RuntimeError("503")
        if failure == "wrong_exchange":
            return [item("SZ" if ex == "SH" else "SH")]
        if failure == "duplicate":
            return [item(ex), item(ex)]
        if failure == "no_symbol":
            return [{**item(ex), "symbol": None}]
        return []

    sdk(monkeypatch, fetch)
    with pytest.raises(RuntimeError, match=exchange):
        instrument_sync.sync_instruments(path.parents[1])
    assert calls[exchange] == 3
    assert path.read_bytes() == before


def test_failed_first_sync_does_not_create_partial_table(tmp_path, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda _: None)
    sdk(monkeypatch, lambda ex, **kw: [] if ex == "SZ" else [item(ex)])
    with pytest.raises(RuntimeError, match="SZ"):
        instrument_sync.sync_instruments(tmp_path)
    assert not (tmp_path / "instruments/instruments.parquet").exists()


@pytest.mark.parametrize("entrypoint", ["run_now", "run_instruments_sync"])
def test_baseline_failure_stops_dependent_tasks(existing, monkeypatch, entrypoint):
    path, before = existing
    monkeypatch.setattr("time.sleep", lambda _: None)
    sdk(monkeypatch, lambda *a, **kw: [])

    def forbidden(*a, **kw):
        pytest.fail("个股基准表失败后不得继续发布或同步行情")

    monkeypatch.setattr(daily_pipeline, "_resolve_universe", forbidden)
    monkeypatch.setattr(daily_pipeline, "_refresh_instruments_view", forbidden)
    monkeypatch.setattr(daily_pipeline, "_invalidate", forbidden)
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=path.parents[1]))
    args = (repo, SimpleNamespace()) if entrypoint == "run_now" else (repo,)
    with pytest.raises(RuntimeError, match="SH"):
        getattr(daily_pipeline, entrypoint)(*args)
    assert path.read_bytes() == before


def test_scheduled_job_keeps_failed_market_in_error(existing, monkeypatch):
    path, before = existing
    monkeypatch.setattr("time.sleep", lambda _: None)
    sdk(monkeypatch, lambda *a, **kw: [])
    store = pipeline_jobs.JobStore(store_dir=path.parents[1] / "jobs")
    monkeypatch.setattr(pipeline_jobs, "job_store", store)
    monkeypatch.setattr(pipeline_jobs, "try_acquire_run_slot", lambda *_: True)
    monkeypatch.setattr(pipeline_jobs, "release_run_slot", lambda *_: None)
    monkeypatch.setattr(pipeline_jobs, "run_with_capacity", lambda _jid, fn: fn())
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=path.parents[1]))
    assert not daily_pipeline._run_tracked(
        lambda **kw: daily_pipeline.run_now(repo, SimpleNamespace(), **kw), "daily_pipeline",
    )
    (job,) = store.list_recent()
    assert job["status"] == "failed"
    assert job["stage"] == "sync_instruments"
    assert "SH" in job["error"]
    assert path.read_bytes() == before


@pytest.mark.parametrize("failure", ["exception", "empty", "missing_market"])
def test_custom_baseline_failure_does_not_fall_back(existing, monkeypatch, failure):
    from app.data_providers import custom
    from app.services import preferences

    path, before = existing
    calls = []
    monkeypatch.setattr("time.sleep", lambda _: None)
    monkeypatch.setattr(preferences, "get_daily_data_provider", lambda: "synthetic")
    monkeypatch.setattr(custom, "is_custom_provider", lambda _: True)

    def fetch(_asset_type):
        calls.append(True)
        if failure == "exception":
            raise RuntimeError("503")
        return [] if failure == "empty" else [item("SH"), item("SZ")]

    monkeypatch.setattr(custom, "get_provider", lambda _: SimpleNamespace(get_instruments=fetch))
    monkeypatch.setattr(instrument_sync, "get_client", lambda: pytest.fail("来源失败不得静默切换"))
    with pytest.raises(RuntimeError, match="synthetic"):
        instrument_sync.sync_instruments(path.parents[1])
    assert len(calls) == 3
    assert path.read_bytes() == before
