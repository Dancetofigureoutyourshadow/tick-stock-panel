from __future__ import annotations

import shutil
import threading
import time
from collections import Counter
from io import BytesIO
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
import yaml

from app import config
from app.data_providers.custom import packages


@pytest.fixture
def provider(tmp_path, monkeypatch):
    source_dir = Path(__file__).parents[2] / "plugins/finance/cninfo-st-source"
    doc = yaml.safe_load((source_dir / "plugin.yaml").read_text(encoding="utf-8"))
    doc["version"] = "1.4.1-test"
    plugin_root = tmp_path / "plugins/cninfo_st/versions" / doc["version"]
    shutil.copytree(source_dir, plugin_root)
    monkeypatch.setattr(config.settings, "data_dir", tmp_path)
    instance, status = packages.build_provider(doc)
    assert status == "已就绪"
    try:
        yield instance
    finally:
        instance.close()


def test_cninfo_plugin_loads_and_returns_historical_status_events(provider):
    try:
        fetched = []

        def history(symbol, *, end):
            fetched.append((symbol, end))
            return [
                {"symbol": symbol, "change_date": "2020-01-02", "announce_date": "2020-01-01",
                 "name": "*ST历史样本", "source": "cninfo:p_stock2109"},
                {"symbol": symbol, "change_date": "2022-03-04", "announce_date": "2022-03-03",
                 "name": "历史普通样本", "source": "cninfo:p_stock2109"},
                {"symbol": symbol, "change_date": "2024-05-06", "announce_date": "2024-05-07",
                 "name": "*ST尚未公告", "source": "cninfo:p_stock2109"},
            ]

        provider.client.fetch_history = history
        rows = provider.get_st_history(["600001.SH"], "2020-01-01", "2024-05-06")
        assert len(fetched) == 1
        assert fetched[0][0] == "600001.SH"
        assert rows.select("change_date", "is_st").rows() == [
            ("2020-01-02", True), ("2022-03-04", False),
        ]
    finally:
        provider.close()


def test_incremental_plugin_passes_start_window_to_client(provider):
    calls = []
    try:
        def history(symbol, *, start, end):
            calls.append((symbol, start, end))
            return [{"symbol": symbol, "change_date": "2026-12-10", "announce_date": "2026-12-09",
                     "name": "历史摘帽", "source": "cninfo:p_stock2109"}]

        provider.client.fetch_history = history
        result = provider.get_st_history_incremental(["600001.SH"], "2026-12-02", "2026-12-09")
        assert calls[0][:2] == ("600001.SH", "2026-12-02")
        assert result["change_date"].to_list() == ["2026-12-10"]
        assert result["is_st"].to_list() == [False]
    finally:
        provider.close()


