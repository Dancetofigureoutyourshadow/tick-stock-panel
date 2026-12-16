from __future__ import annotations

import importlib
import sys
import types
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest
from app.data_providers.base import ProviderRequestError

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "_test_sina_depth"
package = types.ModuleType(PACKAGE)
package.__path__ = [str(ROOT)]
sys.modules[PACKAGE] = package
provider_module = importlib.import_module(f"{PACKAGE}.provider")
client_module = importlib.import_module(f"{PACKAGE}.client")
Provider = provider_module.Provider
SinaDepthClient = client_module.SinaDepthClient

# 2026-11-18 盘中实测样本 (浦发银行), 量单位为股, 字段 30/31 为快照日期/时间。
LIVE_LINE = (
    'var hq_str_sh600000="浦发银行,10.760,10.860,10.770,10.890,10.750,10.770,10.780,'
    '21948676,237245042.000,73700,10.770,264800,10.760,328800,10.750,122600,10.740,'
    '129600,10.730,17800,10.780,90500,10.790,60200,10.800,51100,10.810,56100,10.820,'
    '2026-11-18,10:49:41,00,";'
)
LIVE_TS = int(
    datetime(2026, 11, 18, 10, 49, 41, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp() * 1000
)


def live_fields() -> list[str]:
    return LIVE_LINE.split('"')[1].split(",")


def make_fields(bid=None, ask=None, date="2026-11-18", clock="10:49:41") -> list[str]:
    bid = bid or [(10000, 10.0), (20000, 9.99), (30000, 9.98), (40000, 9.97), (50000, 9.96)]
    ask = ask or [(10000, 10.01), (20000, 10.02), (30000, 10.03), (40000, 10.04), (50000, 10.05)]
    fields = ["样本", "10.00", "10.00", "10.00", "10.10", "9.90", "10.00", "10.01", "0", "0"]
    for volume, price in bid:
        fields += [str(volume), str(price)]
    for volume, price in ask:
        fields += [str(volume), str(price)]
    fields += [date, clock, "00", ""]
    return fields


class FakeClient:
    def __init__(self, lines=None):
        self.lines = lines if lines is not None else {}
        self.calls = []
        self.closed = False

    def depth_lines(self, codes):
        self.calls.append(list(codes))
        if isinstance(self.lines, Exception):
            raise self.lines
        return {code: self.lines[code] for code in codes if code in self.lines}

    def close(self):
        self.closed = True


def test_live_sample_converts_shares_to_lots():
    client = FakeClient({"sh600000": live_fields()})
    depth = Provider(client=client).get_depth_batch(["600000.SH"])
    assert client.calls == [["sh600000"]]
    assert depth == {
        "600000.SH": {
            "bid_prices": [10.77, 10.76, 10.75, 10.74, 10.73],
            "bid_volumes": [737, 2648, 3288, 1226, 1296],
            "ask_prices": [10.78, 10.79, 10.80, 10.81, 10.82],
            "ask_volumes": [178, 905, 602, 511, 561],
            "timestamp": LIVE_TS,
        }
    }
    assert set(Provider(client=client).config.datasets) == {"depth5"}


def test_odd_lot_shares_keep_fractional_lots():
    fields = make_fields(bid=[(250, 10.0)] + [(100, 9.9)] * 4)
    depth = Provider(client=FakeClient({"sh688981": fields})).get_depth_batch(["688981.SH"])
    assert depth["688981.SH"]["bid_volumes"][0] == 2.5


def test_sealed_limit_up_zero_ask_book_is_kept():
    fields = make_fields(ask=[(0, 0)] * 5)
    depth = Provider(client=FakeClient({"sh600000": fields})).get_depth_batch(["600000.SH"])
    entry = depth["600000.SH"]
    assert entry["ask_prices"] == [0.0] * 5
    assert entry["ask_volumes"] == [0] * 5
    assert entry["bid_volumes"][0] == 100


def test_sealed_limit_down_zero_bid_book_is_kept():
    fields = make_fields(bid=[(0, 0)] * 5)
    depth = Provider(client=FakeClient({"sz000001": fields})).get_depth_batch(["000001.SZ"])
    entry = depth["000001.SZ"]
    assert entry["bid_prices"] == [0.0] * 5
    assert entry["bid_volumes"] == [0] * 5


def test_internal_chunking_dedupe_and_symbol_filter():
    symbols = [f"{600000 + i}.SH" for i in range(130)]
    symbols += ["600000.SH", "920002.BJ", "not-a-symbol", "600000.XX"]
    client = FakeClient()
    depth = Provider(client=client).get_depth_batch(symbols)
    assert [len(call) for call in client.calls] == [60, 60, 11]
    assert client.calls[0][0] == "sh600000"
    assert client.calls[-1][-1] == "bj920002"
    assert all(code.startswith(("sh", "sz", "bj")) for call in client.calls for code in call)
    assert depth == {}


def test_bj_symbol_uses_same_layout():
    client = FakeClient({"bj920002": make_fields()})
    depth = Provider(client=client).get_depth_batch(["920002.BJ"])
    assert depth["920002.BJ"]["bid_volumes"][0] == 100
    assert client.calls == [["bj920002"]]


def test_missing_line_and_bad_fields_are_omitted():
    client = FakeClient({
        "sh600000": make_fields(),
        "sh600001": make_fields()[:20],
        "sh600002": make_fields(bid=[("abc", 10.0)] + [(100, 9.9)] * 4),
        "sh600003": make_fields(ask=[(100, -1.0)] + [(100, 10.0)] * 4),
    })
    depth = Provider(client=client).get_depth_batch(
        ["600000.SH", "600001.SH", "600002.SH", "600003.SH", "600004.SH"]
    )
    assert set(depth) == {"600000.SH"}


def test_bad_timestamp_falls_back_to_local_clock(monkeypatch):
    monkeypatch.setattr(provider_module, "_now_ms", lambda: 1234567890123)
    fields = make_fields(date="garbage", clock="99:99:99")
    depth = Provider(client=FakeClient({"sh600000": fields})).get_depth_batch(["600000.SH"])
    assert depth["600000.SH"]["timestamp"] == 1234567890123


def test_request_error_propagates_without_fallback():
    client = FakeClient(ProviderRequestError("新浪五档接口返回 HTTP 429"))
    with pytest.raises(ProviderRequestError, match="429"):
        Provider(client=client).get_depth_batch(["600000.SH"])


def test_empty_symbols_skip_request():
    client = FakeClient()
    assert Provider(client=client).get_depth_batch([]) == {}
    assert Provider(client=client).get_depth_batch(["920002.XX"]) == {}
    assert client.calls == []


def test_test_dataset_success_and_zero_rows():
    ok = Provider(client=FakeClient({"sh600000": live_fields()}))
    result = ok.test_dataset("depth5", symbols=["600000.SH"])
    assert result["rows"] == 1
    assert result["preview"][0]["symbol"] == "600000.SH"
    assert "error" not in result

    empty = Provider(client=FakeClient())
    result = empty.test_dataset("depth5", symbols=["600000.SH"])
    assert result["rows"] == 0
    assert "error" in result

    wrong = Provider(client=FakeClient()).test_dataset("daily")
    assert "error" in wrong


def test_test_dataset_request_error_reported():
    client = FakeClient(ProviderRequestError("连接失败"))
    result = Provider(client=client).test_dataset("depth5")
    assert result["rows"] == 0
    assert "连接失败" in result["error"]


def test_availability_is_local_only():
    ok, message = provider_module.availability()
    assert ok is True
    assert isinstance(message, str)


def test_close_delegates_to_client():
    client = FakeClient()
    Provider(client=client).close()
    assert client.closed


def _client_with(handler) -> SinaDepthClient:
    return SinaDepthClient(transport=httpx.MockTransport(handler))


def test_client_sends_referer_and_decodes_gbk(monkeypatch):
    monkeypatch.setattr(client_module.time, "sleep", lambda _s: None)
    seen = []

    def handler(request):
        seen.append((str(request.url), request.headers.get("referer")))
        return httpx.Response(200, content=LIVE_LINE.encode("gbk"))

    client = _client_with(handler)
    rows = client.depth_lines(["sh600000"])
    assert seen == [("https://hq.sinajs.cn/list=sh600000", "https://finance.sina.com.cn/")]
    assert rows["sh600000"][0] == "浦发银行"
    assert rows["sh600000"][10] == "73700"
    client.close()


def test_client_unknown_codes_return_empty(monkeypatch):
    monkeypatch.setattr(client_module.time, "sleep", lambda _s: None)
    client = _client_with(
        lambda request: httpx.Response(200, content=b'var hq_str_sh999999="";')
    )
    assert client.depth_lines(["sh999999"]) == {}
    client.close()


def test_client_429_fails_immediately_without_retry(monkeypatch):
    monkeypatch.setattr(client_module.time, "sleep", lambda _s: None)
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(429)

    client = _client_with(handler)
    with pytest.raises(ProviderRequestError, match="429"):
        client.depth_lines(["sh600000"])
    assert len(calls) == 1
    client.close()


def test_client_retries_once_on_5xx(monkeypatch):
    monkeypatch.setattr(client_module.time, "sleep", lambda _s: None)
    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(503)
        return httpx.Response(200, content=LIVE_LINE.encode("gbk"))

    client = _client_with(handler)
    assert "sh600000" in client.depth_lines(["sh600000"])
    assert len(calls) == 2
    client.close()


def test_client_retries_once_on_transport_error(monkeypatch):
    monkeypatch.setattr(client_module.time, "sleep", lambda _s: None)
    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) == 1:
            raise httpx.ConnectError("boom", request=request)
        return httpx.Response(200, content=LIVE_LINE.encode("gbk"))

    client = _client_with(handler)
    assert "sh600000" in client.depth_lines(["sh600000"])
    assert len(calls) == 2
    client.close()


def test_client_transport_error_twice_raises(monkeypatch):
    monkeypatch.setattr(client_module.time, "sleep", lambda _s: None)

    def handler(request):
        raise httpx.ConnectError("boom", request=request)

    client = _client_with(handler)
    with pytest.raises(ProviderRequestError, match="连接失败或超时"):
        client.depth_lines(["sh600000"])
    client.close()


def test_client_structure_change_raises(monkeypatch):
    monkeypatch.setattr(client_module.time, "sleep", lambda _s: None)
    client = _client_with(lambda request: httpx.Response(200, content=b"<html>blocked</html>"))
    with pytest.raises(ProviderRequestError, match="结构变化"):
        client.depth_lines(["sh600000"])
    client.close()


def test_client_invalid_gbk_raises(monkeypatch):
    monkeypatch.setattr(client_module.time, "sleep", lambda _s: None)
    client = _client_with(
        lambda request: httpx.Response(200, content=b'var hq_str_sh600000="\xff\xfe";')
    )
    with pytest.raises(ProviderRequestError, match="GBK"):
        client.depth_lines(["sh600000"])
    client.close()