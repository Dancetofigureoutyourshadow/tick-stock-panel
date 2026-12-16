"""Offline contract tests for the ELTDX minute plugin."""
from __future__ import annotations

import importlib
import io
import sys
import types
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import polars as pl
import pytest
import yaml
from app.data_providers.base import ProviderRequestError
from app.data_providers.custom import packages

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "_test_eltdx_minute"
package = types.ModuleType(PACKAGE)
package.__path__ = [str(ROOT)]
sys.modules[PACKAGE] = package
provider_module = importlib.import_module(f"{PACKAGE}.provider")
client_module = importlib.import_module(f"{PACKAGE}.client")
Provider = provider_module.Provider
SCHEMA = provider_module.SCHEMA
BJ = timezone(timedelta(hours=8))


class FakeBar:
    def __init__(
        self,
        stamp: datetime,
        *,
        open_price: float = 10.0,
        high: float = 10.2,
        low: float = 9.9,
        close: float = 10.1,
        volume: float = 10.0,
        amount: float | None = 1010.0,
    ) -> None:
        self.time = stamp
        self.open = open_price
        self.high = high
        self.low = low
        self.close = close
        self.volume_lots = volume
        self.amount = amount


class FakeSeries:
    def __init__(self, bars: list[FakeBar]) -> None:
        self.bars = tuple(bars)


class FakeClient:
    def __init__(self, pages: dict | None = None) -> None:
        self.pages = pages or {}
        self.calls: list[tuple[str, int, int]] = []
        self.closed = False

    def minute_page(self, symbol: str, *, start: int = 0, count: int = 800):
        self.calls.append((symbol, start, count))
        item = self.pages.get((symbol, start), [])
        if isinstance(item, Exception):
            raise item
        return FakeSeries(list(item))

    def close(self) -> None:
        self.closed = True


@pytest.fixture(autouse=True)
def fixed_now(monkeypatch):
    monkeypatch.setattr(provider_module, "_now", lambda: datetime(2026, 11, 27, 20, 0))


def _bar(day: str = "2026-11-27", clock: str = "09:31", **kwargs) -> FakeBar:
    year, month, date = map(int, day.split("-"))
    hour, minute = map(int, clock.split(":"))
    return FakeBar(datetime(year, month, date, hour, minute, tzinfo=BJ), **kwargs)


def test_manifest_declares_only_minute():
    doc = yaml.safe_load((ROOT / "plugin.yaml").read_text(encoding="utf-8"))
    assert doc["name"] == "eltdx_minute"
    assert doc["datasets"] == ["minute"]
    assert doc["entry"] == "provider:Provider"
    assert doc["check"] == "provider:availability"


def test_config_declares_only_minute_and_history_depth():
    source = Provider(client=FakeClient())
    assert set(source.config.datasets) == {"minute"}
    assert source.name == "eltdx_minute"
    assert source.minute_history_days == 90
    source.close()


def test_symbol_normalization():
    assert client_module.normalize_symbol("000001.SZ") == "sz000001"
    assert client_module.normalize_symbol("600519.SH") == "sh600519"
    assert client_module.normalize_symbol("920001.BJ") == "bj920001"
    with pytest.raises(ValueError):
        client_module.normalize_symbol("000001")


def test_minute_units_and_beijing_wallclock():
    client = FakeClient(
        {
            ("000001.SZ", 0): [
                _bar("2026-11-27", "09:31", volume=1234.0, amount=1_500_000.0),
                _bar("2026-11-27", "15:00", volume=386.0, amount=486_962.0),
            ]
        }
    )
    frame = Provider(client=client).get_minute(
        ["000001.SZ"],
        start_time=datetime(2026, 11, 27),
        end_time=datetime(2026, 11, 27, 23, 59),
    )
    assert frame.columns == list(SCHEMA)
    assert frame.schema["datetime"] == pl.Datetime("us")
    assert frame["datetime"].to_list() == [
        datetime(2026, 11, 27, 9, 31),
        datetime(2026, 11, 27, 15, 0),
    ]
    assert frame["volume"].to_list() == [1234.0, 386.0]
    assert frame["amount"].to_list() == [1_500_000.0, 486_962.0]


def test_pagination_stops_at_requested_start_and_empty_page():
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(provider_module, "PAGE_SIZE", 2)
    client = FakeClient(
        {
            ("000001.SZ", 0): [_bar("2026-11-26"), _bar("2026-11-27")],
            ("000001.SZ", 2): [_bar("2026-11-24"), _bar("2026-11-25")],
            ("000001.SZ", 4): [],
        }
    )
    try:
        frame = Provider(client=client).get_minute(
            ["000001.SZ"],
            start_time=datetime(2026, 11, 25),
            end_time=datetime(2026, 11, 27, 23, 59),
        )
    finally:
        monkeypatch.undo()
    assert client.calls == [
        ("000001.SZ", 0, 2),
        ("000001.SZ", 2, 2),
    ]
    assert frame["datetime"].dt.strftime("%Y-%m-%d").to_list() == [
        "2026-11-25",
        "2026-11-26",
        "2026-11-27",
    ]