def test_incremental_client_uses_source_window_and_keeps_prior_effective_notice():
    import importlib.util
    import json

    path = Path(__file__).parents[2] / "plugins/finance/cninfo-st-source/client.py"
    spec = importlib.util.spec_from_file_location("cninfo_delta_client", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    calls = []
    payload = {"resultcode": 200, "count": 1, "records": [{
        "SECCODE": "600001", "SECNAME": "历史更正", "STARTDATE": "2026-11-01", "DECLAREDATE": "2026-12-09",
    }]}

    def opener(request, **_kwargs):
        calls.append(parse_qs(urlparse(request.full_url).query))
        return BytesIO(json.dumps(payload).encode())

    client = module.Client(opener=opener, key_factory=lambda: "synthetic", retries=0)
    events = client.fetch_history("600001.SH", start="2026-12-02", end="2026-12-09")
    assert calls == [{"scode": ["600001"], "sdate": ["2026-12-02"], "edate": ["2026-12-09"]}]
    assert events[0]["change_date"] == "2026-11-01"


def client_module(provider):
    import importlib

    return importlib.import_module(type(provider.client).__module__)


def response_for(code):
    import json

    records = [] if int(code) % 4 == 0 else [{
        "SECCODE": code, "SECNAME": "*ST历史样本", "STARTDATE": "2026-12-10",
        "DECLAREDATE": "2026-12-09",
    }]
    return BytesIO(json.dumps({"resultcode": 200, "count": len(records), "records": records}).encode())


@pytest.mark.parametrize("method", ["get_st_history", "get_st_history_incremental"])
def test_pool_queries_every_security_with_five_workers_and_serial_progress(provider, monkeypatch, method):
    module = client_module(provider)
    monkeypatch.setattr(module, "beijing_today", lambda: "2026-12-09")
    import importlib

    monkeypatch.setattr(importlib.import_module(type(provider).__module__), "beijing_today", lambda: "2026-12-09")
    symbols = [f"600{i:03}.SH" for i in range(1, 13)]
    lock, first_wave = threading.Lock(), threading.Barrier(5, timeout=3)
    requests, active, peak = [], 0, 0

    def opener(request, **_kwargs):
        nonlocal active, peak
        params = parse_qs(urlparse(request.full_url).query)
        with lock:
            requests.append(params)
            ordinal = len(requests)
            active += 1
            peak = max(peak, active)
        try:
            if ordinal <= 5:
                first_wave.wait()
            time.sleep(0.01)
            return response_for(params["scode"][0])
        finally:
            with lock:
                active -= 1

    provider.client = module.Client(opener=opener, key_factory=lambda: "synthetic", retries=0,
                                    sleeper=lambda _: pytest.fail("成功请求不应强制等待"))
    progress, caller = [], threading.get_ident()
    rows = getattr(provider, method)([*symbols, "600001.sh"], "2026-12-02", "2026-12-09",
                                    on_chunk_done=lambda cur, total: progress.append((cur, total, threading.get_ident())))
    assert peak == 5
    assert active == 0
    assert Counter(p["scode"][0] for p in requests) == Counter(s[:6] for s in symbols)
    expected_start = "2026-12-02" if method.endswith("incremental") else "1990-01-01"
    assert all(p["sdate"] == [expected_start] and p["edate"] == ["2026-12-09"] for p in requests)
    assert progress == [(i, 12, caller) for i in range(1, 13)]
    assert rows["symbol"].to_list() == [s for s in symbols if int(s[:6]) % 4]
    assert rows["is_st"].to_list() == [True] * 9
    assert rows["change_date"].to_list() == ["2026-12-10"] * 9


def test_successful_client_requests_have_no_forced_delay(provider):
    module = client_module(provider)
    sleeps = []
    client = module.Client(opener=lambda *_args, **_kwargs: response_for("600001"),
                           key_factory=lambda: "synthetic", sleeper=sleeps.append)
    for _ in range(3):
        assert len(client.fetch_history("600001.SH", end="2026-12-09")) == 1
    assert sleeps == []


@pytest.mark.parametrize("status", [429, 503])
def test_client_retries_transient_failures_without_extra_pacing(provider, status):
    from urllib.error import HTTPError

    module = client_module(provider)
    attempts, sleeps = [], []

    def opener(request, **_kwargs):
        attempts.append(request.full_url)
        if len(attempts) < 3:
            raise HTTPError(request.full_url, status, "synthetic failure", {}, BytesIO(b"retry"))
        return response_for("600001")

    client = module.Client(opener=opener, key_factory=lambda: "synthetic", sleeper=sleeps.append)
    assert len(client.fetch_history("600001.SH", end="2026-12-09")) == 1
    assert len(attempts) == 3
    assert sleeps == [0.5, 1]


def test_client_retries_read_timeout_and_reports_symbol(provider):
    module = client_module(provider)
    attempts, sleeps = [], []

    def opener(request, **_kwargs):
        attempts.append(request.full_url)
        if len(attempts) < 3:
            raise TimeoutError("The read operation timed out")
        return response_for("600001")

    client = module.Client(opener=opener, key_factory=lambda: "synthetic", sleeper=sleeps.append)
    assert len(client.fetch_history("600001.SH", end="2026-12-09")) == 1
    assert sleeps == [0.5, 1]

    def always_timeout(_request, **_kwargs):
        raise TimeoutError("The read operation timed out")

    client = module.Client(opener=always_timeout, key_factory=lambda: "synthetic", retries=0)
    with pytest.raises(module.CNInfoNetworkError, match=r"响应读取超时.*600001\.SH"):
        client.fetch_history("600001.SH", end="2026-12-09")


@pytest.mark.parametrize("status", [403, 429])
def test_client_retries_rate_limit_status(provider, status):
    from urllib.error import HTTPError

    module = client_module(provider)
    attempts = []

    def opener(request, **_kwargs):
        attempts.append(request.full_url)
        if len(attempts) == 1:
            raise HTTPError(request.full_url, status, "blocked", {}, BytesIO(b"blocked"))
        return response_for("600001")

    client = module.Client(opener=opener, key_factory=lambda: "synthetic", sleeper=lambda _: None)
    assert len(client.fetch_history("600001.SH", end="2026-12-09")) == 1
    assert len(attempts) == 2


def test_exhausted_parallel_request_preserves_published_table_and_watermark(provider, tmp_path, monkeypatch):
    from datetime import date

    from app.services import st_sync
    from tests.st_history_fixtures import write_st_events

    module = client_module(provider)
    write_st_events(tmp_path, {"600001.SH": True})
    target = tmp_path / "financials/st_name_changes/part.parquet"
    before = target.read_bytes()
    st_sync._write_state(tmp_path, {"provider": "cninfo_st", "through_date": "2026-12-08"})
    state_path = tmp_path / "financials/st_name_changes/.sync.json"
    before_state = state_path.read_bytes()
    attempts, sleeps = Counter(), []
    lock = threading.Lock()

    def opener(request, **_kwargs):
        code = parse_qs(urlparse(request.full_url).query)["scode"][0]
        with lock:
            attempts[code] += 1
        if code == "600006":
                raise ValueError("synthetic non-network failure")
        return response_for(code)

    provider.client = module.Client(opener=opener, key_factory=lambda: "synthetic", sleeper=sleeps.append)
    monkeypatch.setattr(st_sync, "cn_today", lambda: date(2026, 12, 9))
    monkeypatch.setattr(st_sync.preferences, "get_st_data_provider", lambda: "cninfo_st")
    monkeypatch.setattr(st_sync.custom, "provider_has_dataset", lambda *_args: True)
    monkeypatch.setattr(st_sync.custom, "get_provider", lambda _: provider)
    with pytest.raises(ValueError, match="synthetic non-network failure"):
        st_sync.sync_st_history(tmp_path, symbols=[f"600{i:03}.SH" for i in range(1, 21)])
    assert attempts["600006"] == 1
    assert sleeps == []
    assert target.read_bytes() == before
    assert state_path.read_bytes() == before_state


def test_cancellation_stops_queued_work_and_joins_running_threads(provider):
    from app.services.pipeline_jobs import JobCancelledError

    calls, active = [], set()
    lock = threading.Lock()

    def history(symbol, **_kwargs):
        with lock:
            calls.append(symbol)
            active.add(symbol)
        try:
            time.sleep(0.02)
            return []
        finally:
            with lock:
                active.remove(symbol)

    def cancel(_cur, _total):
        raise JobCancelledError("st-pool-cancel")

    provider.client.fetch_history = history
    with pytest.raises(JobCancelledError, match="st-pool-cancel"):
        provider.get_st_history_incremental([f"600{i:03}.SH" for i in range(1, 101)],
                                            "2026-12-02", "2026-12-09", on_chunk_done=cancel)
    assert 0 < len(calls) < 100
    assert not active


def test_cancellation_heartbeat_while_all_workers_wait(provider):
    from app.services.pipeline_jobs import JobCancelledError

    calls, progress = [], []
    gate = threading.Barrier(5, timeout=3)

    def history(symbol, **_kwargs):
        calls.append(symbol)
        gate.wait()
        time.sleep(1)
        return []

    def cancel(cur, total):
        progress.append((cur, total))
        raise JobCancelledError("st-pool-wait")

    provider.client.fetch_history = history
    with pytest.raises(JobCancelledError, match="st-pool-wait"):
        provider.get_st_history_incremental([f"600{i:03}.SH" for i in range(1, 21)],
                                            "2026-12-02", "2026-12-09", on_chunk_done=cancel)
    assert len(calls) == 5
    assert progress == [(0, 20)]


def test_failed_worker_stops_queued_requests(provider):
    gate = threading.Barrier(5, timeout=3)
    calls = []
    completion = []

    def history(symbol, **_kwargs):
        calls.append(symbol)
        gate.wait()
        if symbol == "600001.SH":
            raise RuntimeError("synthetic exhausted request")
        time.sleep(0.05)
        completion.append(symbol)
        return []

    provider.client.fetch_history = history
    with pytest.raises(RuntimeError, match="exhausted request"):
        provider.get_st_history_incremental([f"600{i:03}.SH" for i in range(1, 101)],
                                            "2026-12-02", "2026-12-09")
    assert len(calls) == 5
    assert set(completion) <= set(calls)


@pytest.mark.parametrize("method", ["get_st_history", "get_st_history_incremental"])
def test_pool_handles_empty_universe_and_rejects_unsupported_exchange(provider, method):
    provider.client.fetch_history = lambda *_args, **_kwargs: pytest.fail("不应发送请求")
    fetch = getattr(provider, method)
    result = fetch([], "2026-12-02", "2026-12-09")
    assert result.is_empty()
    assert set(result.columns) == {"symbol", "change_date", "announce_date", "name", "is_st", "source"}
    with pytest.raises(ValueError, match="仅认证沪深"):
        fetch(["899050.BJ"], "2026-12-02", "2026-12-09")


def test_network_failure_cools_down_then_probes_before_restoring_concurrency(tmp_path, monkeypatch):
    import importlib.util

    from app import config
    from app.data_providers.custom import packages

    source_dir = Path(__file__).parents[2] / "plugins/finance/cninfo-st-source"
    doc = yaml.safe_load((source_dir / "plugin.yaml").read_text(encoding="utf-8"))
    doc["version"] = "1.4.1-adaptive-test"
    plugin_root = tmp_path / "plugins/cninfo_st/versions" / doc["version"]
    shutil.copytree(source_dir, plugin_root)
    monkeypatch.setattr(config.settings, "data_dir", tmp_path)
    instance, status = packages.build_provider(doc)
    assert status == "已就绪"

    import importlib

    module = importlib.import_module(type(instance).__module__)

    clock = [0.0]
    delays = []
    guard = module.RateLimitGuard(
        workers=1, cooldown=30, max_cooldown=120, monotonic=lambda: clock[0],
        sleeper=lambda seconds: (delays.append(seconds), clock.__setitem__(0, clock[0] + seconds)),
    )
    instance.guard = guard

    lock = threading.Lock()
    starts, consecutive, fail_until = [], 0, 2

    def history(symbol, **_kwargs):
        nonlocal consecutive
        with lock:
            starts.append((clock[0], symbol))
        with lock:
            consecutive += 1
            should_fail = consecutive <= fail_until
        if should_fail:
            raise module.CNInfoRateLimitError("cooldown probe failed")
        return []

    instance.client.fetch_history = history
    result = instance.get_st_history_incremental([f"600{i:03}.SH" for i in range(1, 9)],
                                                 "2026-12-02", "2026-12-09")
    assert sum(delays) == 90
    assert max(delays) <= 0.5
    assert guard.workers == 5
    assert [at for at, _ in starts[:3]] == [0, 30, 90]
    assert len(result) == 0
