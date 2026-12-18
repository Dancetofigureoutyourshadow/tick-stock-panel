from __future__ import annotations

import importlib
import io
import sys
import threading
import time
import types
import zipfile
from concurrent.futures import CancelledError, ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from itertools import pairwise
from pathlib import Path

import httpx
import polars as pl
import pytest
from polars.testing import assert_frame_equal

from app.data_providers.base import ProviderRequestError

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "_test_tencent_minute"
package = types.ModuleType(PACKAGE)
package.__path__ = [str(ROOT)]
sys.modules[PACKAGE] = package
provider_module = importlib.import_module(f"{PACKAGE}.provider")
client_module = importlib.import_module(f"{PACKAGE}.client")
Provider = provider_module.Provider


@pytest.fixture(autouse=True)
def fixed_beijing_time(monkeypatch, tmp_path):
    monkeypatch.setattr(provider_module, "_now", lambda: datetime(2026, 11, 16, 20))
    monkeypatch.setattr(provider_module.settings, "data_dir", tmp_path)


def bar(day="20261116", hhmm="0931", volume="10", close="12.10"):
    return [day + hhmm, "12.00", close, "12.20", "11.90", volume, {}, "0.10"]


class FakeClient:
    def __init__(self, pages=None, timeline=None):
        self.pages = pages or {}
        self.days = timeline or {}
        self.calls = []
        self.timeline_calls = []
        self.closed = False

    def minute_page(self, code, end_day, *, cancelled=None):
        self.calls.append((code, end_day))
        result = self.pages.get((code, end_day), [])
        if isinstance(result, Exception):
            raise result
        return result

    def timeline(self, code, *, cancelled=None):
        self.timeline_calls.append(code)
        if isinstance(self.days, Exception):
            raise self.days
        return self.days

    def close(self):
        self.closed = True


def test_raw_ohlcv_and_strict_amount_alignment():
    client = FakeClient(
        {
            ("sz000001", date(2026, 11, 16)): [
                bar(hhmm="0930", volume="2", close="12.00"),
                bar(hhmm="0931", volume="10"),
                bar(hhmm="0932", volume="5"),
                bar(hhmm="0933", volume="0"),
            ]
        },
        {
            "20261116": [
                "0930 12.00 2 2400.00",
                "0931 12.10 12 14500.00",
                "0932 12.10 18 20550.00",
                "0933 12.10 18 20550.00",
            ]
        },
    )
    source = Provider(client=client)
    frame = source.get_minute(["000001.SZ"])
    assert frame.columns == list(provider_module.SCHEMA)
    assert frame.schema["datetime"] == pl.Datetime("us")
    assert frame["open"].to_list() == [12.0] * 4
    assert frame["high"].to_list() == [12.2] * 4
    assert frame["low"].to_list() == [11.9] * 4
    assert frame["volume"].to_list() == [2.0, 10.0, 5.0, 0.0]
    assert frame["amount"].to_list() == [2400.0, 12100.0, None, 0.0]
    assert set(source.config.datasets) == {"minute"}
    assert source.minute_history_days == 22
    source.close()
    assert client.closed


def test_daily_pagination_keeps_full_days_and_stops_at_requested_start():
    recent = date(2026, 11, 16)
    client = FakeClient(
        {
            ("sz000001", recent): [bar("20261113", "1500"), bar("20261116", "0930")],
            ("sz000001", recent - timedelta(days=1)): [
                bar("20261113", "0930"),
                bar("20261113", "1500"),
            ],
        }
    )
    source = Provider(client=client)
    frame = source.get_minute(
        ["000001.SZ", "000001.SZ"],
        datetime(2026, 11, 13),
        datetime(2026, 11, 16, 23, 59),
    )
    assert client.calls == [("sz000001", recent), ("sz000001", date(2026, 11, 15))]
    assert frame.height == 3
    assert frame["datetime"].to_list() == [
        datetime(2026, 11, 13, 9, 30),
        datetime(2026, 11, 13, 15),
        datetime(2026, 11, 16, 9, 30),
    ]
    assert client.timeline_calls == ["sz000001"]


def test_aware_window_is_converted_to_beijing_and_filtered():
    day = date(2026, 11, 16)
    client = FakeClient(
        {
            ("sz000001", day): [
                bar(hhmm="0930"),
                bar(hhmm="0931"),
                bar(hhmm="0932"),
                bar(hhmm="1500"),
            ]
        }
    )
    frame = Provider(client=client).get_minute(
        ["000001.SZ"],
        datetime(2026, 11, 16, 1, 31, tzinfo=UTC),
        datetime(2026, 11, 16, 1, 32, tzinfo=UTC),
    )
    assert frame["datetime"].to_list() == [
        datetime(2026, 11, 16, 9, 31),
        datetime(2026, 11, 16, 9, 32),
    ]


