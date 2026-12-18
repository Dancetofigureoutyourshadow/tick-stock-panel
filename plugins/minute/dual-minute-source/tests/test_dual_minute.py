"""Contract tests for the load-balanced minute provider."""
from __future__ import annotations

import importlib
import sys
import types
from datetime import datetime
from pathlib import Path

import polars as pl

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "_test_dual_minute"
package = types.ModuleType(PACKAGE)
package.__path__ = [str(ROOT)]
sys.modules[PACKAGE] = package
module = importlib.import_module(f"{PACKAGE}.provider")


class FakeSource:
    def __init__(self, source: str):
        self.source = source
        self.minute_history_days = 90 if source == "eltdx" else 22
        self.calls: list[list[str]] = []

    def iter_minute(self, symbols, **kwargs):
        symbols = list(symbols)
        self.calls.append(symbols)
        if kwargs.get("on_chunk_done") is not None:
            kwargs["on_chunk_done"](len(symbols), len(symbols))
        if symbols:
            yield pl.DataFrame(
                {
                    "symbol": symbols,
                    "datetime": [datetime(2026, 12, 18, 9, 31)] * len(symbols),
                    "open": [1.0] * len(symbols),
                    "high": [1.0] * len(symbols),
                    "low": [1.0] * len(symbols),
                    "close": [1.0] * len(symbols),
                    "volume": [1.0] * len(symbols),
                    "amount": [1.0] * len(symbols),
                }
            )

    def close(self):
        return None


def test_routes_stock_and_etf_to_both_legs(monkeypatch):
    eltdx = FakeSource("eltdx")
    tencent = FakeSource("tencent")
    monkeypatch.setattr(module, "EltdxProvider", lambda client=None: eltdx)
    monkeypatch.setattr(module, "TencentProvider", lambda client=None: tencent)
    source = module.Provider(eltdx_client=object(), tencent_client=object())

    frame = source.get_minute(["000001.SZ", "600000.SH", "510300.SH", "159915.SZ"])

    assert set(eltdx.calls[0]).isdisjoint(tencent.calls[0])
    assert set(eltdx.calls[0]) | set(tencent.calls[0]) == {
        "000001.SZ", "600000.SH", "510300.SH", "159915.SZ",
    }
    assert not frame.is_empty()


def test_indices_stay_on_tencent(monkeypatch):
    eltdx = FakeSource("eltdx")
    tencent = FakeSource("tencent")
    monkeypatch.setattr(module, "EltdxProvider", lambda client=None: eltdx)
    monkeypatch.setattr(module, "TencentProvider", lambda client=None: tencent)
    source = module.Provider(eltdx_client=object(), tencent_client=object())

    source.get_minute(["000001.SH", "399001.SZ"], asset_type="index")

    assert eltdx.calls == []
    assert tencent.calls == [["000001.SH", "399001.SZ"]]


def test_each_leg_uses_five_workers():
    assert module.EltdxProvider.__module__.split(".")[-1] == "eltdx_provider"
    assert importlib.import_module(f"{PACKAGE}.eltdx_provider").MAX_WORKERS == 5
    assert importlib.import_module(f"{PACKAGE}.tencent_provider").MAX_WORKERS == 5


def test_provider_gives_each_source_five_independent_request_slots(monkeypatch):
    semaphores = {}

    class FakeClient:
        def __init__(self, *, request_semaphore):
            semaphores[len(semaphores)] = request_semaphore

    class FakeProvider(FakeSource):
        def __init__(self, client=None):
            super().__init__("fake")

    monkeypatch.setattr(module, "EltdxMinuteClient", FakeClient)
    monkeypatch.setattr(module, "TencentClient", FakeClient)
    monkeypatch.setattr(module, "EltdxProvider", FakeProvider)
    monkeypatch.setattr(module, "TencentProvider", FakeProvider)

    module.Provider()

    assert len(semaphores) == 2
    assert semaphores[0] is not semaphores[1]
    for semaphore in semaphores.values():
        acquired = [semaphore.acquire(blocking=False) for _ in range(6)]
        assert acquired == [True] * 5 + [False]
        for _ in range(5):
            semaphore.release()


def test_eltdx_rate_limit_waits_ten_seconds_then_retries(monkeypatch):
    client_module = importlib.import_module(f"{PACKAGE}.eltdx_client")
    calls = []
    delays = []

    class Bars:
        def get(self, *args, **kwargs):
            calls.append(1)
            if len(calls) <= 2:
                raise RuntimeError("HTTP 429 rate limit")
            return "ok"

    class TdxClient:
        def __init__(self, **kwargs):
            self.bars = Bars()

    fake_eltdx = types.ModuleType("eltdx")
    fake_eltdx.TdxClient = TdxClient
    monkeypatch.setitem(sys.modules, "eltdx", fake_eltdx)
    monkeypatch.setattr(client_module, "_pause", lambda seconds, cancelled=None: delays.append(seconds))

    client = client_module.EltdxMinuteClient(request_rate=100)
    assert client.minute_page("000001.SZ") == "ok"
    assert calls == [1, 1, 1]
    assert delays == [10.0, 10.0]
    assert client.stats_snapshot() == {
        "requests": 3, "rate_limits": 2, "retries": 2, "failures": 0,
    }


def test_tencent_rate_limit_waits_ten_seconds_and_keeps_retrying(monkeypatch):
    import httpx

    client_module = importlib.import_module(f"{PACKAGE}.tencent_client")
    calls = []
    delays = []

    def respond(request):
        calls.append(request)
        if len(calls) <= 2:
            return httpx.Response(429)
        return httpx.Response(200, json={"code": 0, "data": {}})

    monkeypatch.setattr(
        client_module, "_pause", lambda seconds, cancelled=None: delays.append(seconds),
    )
    client = client_module.TencentClient(transport=httpx.MockTransport(respond), request_rate=100)
    try:
        assert client._get("https://example.test/minute", {}) == {}
        assert len(calls) == 3
        assert delays == [10.0, 10.0]
        assert client.stats_snapshot() == {
            "requests": 3, "rate_limits": 2, "retries": 2, "failures": 0,
        }
    finally:
        client.close()
