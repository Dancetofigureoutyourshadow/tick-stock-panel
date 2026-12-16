from __future__ import annotations

import importlib.util
import io
import json
import shutil
import sys
import types
from zipfile import ZipFile
from pathlib import Path
from urllib.error import HTTPError, URLError

import polars as pl
import pytest


def load_plugin():
    root = Path(__file__).resolve().parents[1]
    namespace = "_cninfo_share_source_tests"
    package = types.ModuleType(namespace)
    package.__path__ = [str(root)]
    sys.modules[namespace] = package
    for name in ("client", "provider"):
        spec = importlib.util.spec_from_file_location(f"{namespace}.{name}", root / f"{name}.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
    return sys.modules[f"{namespace}.client"], sys.modules[f"{namespace}.provider"]


@pytest.fixture
def modules():
    return load_plugin()


def row(**changes):
    return {
        "SECCODE": "002594", "VARYDATE": "2021-01-28 00:00:00",
        "DECLAREDATE": "2021-01-29", "F003N": "286114.2855",
        "F022N": "114566.7543", "F021N": "219399.2958", "F002V": "增发",
        **changes,
    }


def body(rows=None, **changes):
    records = [row()] if rows is None else rows
    return json.dumps({"resultcode": 200, "count": len(records), "records": records, **changes}).encode()


class Response:
    status = 200

    def __init__(self, content):
        self.content = content

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        pass

    def read(self, size):
        return self.content[:size]


class Clock:
    def __init__(self):
        self.now = 10.0
        self.waits = []

    def monotonic(self):
        return self.now

    def sleep(self, duration):
        self.waits.append(duration)
        self.now += duration


def test_exact_units_and_distinct_a_share_float(modules):
    client, _ = modules
    events = client.normalize_payload(body(), "002594.SZ", "1990-01-01", "2026-11-17")
    assert events[0]["total_shares"] == 2861142855
    assert events[0]["float_shares"] == 1145667543
    assert events[0]["period_end"] is None
    assert events[0]["announce_date"] == "2021-01-29"
    exact = body().replace(b'"286114.2855"', b"286114.2855")
    assert client.normalize_payload(exact, "002594.SZ", "1990-01-01", "2026-11-17")[0]["total_shares"] == 2861142855


def test_null_dates_are_not_replaced_and_versions_remain(modules):
    client, _ = modules
    events = client.normalize_payload(body([
        row(DECLAREDATE=None, F022N=None), row(), row(DECLAREDATE="2021-02-01", F003N="300000"),
    ]), "002594.SZ", "1990-01-01", "2026-11-17")
    assert len(events) == 3
    assert events[0]["announce_date"] is None
    assert events[0]["float_shares"] is None
    assert [e["total_shares"] for e in events] == [2861142855, 2861142855, 3000000000]


@pytest.mark.parametrize("content", [
    b"<html>failure</html>", body(resultcode=403), body(count=2), body(hasMore=True),
    body([row(F003N="NaN")]), body([row(F003N="0")]), body([row(F003N="0.00001")]),
    body([row(F003N="-10")]), body([row(F022N="999999")]),
    body([row(SECCODE="000001")]), body([row(VARYDATE="1980-01-01")]),
    body([row(DECLAREDATE="bad")]), body([row(), row(F003N="300000")]),
])
def test_invalid_payload_fails_closed(modules, content):
    client, _ = modules
    with pytest.raises(client.CNInfoError):
        client.normalize_payload(content, "002594.SZ", "1990-01-01", "2026-11-17")


def test_empty_is_distinct_from_request_failure(modules):
    client, _ = modules
    assert client.normalize_payload(body([]), "002594.SZ", "1990-01-01", "2026-11-17") == []


def test_retains_full_history_without_lookahead(modules):
    """全历史保留：1990 起事件都留下；公告日晚于变动日的事件不得被提前回填。"""
    client, _ = modules
    events = client.normalize_payload(body([
        row(VARYDATE="2005-06-30", DECLAREDATE="2005-08-01"),
        row(VARYDATE="2018-06-30", DECLAREDATE="2018-08-01"),
        row(VARYDATE="2019-12-31", DECLAREDATE="2020-04-01"),
        row(), row(DECLAREDATE="2021-02-01", F003N="300000"),
    ]), "002594.SZ", "1990-01-01", "2026-11-17")
    retained = client.retain_history(events)
    # 全历史模式：start=1990，所有变动日在 1990 后的事件都应保留
    assert len(retained) == 5
    assert retained[0]["change_date"] == "2005-06-30"
    # 公告日晚于变动日的记录仍原样保留，宿主按 announce_date 判断可用性，不提前泄露
    late = [e for e in retained if e["change_date"] == "2019-12-31"][0]
    assert late["announce_date"] == "2020-04-01"


def test_request_limits_retry_raw_preservation_and_no_headers_in_cache(modules, tmp_path):
    client, _ = modules
    clock = Clock()
    calls = []
    raw = body()

    def opener(request, **kwargs):
        calls.append((clock.now, request, kwargs))
        if len(calls) == 1:
            raise URLError("temporarily offline")
        return Response(raw)

    source = client.Client(cache_dir=tmp_path, opener=opener, monotonic=clock.monotonic,
                           sleeper=clock.sleep, key_factory=lambda: "sensitive-header")
    assert len(source.fetch_history("002594.SZ", end="2026-11-17")) == 1
    assert len(source.fetch_history("002594.SZ", end="2026-11-17")) == 1
    assert len(calls) == 3
    assert all(b[0] - a[0] >= 1 for a, b in zip(calls, calls[1:]))
    assert calls[0][2]["timeout"] == 15
    files = list(tmp_path.rglob("*.json"))
    assert len(files) == 2
    assert all(path.read_bytes() == raw for path in files)
    assert not any("sensitive-header" in path.read_text() for path in tmp_path.rglob("*") if path.is_file())


@pytest.mark.parametrize("status,attempts", [(403, 1), (429, 3), (503, 3)])
def test_http_retry_policy(modules, tmp_path, status, attempts):
    client, _ = modules
    clock, calls = Clock(), []

    def opener(request, **_kwargs):
        calls.append(request)
        raise HTTPError(request.full_url, status, "refused", {}, io.BytesIO(b"refused"))

    source = client.Client(cache_dir=tmp_path, opener=opener, monotonic=clock.monotonic,
                           sleeper=clock.sleep, key_factory=lambda: "token")
    with pytest.raises(client.CNInfoError):
        source.fetch_history("002594.SZ", end="2026-11-17")
    assert len(calls) == attempts


def test_oversized_response_is_rejected_without_retry(modules, tmp_path):
    client, _ = modules
    calls = []

    def opener(*_args, **_kwargs):
        calls.append(1)
        return Response(b"x" * (client.MAX_RESPONSE_BYTES + 1))

    source = client.Client(cache_dir=tmp_path, opener=opener, key_factory=lambda: "token")
    with pytest.raises(client.CNInfoError):
        source.fetch_history("002594.SZ", end="2026-11-17")
    assert len(calls) == 1


@pytest.mark.skipif(not shutil.which("openssl"), reason="system openssl unavailable")
def test_known_aes_vector(modules):
    client, _ = modules
    assert client.make_enckey(1700000000) == "WltfJaS1dRCcbgz+YSPgFg=="


def test_provider_streams_full_history_and_delegates_only_explicit_tables(modules, monkeypatch):
    client, provider = modules
    monkeypatch.setattr(provider, "host_schema_version", lambda: 1)
    calls, delegated = [], []

    class FakeClient:
        def fetch_history(self, symbol):
            calls.append(symbol)
            return client.normalize_payload(body([row(), row(VARYDATE="2022-01-01")]), symbol,
                                            "1990-01-01", "2026-11-17")

    class Delegate:
        def get_financials(self, table, symbols, latest_only=False):
            delegated.append((table, symbols, latest_only))
            return pl.DataFrame({"symbol": symbols})

        def close(self):
            raise AssertionError("shared delegate must not be closed")

    delegate = Delegate()
    names = []

    def getter(name):
        names.append(name)
        return delegate

    source = provider.Provider(client=FakeClient(), provider_getter=getter)
    progress = []
    frames = list(source.iter_financials("shares", ["002594.SZ"], latest_only=True,
                                        on_chunk_done=lambda cur, total: progress.append((cur, total))))
    assert [frame.height for frame in frames] == [2]
    assert frames[0].schema["total_shares"] == pl.Int64
    assert frames[0]["period_end"].null_count() == 2
    assert progress == [(1, 1)]
    assert delegated == []
    for table in ("metrics", "income", "balance_sheet", "cash_flow"):
        assert source.get_financials(table, ["002594.SZ"], latest_only=True).height == 1
    assert names == ["fuyao"] * 4
    assert len(delegated) == 4
    assert calls == ["002594.SZ"]
    with pytest.raises(ValueError):
        source.get_financials("unsupported", [])
    source.close()


def test_trial_caps_symbols_and_does_not_pass_empty_result(modules, monkeypatch):
    _, provider = modules
    monkeypatch.setattr(provider, "host_schema_version", lambda: 1)

    class EmptyClient:
        def fetch_history(self, _symbol):
            return []

    source = provider.Provider(client=EmptyClient())
    trial = source.test_dataset("financial", ["000001.SZ"])
    assert trial["rows"] == 0 and trial["error"]
    assert trial["table_sources"]["shares"] == "cninfo:p_stock2215"
    assert trial["table_sources"]["income"] == "fuyao"
    assert source.test_dataset("daily")["error"]
    assert source.test_dataset("financial", ["000001.SZ"] * 5)["error"]


def test_old_host_is_rejected_before_any_request(modules, monkeypatch):
    _, provider = modules
    monkeypatch.setattr(provider, "host_schema_version", lambda: 0)
    assert provider.availability()[0] is False
    with pytest.raises(RuntimeError, match="股本事件"):
        provider.Provider()


def test_missing_openssl_is_local_failure(modules, monkeypatch):
    _, provider = modules
    monkeypatch.setattr(provider, "host_schema_version", lambda: 1)
    monkeypatch.setattr(provider.shutil, "which", lambda _name: None)
    assert provider.availability() == (False, "未找到系统 openssl，无法生成巨潮请求校验头")


def test_stream_cancellation_does_not_fetch_remaining_symbols(modules, monkeypatch):
    _, provider = modules
    monkeypatch.setattr(provider, "host_schema_version", lambda: 1)
    calls = []

    class EmptyClient:
        def fetch_history(self, symbol):
            calls.append(symbol)
            return []

    source = provider.Provider(client=EmptyClient())
    iterator = source.iter_financials("shares", ["000001.SZ", "002594.SZ"])
    assert next(iterator).is_empty()
    iterator.close()
    assert calls == ["000001.SZ"]

    def cancel(_cur, _total):
        raise RuntimeError("cancelled")

    iterator = source.iter_financials("shares", ["000001.SZ", "002594.SZ"], on_chunk_done=cancel)
    assert next(iterator).is_empty()
    with pytest.raises(RuntimeError, match="cancelled"):
        next(iterator)
    assert calls == ["000001.SZ", "000001.SZ"]


def test_delegate_errors_propagate_without_cninfo_fallback(modules, monkeypatch):
    _, provider = modules
    monkeypatch.setattr(provider, "host_schema_version", lambda: 1)

    def failed_getter(name):
        assert name == "fuyao"
        raise RuntimeError("fuyao unavailable")

    source = provider.Provider(provider_getter=failed_getter)
    with pytest.raises(RuntimeError, match="fuyao unavailable"):
        source.get_financials("income", ["002594.SZ"])


def test_source_package_is_static_installable_and_excludes_test_cache_data(modules, monkeypatch, tmp_path):
    from app.config import settings
    from app.data_providers.custom import packages
    from app.data_providers.custom import loader
    from app import share_capital

    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location("_cninfo_package_builder", root / "build_package.py")
    builder = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(builder)
    path = tmp_path / "cninfo.zip"
    digest = builder.build(path)
    with ZipFile(path) as archive:
        assert set(archive.namelist()) == {"plugin.yaml", "provider.py", "client.py", "README.md"}
    with pytest.raises(FileExistsError):
        builder.build(path)
    monkeypatch.setattr(settings, "data_dir", tmp_path / "isolated_data")
    monkeypatch.setattr(share_capital, "SHARE_EVENT_SCHEMA_VERSION", 1, raising=False)
    monkeypatch.setattr(packages, "_started", set())
    published = []
    monkeypatch.setattr(loader, "publish_external", lambda doc, instance, reason: published.append(instance))
    preview, _ = packages.inspect_archive(path.read_bytes())
    assert preview["digest"] == digest
    assert preview["errors"] == []
    # Exercise the real package loader in an isolated temporary data root.
    result = packages.install(path.read_bytes(), digest, revision=preview["revision"])
    assert result["name"] == "cninfo_shares"
    manifest = packages.manifest("cninfo_shares")
    instance, reason = packages.build_provider(manifest)
    assert instance is not None, reason
    assert instance.share_history_schema_version == 1
    assert instance.config.datasets == {"financial": {}}
    instance.close()
    for installed in published:
        installed.close()


def test_client_serializes_concurrent_calls(modules, tmp_path):
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor

    client, _ = modules
    clock = Clock()
    active, maximum, starts = 0, 0, []
    lock = threading.Lock()

    def opener(_request, **_kwargs):
        nonlocal active, maximum
        with lock:
            active += 1
            maximum = max(active, maximum)
            starts.append(clock.now)
        time.sleep(0.01)
        with lock:
            active -= 1
        return Response(body())

    source = client.Client(cache_dir=tmp_path, opener=opener, monotonic=clock.monotonic,
                           sleeper=clock.sleep, key_factory=lambda: "token")
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _index: source.fetch_history("002594.SZ", end="2026-11-17"), range(2)))
    assert all(len(result) == 1 for result in results)
    assert maximum == 1
    assert starts[1] - starts[0] >= 1