def test_old_and_empty_windows_keep_typed_schema():
    source = Provider(client=FakeClient())
    frame = source.get_minute(["000001.SZ"], datetime(2020, 1, 1), datetime(2020, 1, 2))
    assert frame.is_empty()
    assert frame.schema == provider_module.SCHEMA
    assert source.get_minute([]).is_empty()


@pytest.mark.parametrize(
    "symbol,asset_type,code",
    [
        ("600000.SH", "stock", "sh600000"),
        ("510300.SH", "etf", "sh510300"),
        ("159915.SZ", "etf", "sz159915"),
        ("000001.SH", "index", "sh000001"),
        ("399001.SZ", "index", "sz399001"),
    ],
)
def test_symbol_mapping_respects_explicit_asset_type(symbol, asset_type, code):
    client = FakeClient({(code, date(2026, 11, 16)): [bar()]})
    frame = Provider(client=client).get_minute([symbol], asset_type=asset_type)
    assert frame["symbol"].to_list() == [symbol]
    assert frame["volume"].to_list() == [10.0]


def test_beijing_exchange_is_explicitly_unsupported_without_fabricated_ohlc(caplog):
    client = FakeClient()
    source = Provider(client=client)
    assert source.get_minute(["920002.BJ"]).is_empty()
    assert not client.calls
    assert "北交所" in caplog.text
    result = source.test_dataset("minute", ["920002.BJ"])
    assert "北交所" in result["error"]


@pytest.mark.parametrize("kwargs", [{"freq": "5m"}, {"asset_type": "future"}])
def test_unsupported_capabilities_fail_before_network(kwargs):
    client = FakeClient()
    with pytest.raises(ProviderRequestError):
        Provider(client=client).get_minute(["000001.SZ"], **kwargs)
    assert not client.calls


@pytest.mark.parametrize("symbol", ["000001", "../SH", "000001.HK"])
def test_invalid_symbols_fail_before_network(symbol):
    with pytest.raises(ProviderRequestError):
        Provider(client=FakeClient()).get_minute([symbol])


@pytest.mark.parametrize(
    "lines,expected",
    [
        (["0930 12.00 2 2400", "0932 12.10 12 14500"], [2400.0, None, None]),
        (["0930 12.00 2 2400", "0931 12.10 12 14500", "0931 12.10 12 14500"], [2400.0, None, None]),
        (["0930 12.00 2 2400", "0931 12.10 12 2000"], [2400.0, None, None]),
        (["0930 12.00 2 2400", "0931 12.11 12 14500"], [2400.0, None, None]),
        (["0930 12.00 2 2400", "0931 12.10 12 999999"], [2400.0, None, None]),
        (["0930 12.00 2 2400", "0931 12.10 12 nan"], [2400.0, None, None]),
    ],
)
def test_amount_missing_duplicate_reset_price_mismatch_and_invalid_values(lines, expected):
    client = FakeClient(
        {
            ("sz000001", date(2026, 11, 16)): [
                bar(hhmm="0930", volume="2", close="12.00"),
                bar(),
                bar(hhmm="0932"),
            ]
        },
        {"20261116": lines},
    )
    frame = Provider(client=client).get_minute(["000001.SZ"])
    assert frame["amount"].to_list() == expected


def test_lunch_auction_and_after_hours_amount_boundaries():
    client = FakeClient(
        {
            ("sz000001", date(2026, 11, 16)): [
                bar(hhmm="0930", volume="2", close="12.00"),
                bar(hhmm="1130", volume="1"),
                bar(hhmm="1301", volume="10"),
                bar(hhmm="1500", volume="5"),
                bar(hhmm="1530", volume="100"),
            ]
        },
        {
            "20261116": [
                "0930 12.00 2 2400",
                "1130 12.10 100 121000",
                "1300 12.10 100 121000",
                "1301 12.10 110 133100",
                "1459 12.10 200 242000",
                "1500 12.10 205 248050",
                "1530 12.10 305 369050",
            ]
        },
    )
    frame = Provider(client=client).get_minute(["000001.SZ"])
    assert frame.height == 4
    assert frame["amount"].to_list() == [2400.0, None, 12100.0, 6050.0]


def test_optional_amount_outage_keeps_ohlcv_and_warns(caplog):
    client = FakeClient(
        {("sz000001", date(2026, 11, 16)): [bar()]}, ProviderRequestError("timeline unavailable")
    )
    frame = Provider(client=client).get_minute(["000001.SZ"])
    assert frame.height == 1
    assert frame["amount"].to_list() == [None]
    assert "成交额" in caplog.text


