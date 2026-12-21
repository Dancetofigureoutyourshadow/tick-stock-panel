"""日K批次瞬时请求失败的窄层重试策略。"""
from __future__ import annotations

from datetime import UTC, datetime

import polars as pl
import tickflow

from app.services import kline_sync
from app.tickflow import client as tickflow_client

SYMBOL = "600000.SH"


def _raw(symbol: str = SYMBOL) -> dict:
    ts = int(datetime(2026, 12, 18, 7, tzinfo=UTC).timestamp() * 1000)
    return {
        symbol: {
            "timestamp": [ts],
            "open": [10.0],
            "high": [10.2],
            "low": [9.9],
            "close": [10.1],
            "volume": [100.0],
            "amount": [1010.0],
        },
    }


def _server_error() -> tickflow.InternalServerError:
    return tickflow.InternalServerError("upstream unavailable", code="SERVER_ERROR", status_code=503)


def _bad_request() -> tickflow.BadRequestError:
    return tickflow.BadRequestError("invalid request", code="BAD_REQUEST", status_code=400)


class _FakeKlines:
    def __init__(self, results):
        self.results = iter(results)
        self.calls = 0

    def batch(self, symbols, **kwargs):
        self.calls += 1
        result = next(self.results)
        if isinstance(result, BaseException):
            raise result
        return result


class _FakeClient:
    def __init__(self, results):
        self.klines = _FakeKlines(results)


def test_503_retries_after_ten_seconds_and_recovers(monkeypatch):
    client = _FakeClient([_server_error(), _raw()])
    sleeps: list[float] = []
    monkeypatch.setattr(kline_sync, "get_client", lambda: client)
    monkeypatch.setattr(kline_sync, "_sleep_before_daily_batch_retry", sleeps.append)

    failed: list[str] = []
    frame = kline_sync.sync_daily_batch(
        [SYMBOL], batch_size=100, rpm=None, count=10, failed_out=failed,
    )

    assert client.klines.calls == 2
    assert sleeps == [10.0]
    assert failed == []
    assert isinstance(frame, pl.DataFrame) and frame.height == 1


def test_continuous_503_stops_after_initial_plus_three_attempts(monkeypatch):
    client = _FakeClient([_server_error()] * 4)
    sleeps: list[float] = []
    monkeypatch.setattr(kline_sync, "get_client", lambda: client)
    monkeypatch.setattr(kline_sync, "_sleep_before_daily_batch_retry", sleeps.append)

    failed: list[str] = []
    frame = kline_sync.sync_daily_batch(
        [SYMBOL], batch_size=100, rpm=None, count=10, failed_out=failed,
    )

    assert frame.is_empty()
    assert client.klines.calls == 4
    assert sleeps == [10.0, 10.0, 10.0]
    assert failed == [SYMBOL]


def test_permanent_error_and_successful_empty_result_do_not_retry(monkeypatch):
    permanent = _FakeClient([_bad_request()])
    empty = _FakeClient([{}])
    sleeps: list[float] = []
    monkeypatch.setattr(kline_sync, "_sleep_before_daily_batch_retry", sleeps.append)

    monkeypatch.setattr(kline_sync, "get_client", lambda: permanent)
    failed_permanent: list[str] = []
    assert kline_sync.sync_daily_batch(
        [SYMBOL], batch_size=100, rpm=None, count=10, failed_out=failed_permanent,
    ).is_empty()

    monkeypatch.setattr(kline_sync, "get_client", lambda: empty)
    failed_empty: list[str] = []
    assert kline_sync.sync_daily_batch(
        [SYMBOL], batch_size=100, rpm=None, count=10, failed_out=failed_empty,
    ).is_empty()

    assert permanent.klines.calls == 1
    assert empty.klines.calls == 1
    assert failed_permanent == [SYMBOL]
    assert failed_empty == []
    assert sleeps == []


def test_daily_request_disables_sdk_retry_to_avoid_stacking(monkeypatch):
    class DedicatedClient:
        def __init__(self):
            self._client = type("Transport", (), {"max_retries": 0})()
            self.klines = self
            self.seen: list[int] = []

        def batch(self, symbols, **kwargs):
            self.seen.append(self._client.max_retries)
            return _raw()

        def close(self):
            pass

    shared = tickflow.TickFlow(base_url="https://free-api.tickflow.org", max_retries=3)
    dedicated = DedicatedClient()
    monkeypatch.setattr(kline_sync, "get_client", lambda: shared)
    monkeypatch.setattr(kline_sync, "get_daily_batch_client", lambda: dedicated)

    try:
        frame = kline_sync.sync_daily_batch([SYMBOL], batch_size=100, rpm=None, count=10)
    finally:
        shared.close()

    assert frame.height == 1
    assert dedicated.seen == [0]
    assert shared._client.max_retries == 3


def test_daily_batch_client_is_constructed_with_zero_sdk_retries(monkeypatch):
    captured: dict = {}

    class FakeTickFlow:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(tickflow_client, "_should_use_free_server", lambda: False)
    monkeypatch.setattr(tickflow_client.secrets_store, "get_tickflow_key", lambda: "key")
    monkeypatch.setattr(tickflow_client, "_base_url", lambda: "https://api.example")
    monkeypatch.setattr(tickflow_client, "TickFlow", FakeTickFlow)

    tickflow_client.get_daily_batch_client()

    assert captured == {
        "api_key": "key", "base_url": "https://api.example", "max_retries": 0,
    }