def test_pagination_limit_is_explicit(monkeypatch):
    monkeypatch.setattr(provider_module, "PAGE_SIZE", 2)
    monkeypatch.setattr(provider_module, "MAX_PAGES", 1)
    client = FakeClient(
        {("000001.SZ", 0): [_bar("2026-11-26"), _bar("2026-11-27")]}
    )
    with pytest.raises(ProviderRequestError, match="分页"):
        Provider(client=client).get_minute(
            ["000001.SZ"],
            start_time=datetime(2026, 1, 1),
            end_time=datetime(2026, 11, 27, 23, 59),
        )


def test_empty_result_keeps_typed_schema():
    source = Provider(client=FakeClient())
    frame = source.get_minute(["000001.SZ"], datetime(2020, 1, 1), datetime(2020, 1, 2))
    assert frame.is_empty()
    assert frame.schema == SCHEMA
    assert source.get_minute([]).is_empty()


@pytest.mark.parametrize("kwargs", [{"freq": "5m"}, {"asset_type": "future"}])
def test_unsupported_modes_fail_before_network(kwargs):
    client = FakeClient()
    with pytest.raises(ProviderRequestError):
        Provider(client=client).get_minute(["000001.SZ"], **kwargs)
    assert not client.calls


def test_index_minute_is_degraded_without_network(caplog):
    client = FakeClient()
    frame = Provider(client=client).get_minute(["000001.SH"], asset_type="index")
    assert frame.is_empty()
    assert not client.calls
    assert "指数" in caplog.text


def test_invalid_symbol_fails_before_network():
    client = FakeClient()
    with pytest.raises(ProviderRequestError):
        Provider(client=client).get_minute(["000001"])
    assert not client.calls


def test_vendor_failure_propagates_as_provider_error():
    client = FakeClient({("000001.SZ", 0): ProviderRequestError("upstream failed")})
    with pytest.raises(ProviderRequestError, match="upstream failed"):
        Provider(client=client).get_minute(["000001.SZ"])


def test_stream_groups_output_and_reports_progress(monkeypatch):
    monkeypatch.setattr(provider_module, "OUTPUT_ROWS", 1)
    client = FakeClient(
        {
            ("000001.SZ", 0): [_bar()],
            ("600000.SH", 0): [_bar()],
        }
    )
    progress: list[tuple[int, int]] = []
    frames = list(
        Provider(client=client).iter_minute(
            ["000001.SZ", "600000.SH"],
            start_time=datetime(2026, 11, 27),
            end_time=datetime(2026, 11, 27, 23, 59),
            on_chunk_done=lambda cur, total: progress.append((cur, total)),
        )
    )
    assert [frame.height for frame in frames] == [1, 1]
    assert progress[0] == (0, 2)
    assert progress[-1] == (2, 2)


def test_test_dataset_preview():
    client = FakeClient(
        {
            ("000001.SZ", 0): [
                _bar("2026-11-27", "09:31", volume=10.0, amount=1010.0),
                _bar("2026-11-27", "09:32", volume=20.0, amount=2020.0),
            ]
        }
    )
    result = Provider(client=client).test_dataset("minute", ["000001.SZ"])
    assert result["rows"] == 2
    assert result["preview"][0]["datetime"].startswith("2026-11-27")
    assert result["amount_rows"] == 2


def test_test_dataset_rejects_unknown_dataset():
    source = Provider(client=FakeClient())
    assert "minute" in source.test_dataset("daily", ["000001.SZ"])["error"]


@pytest.mark.parametrize(
    "available,version,expected",
    [
        (False, "", False),
        (True, "3.3.6", False),
        (True, "3.3.7", True),
        (True, "", True),
    ],
)
def test_availability(monkeypatch, available, version, expected):
    monkeypatch.setattr(provider_module, "_module_available", lambda: available)
    monkeypatch.setattr(provider_module, "_module_version", lambda: version)
    monkeypatch.setattr(provider_module, "_load_native_library", lambda: None)
    ok, reason = provider_module.availability()
    assert ok is expected
    assert isinstance(reason, str) and reason


def test_availability_rejects_unloadable_native_library(monkeypatch):
    def fail():
        raise OSError("native load failed")

    monkeypatch.setattr(provider_module, "_module_available", lambda: True)
    monkeypatch.setattr(provider_module, "_module_version", lambda: "3.3.7")
    monkeypatch.setattr(provider_module, "_load_native_library", fail)
    ok, reason = provider_module.availability()
    assert not ok
    assert "原生扩展无法加载" in reason


def test_close_is_idempotent():
    client = FakeClient()
    source = Provider(client=client)
    source.close()
    source.close()
    assert client.closed


def test_plugin_zip_is_inspectable(monkeypatch):
    """The source package shape must pass the host's static preview."""
    monkeypatch.setattr(packages, "compatibility", lambda _doc: [])
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for filename in ("plugin.yaml", "provider.py", "client.py", "README.md", "requirements.txt"):
            archive.writestr(filename, (ROOT / filename).read_bytes())
    preview, files = packages.inspect_archive(buffer.getvalue())
    assert preview["errors"] == []
    assert preview["manifest"]["name"] == "eltdx_minute"
    assert preview["manifest"]["datasets"] == ["minute"]
    assert set(files) == {"plugin.yaml", "provider.py", "client.py", "README.md", "requirements.txt"}


def test_time_contract_stays_fail_closed():
    contract = Provider(client=FakeClient()).minute_time_contract()

    assert contract["bar_label"] == "unknown"
    assert contract["bar_closed_proven"] is False
    assert contract["source_lunch_mapping_proven"] is False