@pytest.mark.parametrize(
    "raw",
    [
        ["bad"],
        bar(volume="nan"),
        bar(volume="-1"),
        bar(close="99"),
        bar(close="0"),
    ],
)
def test_malformed_kline_is_a_failure_instead_of_successful_empty(raw):
    client = FakeClient({("sz000001", date(2026, 11, 16)): [raw]})
    with pytest.raises(ProviderRequestError):
        Provider(client=client).get_minute(["000001.SZ"])


def test_callback_cancellation_propagates_before_any_network():
    client = FakeClient()

    def cancel(_current, _total):
        raise RuntimeError("cancelled")

    with pytest.raises(RuntimeError, match="cancelled"):
        Provider(client=client).get_minute(["000001.SZ"], on_chunk_done=cancel)
    assert not client.calls


def test_stream_is_bounded_and_closable(monkeypatch):
    day = date(2026, 11, 16)
    client = FakeClient(
        {
            ("sz000001", day): [bar(hhmm="0930"), bar()],
            ("sh600000", day): [bar(hhmm="0930"), bar()],
        }
    )
    monkeypatch.setattr(provider_module, "OUTPUT_ROWS", 2)
    source = Provider(client=client)
    progress = []
    stream = source.iter_minute(
        ["000001.SZ", "600000.SH"], on_chunk_done=lambda cur, total: progress.append((cur, total))
    )
    assert next(stream).height == 2
    stream.close()
    calls_after_close = len(client.calls)
    assert 1 <= calls_after_close <= 2
    assert (0, 2) in progress
    source.close()
    assert len(client.calls) == calls_after_close
    assert client.closed


def test_page_limit_and_non_advancing_vendor_response_fail(monkeypatch):
    monkeypatch.setattr(provider_module, "MAX_PAGES", 1)
    client = FakeClient({("sz000001", date(2026, 11, 16)): [bar()]})
    with pytest.raises(ProviderRequestError, match="分页"):
        Provider(client=client).get_minute(
            ["000001.SZ"], datetime(2026, 1, 1), datetime(2026, 11, 16, 23, 59)
        )
    client = FakeClient({("sz000001", date(2026, 11, 13)): [bar()]})
    with pytest.raises(ProviderRequestError, match="日期"):
        Provider(client=client).get_minute(["000001.SZ"], end_time=datetime(2026, 11, 13, 23, 59))


def test_client_uses_full_day_end_timestamp_and_preserves_amount_payload(monkeypatch):
    monkeypatch.setattr(client_module.time, "sleep", lambda _seconds: None)
    requests = []

    def handle(request):
        requests.append(request)
        if request.url.path.endswith("mkline"):
            return httpx.Response(200, json={"code": 0, "data": {"sz000001": {"m1": [bar()]}}})
        return httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "sz000001": {
                        "data": [
                            {"date": "20261116", "data": ["0930 12.00 2 2400"]},
                        ]
                    }
                },
            },
        )

    client = client_module.TencentClient(transport=httpx.MockTransport(handle))
    assert client.minute_page("sz000001", date(2026, 11, 16)) == [bar()]
    assert requests[0].url.params["param"] == "sz000001,m1,202611162359,300"
    assert client.timeline("sz000001") == {"20261116": ["0930 12.00 2 2400"]}
    client.close()


@pytest.mark.parametrize(
    "payload",
    [{"code": 1}, {"code": 0, "data": []}, {"code": 0, "data": {"sz000001": {"m1": "bad"}}}],
)
def test_client_rejects_vendor_failure_or_schema_change(payload, monkeypatch):
    monkeypatch.setattr(client_module.time, "sleep", lambda _seconds: None)
    client = client_module.TencentClient(
        transport=httpx.MockTransport(lambda _request: httpx.Response(200, json=payload))
    )
    try:
        with pytest.raises(ProviderRequestError):
            client.minute_page("sz000001", date(2026, 11, 16))
    finally:
        client.close()


@pytest.mark.parametrize("endpoint", ["mkline", "query"])
def test_rate_limit_retries_after_ten_seconds(endpoint, monkeypatch):
    requests = []
    pauses = []

    def handle(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(429)
        code = request.url.params.get("param", "").split(",")[0] or "sz000001"
        data = {"m1": [bar()]} if endpoint == "mkline" else {"data": []}
        return httpx.Response(200, json={"code": 0, "data": {code: data}})

    monkeypatch.setattr(client_module, "_pause", lambda seconds, _cancelled: pauses.append(seconds))
    client = client_module.TencentClient(transport=httpx.MockTransport(handle), request_rate=100)
    try:
        if endpoint == "mkline":
            assert client.minute_page("sz000001", date(2026, 11, 16)) == [bar()]
        else:
            assert client.timeline("sz000001") == {}
        assert len(requests) == 2
        assert pauses == [10.0]
        assert client.stats_snapshot() == {
            "requests": 2, "rate_limits": 1, "retries": 1, "failures": 0,
        }
    finally:
        client.close()


def test_rate_limit_retries_after_each_ten_second_wait(monkeypatch):
    requests = []
    pauses = []

    def handle(request):
        requests.append(request)
        if len(requests) < 4:
            return httpx.Response(429)
        return httpx.Response(200, json={"code": 0, "data": {"sz000001": {"m1": [bar()]}}})

    monkeypatch.setattr(client_module, "_pause", lambda seconds, _cancelled: pauses.append(seconds))
    client = client_module.TencentClient(
        transport=httpx.MockTransport(handle),
        request_rate=100,
    )
    try:
        assert client.minute_page("sz000001", date(2026, 11, 16)) == [bar()]
        assert len(requests) == 4
        assert pauses == [10.0, 10.0, 10.0]
        assert client.stats_snapshot() == {
            "requests": 4, "rate_limits": 3, "retries": 3, "failures": 0,
        }
    finally:
        client.close()


def test_transport_retry_remains_available_after_repeated_rate_limits(monkeypatch):
    requests = []
    pauses = []

    def handle(request):
        requests.append(request)
        if len(requests) <= 2:
            return httpx.Response(429)
        if len(requests) == 3:
            raise httpx.ConnectError("temporary network error", request=request)
        return httpx.Response(200, json={"code": 0, "data": {"sz000001": {"m1": [bar()]}}})

    monkeypatch.setattr(client_module, "_pause", lambda seconds, _cancelled: pauses.append(seconds))
    client = client_module.TencentClient(transport=httpx.MockTransport(handle), request_rate=100)
    try:
        assert client.minute_page("sz000001", date(2026, 11, 16)) == [bar()]
        assert len(requests) == 4
        assert pauses == [10.0, 10.0, 0.5]
        assert client.stats_snapshot() == {
            "requests": 4, "rate_limits": 2, "retries": 3, "failures": 0,
        }
    finally:
        client.close()


def test_rate_limit_wait_can_be_cancelled(monkeypatch):
    requests = []
    client = client_module.TencentClient(
        transport=httpx.MockTransport(
            lambda request: requests.append(request) or httpx.Response(429)
        ),
        request_rate=100,
    )
    cancelled = threading.Event()

    def cancel_during_wait(_seconds, event):
        event.set()
        raise client_module.CancelledError()

    monkeypatch.setattr(client_module, "_pause", cancel_during_wait)
    try:
        with pytest.raises(client_module.CancelledError):
            client.minute_page("sz000001", date(2026, 11, 16), cancelled=cancelled)
        assert len(requests) == 1
        assert client.stats_snapshot() == {
            "requests": 1, "rate_limits": 1, "retries": 1, "failures": 0,
        }
    finally:
        client.close()


def test_install_and_standard_sync_use_the_plugin_without_other_providers(tmp_path, monkeypatch):
    from app import secrets_store
    from app.data_providers.custom import loader, packages
    from app.services import kline_sync, preferences

    monkeypatch.setattr(packages.settings, "data_dir", tmp_path)
    monkeypatch.setattr(loader, "plugins_dir", lambda: tmp_path / "builtins")
    monkeypatch.setattr(loader, "_PROVIDERS", {})
    monkeypatch.setattr(loader, "_PLUGIN_STATUS", {})
    monkeypatch.setattr(packages, "_started", set())
    for module in (preferences, secrets_store):
        monkeypatch.setattr(module, "_cache", None)
        monkeypatch.setattr(module, "_cache_sig", None)
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as bundle:
        for filename in ("plugin.yaml", "provider.py", "client.py"):
            bundle.writestr(filename, (ROOT / filename).read_bytes())
    data = archive.getvalue()
    preview, _ = packages.inspect_archive(data)
    assert preview["errors"] == []
    packages.install(data, preview["digest"], preview["revision"])
    assert loader.provider_has_dataset("tencent_minute", "minute")
    assert not loader.provider_has_dataset("tencent_minute", "daily")
    assert not loader.provider_has_dataset("tencent_minute", "full_minute")
    doc = preview["manifest"]
    installed_module = packages.import_module(doc, "provider")
    fake = FakeClient({("sz000001", date(2026, 11, 16)): [bar()]})
    monkeypatch.setattr(installed_module.TencentClient, "minute_page", fake.minute_page)
    monkeypatch.setattr(installed_module.TencentClient, "timeline", fake.timeline)
    preferences.save({"minute_data_provider": "tencent_minute"})
    monkeypatch.setattr(
        kline_sync, "get_client", lambda: pytest.fail("another upstream must not be called")
    )
    chunks = []
    kline_sync.sync_minute_batch(
        ["000001.SZ"],
        start_time=datetime(2026, 11, 16),
        end_time=datetime(2026, 11, 16, 23, 59),
        on_segment=chunks.append,
    )
    assert len(chunks) == 1
    assert chunks[0].columns == list(provider_module.SCHEMA)
    assert_frame_equal(
        chunks[0].select(list(provider_module.SCHEMA)),
        pl.DataFrame(
            {
                "symbol": ["000001.SZ"],
                "datetime": [datetime(2026, 11, 16, 9, 31)],
                "open": [12.0],
                "high": [12.2],
                "low": [11.9],
                "close": [12.1],
                "volume": [10.0],
                "amount": [None],
            },
            schema=provider_module.SCHEMA,
        ),
    )
    loader.get_provider("tencent_minute").close()


def test_full_session_preserves_all_241_minutes_and_auction_volume():
    morning = [datetime(2026, 11, 16, 9, 30) + timedelta(minutes=n) for n in range(121)]
    afternoon = [datetime(2026, 11, 16, 13, 1) + timedelta(minutes=n) for n in range(120)]
    stamps = morning + afternoon
    raw = [bar(hhmm=stamp.strftime("%H%M")) for stamp in stamps]
    lines = [
        f"{stamp:%H%M} 12.10 {(n + 1) * 10} {(n + 1) * 12100}" for n, stamp in enumerate(stamps)
    ]
    client = FakeClient({("sz000001", date(2026, 11, 16)): raw}, {"20261116": lines})
    frame = Provider(client=client).get_minute(["000001.SZ"])
    assert frame.height == 241
    assert frame["datetime"].to_list() == stamps
    assert frame["volume"].sum() == 2410
    assert frame["amount"].to_list() == [12100.0] * 241


def test_transport_failures_stop_after_two_attempts(monkeypatch):
    monkeypatch.setattr(client_module.time, "sleep", lambda _seconds: None)
    requests = []

    def handle(request):
        requests.append(request)
        raise httpx.ReadTimeout("timeout", request=request)

    client = client_module.TencentClient(transport=httpx.MockTransport(handle))
    try:
        with pytest.raises(ProviderRequestError, match="超时"):
            client.minute_page("sz000001", date(2026, 11, 16))
        assert len(requests) == 2
    finally:
        client.close()


def test_minute_request_failure_propagates_without_reading_optional_timeline():
    client = FakeClient({("sz000001", date(2026, 11, 16)): ProviderRequestError("upstream failed")})
    with pytest.raises(ProviderRequestError, match="upstream failed"):
        Provider(client=client).get_minute(["000001.SZ"])
    assert not client.timeline_calls


def test_five_symbols_overlap_and_each_paginates_independently():
    symbols = ["000001.SZ", "600000.SH", "510300.SH", "159915.SZ", "512800.SH"]
    codes = ["sz000001", "sh600000", "sh510300", "sz159915", "sh512800"]
    recent = date(2026, 11, 16)
    previous_cursor = date(2026, 11, 15)
    barrier = threading.Barrier(5, timeout=2)
    lock = threading.Lock()
    finished = set()
    peak = 0
    active = 0

    class ConcurrentClient(FakeClient):
        def minute_page(self, code, end_day, *, cancelled=None):
            nonlocal active, peak
            with lock:
                if end_day == previous_cursor:
                    assert (code, recent) in finished
                active += 1
                peak = max(peak, active)
            try:
                barrier.wait()
                return super().minute_page(code, end_day, cancelled=cancelled)
            finally:
                with lock:
                    active -= 1
                    finished.add((code, end_day))

    pages = {
        (code, cursor): [bar(day)]
        for code in codes
        for cursor, day in [(recent, "20261116"), (previous_cursor, "20261113")]
    }
    client = ConcurrentClient(pages)
    progress = []
    caller_thread = threading.get_ident()

    def on_progress(cur, total):
        assert threading.get_ident() == caller_thread
        progress.append((cur, total))

    frame = Provider(client=client).get_minute(
        symbols,
        datetime(2026, 11, 13),
        datetime(2026, 11, 16, 23, 59),
        on_chunk_done=on_progress,
    )
    assert peak == 5
    assert frame.height == 10
    assert frame.group_by("symbol").len()["len"].to_list() == [2] * 5
    assert len(client.calls) == 10
    assert sorted(client.timeline_calls) == sorted(codes)
    assert progress[0] == (0, 5)
    assert progress[-1] == (5, 5)
    assert all(left[0] <= right[0] for left, right in pairwise(progress))


def test_cancellation_while_requests_are_running_stops_pages_and_joins_workers():
    started = threading.Barrier(3, timeout=2)
    all_started = threading.Event()
    lock = threading.Lock()
    active = 0
    callbacks = 0
    cancellation = RuntimeError("user cancelled")

    class WaitingClient(FakeClient):
        def minute_page(self, code, end_day, *, cancelled=None):
            nonlocal active
            with lock:
                active += 1
                self.calls.append((code, end_day))
            try:
                started.wait()
                all_started.set()
                assert cancelled is not None
                assert cancelled.wait(2)
                raise CancelledError()
            finally:
                with lock:
                    active -= 1

    def on_progress(_cur, _total):
        nonlocal callbacks
        callbacks += 1
        if all_started.is_set():
            raise cancellation

    client = WaitingClient()
    with pytest.raises(RuntimeError) as raised:
        Provider(client=client).get_minute(
            ["000001.SZ", "600000.SH", "510300.SH", "159915.SZ"],
            start_time=datetime(2026, 11, 13),
            on_chunk_done=on_progress,
        )
    assert raised.value is cancellation
    assert active == 0
    assert len(client.calls) == 4
    assert callbacks >= 2
    assert not client.timeline_calls


def test_stream_close_does_not_request_the_next_symbol_group_or_date(monkeypatch):
    day = date(2026, 11, 16)
    codes = ["sz000001", "sh600000", "sh510300", "sz159915", "sh512800", "sh588000"]
    client = FakeClient({(code, day): [bar()] for code in codes})
    monkeypatch.setattr(provider_module, "OUTPUT_ROWS", 1)
    stream = Provider(client=client).iter_minute(
        ["000001.SZ", "600000.SH", "510300.SH", "159915.SZ", "512800.SH", "588000.SH"],
        start_time=datetime(2026, 11, 13),
    )
    assert next(stream).height == 1
    stream.close()
    assert 1 <= len(client.calls) <= 5
    assert all(code != "sh588000" and cursor == day for code, cursor in client.calls)


def test_short_output_frames_keep_all_rows(monkeypatch):
    monkeypatch.setattr(provider_module, "OUTPUT_ROWS", 2)
    client = FakeClient({
        ("sz000001", date(2026, 11, 16)): [bar(hhmm=f"093{n}") for n in range(5)]
    })
    frames = list(Provider(client=client).iter_minute(["000001.SZ"]))
    assert [frame.height for frame in frames] == [2, 2, 1]
    assert pl.concat(frames)["datetime"].n_unique() == 5


def test_exhausted_429_keeps_other_symbols_running_and_records_failure(monkeypatch):
    requests = []
    pauses = []

    def handle(request):
        requests.append(request)
        code = request.url.params.get("param", "").split(",")[0] or request.url.params["code"]
        if (
            code == "sz000001"
            and request.url.path.endswith("mkline")
            and sum(
                item.url.path.endswith("mkline")
                and item.url.params.get("param", "").split(",")[0] == code
                for item in requests
            ) < 3
        ):
            return httpx.Response(429)
        data = {"m1": [bar()]} if request.url.path.endswith("mkline") else {"data": []}
        return httpx.Response(200, json={"code": 0, "data": {code: data}})

    monkeypatch.setattr(client_module, "_pause", lambda seconds, _cancelled: pauses.append(seconds))
    client = client_module.TencentClient(transport=httpx.MockTransport(handle), request_rate=100)
    source = Provider(client=client)
    frames = []
    try:
        frames.extend(source.iter_minute(["000001.SZ", "600000.SH"]))
        assert sum(request.url.path.endswith("mkline") for request in requests) == 4
        assert sum(request.url.path.endswith("query") for request in requests) == 2
        assert pauses == [10.0, 10.0]
        assert source.last_request_stats == {
            "requests": 6,
            "rate_limits": 2,
            "retries": 2,
            "failures": 0,
            "failed_symbols": 0,
            "failed_symbol_samples": [],
        }
        assert sum(frame.filter(pl.col("symbol") == "000001.SZ").height for frame in frames) == 1
        assert sum(frame.filter(pl.col("symbol") == "600000.SH").height for frame in frames) == 1
    finally:
        client.close()


def test_worker_pool_refills_as_each_symbol_finishes(monkeypatch):
    monkeypatch.setattr(provider_module, "MAX_WORKERS", 2)
    release_slow = threading.Event()
    slow_finished = threading.Event()
    fast_finished = threading.Event()
    third_started_before_slow_finished = []
    lock = threading.Lock()

    class RefillClient(FakeClient):
        def minute_page(self, code, end_day, *, cancelled=None):
            if code == "sz000001":
                release_slow.wait(timeout=2)
                slow_finished.set()
                return [bar()]
            if code == "sh600000":
                fast_finished.set()
                return [bar()]
            if code == "sz000002":
                with lock:
                    third_started_before_slow_finished.append(not slow_finished.is_set())
                release_slow.set()
                return [bar()]
            raise AssertionError(code)

    client = RefillClient()
    try:
        frame = Provider(client=client).get_minute(
            ["000001.SZ", "600000.SH", "000002.SZ"],
            start_time=datetime(2026, 11, 16),
            end_time=datetime(2026, 11, 16, 23, 59),
        )
        assert fast_finished.is_set()
        assert third_started_before_slow_finished == [True]
        assert frame["symbol"].n_unique() == 3
    finally:
        release_slow.set()
        client.close()


def test_five_concurrent_requests_share_the_token_bucket_rate():
    starts = []
    lock = threading.Lock()

    def handle(request):
        with lock:
            starts.append(time.monotonic())
        code = request.url.params["param"].split(",")[0]
        return httpx.Response(200, json={"code": 0, "data": {code: {"m1": [bar()]}}})

    client = client_module.TencentClient(transport=httpx.MockTransport(handle))
    try:
        codes = ["sz000001", "sh600000", "sh510300", "sz159915", "sh512800"]
        with ThreadPoolExecutor(max_workers=5) as executor:
            results = list(executor.map(
                lambda code: client.minute_page(code, date(2026, 11, 16)),
                codes,
            ))
        assert all(rows == [bar()] for rows in results)
        assert len(starts) == 5
        assert all(right - left >= 0.19 for left, right in pairwise(starts))
    finally:
        client.close()


def full_day(day, symbol):
    morning = [datetime.combine(day, datetime.min.time()).replace(hour=9, minute=31)
               + timedelta(minutes=n) for n in range(120)]
    afternoon = [datetime.combine(day, datetime.min.time()).replace(hour=13, minute=1)
                 + timedelta(minutes=n) for n in range(120)]
    raw = [bar(stamp.strftime("%Y%m%d"), stamp.strftime("%H%M")) for stamp in morning + afternoon]
    frame = pl.DataFrame(provider_module._parse_bars(raw, symbol), schema=provider_module.SCHEMA)
    return raw, frame


@pytest.mark.parametrize("asset_type", ["stock", "etf"])
def test_resume_skips_complete_days_but_fetches_holes_and_duplicate_minutes(tmp_path, asset_type):
    from app.services import kline_sync

    day = date(2026, 11, 13)
    table = "kline_minute" if asset_type == "stock" else "kline_etf_minute"
    raw, complete = full_day(day, "000001.SZ")
    with_hole = complete.filter(pl.col("datetime") != datetime(2026, 11, 13, 10, 20))
    duplicate = pl.concat([with_hole, with_hole.head(1)]).with_columns(pl.lit("510300.SH").alias("symbol"))
    partition = tmp_path / table / f"date={day}"
    partition.mkdir(parents=True)
    pl.concat([
        complete,
        with_hole.with_columns(pl.lit("600000.SH").alias("symbol")),
        duplicate,
    ]).write_parquet(partition / "part.parquet")
    client = FakeClient({("sh600000", day): raw, ("sh510300", day): raw})
    progress = []
    frames = list(Provider(client=client).iter_minute(
        ["000001.SZ", "600000.SH", "510300.SH"],
        datetime(2026, 11, 13), datetime(2026, 11, 13, 15, 5),
        asset_type=asset_type, on_chunk_done=lambda cur, total: progress.append((cur, total)),
    ))
    assert sorted(client.calls) == [("sh510300", day), ("sh600000", day)]
    incoming = pl.concat(frames)
    assert set(incoming["symbol"]) == {"600000.SH", "510300.SH"}
    assert incoming.height == 480
    for frame in frames:
        kline_sync._write_minute_partition(frame, tmp_path / table)
    saved = pl.read_parquet(partition / "part.parquet")
    assert saved.height == 720
    assert_frame_equal(saved.filter(pl.col("symbol") == "000001.SZ"), complete)
    assert progress[-1] == (3, 3)
    assert not list((tmp_path / "plugin_cache").rglob("*.json"))


def test_resume_does_not_use_another_asset_or_skip_the_current_day(tmp_path):
    from app.services import kline_sync

    symbols = ["510300.SH"]
    for day in (date(2026, 11, 13), date(2026, 11, 16)):
        raw, frame = full_day(day, symbols[0])
        kline_sync._write_minute_partition(frame, tmp_path / "kline_minute")
        if day.day == 16:
            kline_sync._write_minute_partition(frame, tmp_path / "kline_etf_minute")
        client = FakeClient({("sh510300", day): raw})
        source = Provider(client=client)
        for _ in range(2):
            frames = list(source.iter_minute(
                symbols, datetime.combine(day, datetime.min.time()),
                datetime.combine(day, datetime.min.time()).replace(hour=16), asset_type="etf",
            ))
            assert sum(frame.height for frame in frames) == 240
        assert client.calls == [("sh510300", day)] * 2


def test_failed_sync_resumes_original_window_after_restart_and_skips_saved_days(tmp_path):
    from app.services import kline_sync

    symbols = ["000001.SZ", "600000.SH", "510300.SH", "159915.SZ"]
    codes = ["sz000001", "sh600000", "sh510300", "sz159915"]
    newer, older = date(2026, 11, 13), date(2026, 11, 12)
    recent_raw, _ = full_day(newer, symbols[0])
    older_raw, _ = full_day(older, symbols[0])
    first = FakeClient({
        **{(code, newer): recent_raw for code in codes},
        **{(code, older): ProviderRequestError("interrupted") for code in codes},
    })
    folder = tmp_path / "kline_minute"
    with pytest.raises(ProviderRequestError, match="interrupted"):
        for frame in Provider(client=first).iter_minute(
            symbols, datetime(2026, 11, 12), datetime(2026, 11, 13, 16),
        ):
            kline_sync._write_minute_partition(frame, folder)
    saved = pl.read_parquet(folder / f"date={newer}" / "part.parquet")
    assert saved.height == 960
    assert list((tmp_path / "plugin_cache").rglob("*.json"))
    second = FakeClient({
        **{(code, newer): recent_raw for code in codes},
        **{(code, older): older_raw for code in codes},
    })
    source = Provider(client=second)
    for frame in source.iter_minute(
        symbols, datetime(2026, 11, 13, 15), datetime(2026, 11, 13, 16),
    ):
        kline_sync._write_minute_partition(frame, folder)
    assert set(second.calls) == {(code, older) for code in codes}
    assert not list((tmp_path / "plugin_cache").rglob("*.json"))
    for day in (newer, older):
        saved = pl.read_parquet(folder / f"date={day}" / "part.parquet")
        assert saved.height == 960
        assert saved.select(pl.struct("symbol", "datetime").n_unique()).item() == 960
    third = FakeClient()
    assert list(Provider(client=third).iter_minute(
        symbols, datetime(2026, 11, 12), datetime(2026, 11, 13, 16),
    )) == []
    assert third.calls == []
    assert third.timeline_calls == []


def test_read_only_get_minute_still_returns_data_when_history_is_already_saved(tmp_path):
    from app.services import kline_sync

    day = date(2026, 11, 13)
    raw, saved = full_day(day, "000001.SZ")
    kline_sync._write_minute_partition(saved, tmp_path / "kline_minute")
    client = FakeClient({("sz000001", day): raw})
    actual = Provider(client=client).get_minute(["000001.SZ"], end_time=datetime(2026, 11, 13, 16))
    assert_frame_equal(actual, saved)
    assert client.calls == [("sz000001", day)]


def test_host_sync_resumes_after_latest_table_time_would_skip_other_symbols(tmp_path, monkeypatch):
    from app.services import kline_sync
    from app.tickflow.capabilities import CapabilitySet
    from app.tickflow.repository import DataStore, KlineRepository

    now = datetime(2026, 11, 13, 16)
    monkeypatch.setattr(provider_module, "_now", lambda: now)
    monkeypatch.setattr(kline_sync, "cn_now", lambda: now.replace(tzinfo=provider_module.BEIJING))
    monkeypatch.setattr(kline_sync, "_selected_minute_provider_name", lambda: "tencent_minute")
    monkeypatch.setattr(kline_sync, "get_client", lambda: pytest.fail("不可跨源取数"))
    repo = KlineRepository(DataStore(tmp_path))
    symbols = ["000001.SZ", "600000.SH", "510300.SH", "159915.SZ"]
    codes = ["sz000001", "sh600000", "sh510300", "sz159915"]
    newer, older = date(2026, 11, 13), date(2026, 11, 12)
    recent_raw, _ = full_day(newer, symbols[0])
    older_raw, _ = full_day(older, symbols[0])
    source_stamp = kline_sync.MinuteSourceStamp(tmp_path, "tencent_minute", b"test")
    monkeypatch.setattr(kline_sync, "minute_source_stamp", lambda: source_stamp)
    client = FakeClient({
        **{(code, newer): recent_raw for code in codes},
        **{(code, older): ProviderRequestError("interrupted") for code in codes},
    })
    selected = [Provider(client=client)]
    monkeypatch.setattr(kline_sync, "_resolve_minute_provider", lambda _: (selected[0], False, None))
    try:
        with pytest.raises(ProviderRequestError, match="interrupted"):
            kline_sync.sync_and_persist_minute(symbols, repo, CapabilitySet(), days=1)
        assert repo.get_minute(symbols[0], newer).height == 240
        assert repo.get_minute(symbols[-1], newer).height == 240
        monkeypatch.setattr(provider_module, "_now", lambda: datetime(2026, 11, 16, 8))
        second = FakeClient({
            **{(code, newer): recent_raw for code in codes},
            **{(code, older): older_raw for code in codes},
        })
        selected[0] = Provider(client=second)
        kline_sync.sync_and_persist_minute(symbols, repo, CapabilitySet(), days=1)
        assert set(second.calls) == {(code, older) for code in codes}
        for symbol in symbols:
            for day in (newer, older):
                assert repo.get_minute(symbol, day).height == 240
    finally:
        repo.db.close()
