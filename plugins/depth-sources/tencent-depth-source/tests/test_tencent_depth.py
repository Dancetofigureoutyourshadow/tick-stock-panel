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
PACKAGE = "_test_tencent_depth"
package = types.ModuleType(PACKAGE)
package.__path__ = [str(ROOT)]
sys.modules[PACKAGE] = package
provider_module = importlib.import_module(f"{PACKAGE}.provider")
client_module = importlib.import_module(f"{PACKAGE}.client")
Provider = provider_module.Provider
TencentDepthClient = client_module.TencentDepthClient

# 2026-11-18 盘中实测样本 (浦发银行), 字段 9..28 为五档, 30 为快照时间。
LIVE_LINE = (
    'v_sh600000="1~浦发银行~600000~10.77~10.86~10.76~219487~99663~119802~'
    '10.77~737~10.76~2648~10.75~3288~10.74~1226~10.73~1296~'
    '10.78~178~10.79~905~10.80~602~10.81~511~10.82~561~~20261118104941";'
)
LIVE_TS = int(
    datetime(2026, 11, 18, 10, 49, 41, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp() * 1000
)


def live_fields() -> list[str]:
    return LIVE_LINE.split('"')[1].split("~")


def make_fields(bid=None, ask=None, ts="20261118104941") -> list[str]:
    bid = bid or [(10.0, 100), (9.99, 200), (9.98, 300), (9.97, 400), (9.96, 500)]
    ask = ask or [(10.01, 100), (10.02, 200), (10.03, 300), (10.04, 400), (10.05, 500)]
    fields = ["1", "样本", "600000", "10.00", "10.00", "10.00", "0", "0", "0"]
    for price, volume in bid:
        fields += [str(price), str(volume)]
    for price, volume in ask:
        fields += [str(price), str(volume)]
    fields += ["", ts]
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


def test_live_sample_mapping_units_and_timestamp():
    client = FakeClient({"sh600000": live_fields()})
    source = Provider(client=client)
    depth = source.get_depth_batch(["600000.SH"])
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
    assert set(source.config.datasets) == {"depth5"}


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
        "sh600002": make_fields(bid=[("abc", 100)] + [(9.9, 1)] * 4),
        "sh600003": make_fields(ask=[(-1.0, 100)] + [(10.0, 1)] * 4),
    })
    depth = Provider(client=client).get_depth_batch(
        ["600000.SH", "600001.SH", "600002.SH", "600003.SH", "600004.SH"]
    )
    assert set(depth) == {"600000.SH"}


def test_bad_timestamp_falls_back_to_local_clock(monkeypatch):
    monkeypatch.setattr(provider_module, "_now_ms", lambda: 1234567890123)
    fields = make_fields(ts="garbage")
    depth = Provider(client=FakeClient({"sh600000": fields})).get_depth_batch(["600000.SH"])
    assert depth["600000.SH"]["timestamp"] == 1234567890123


def test_request_error_propagates_without_fallback():
    client = FakeClient(ProviderRequestError("腾讯五档接口返回 HTTP 429"))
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


def _client_with(handler) -> TencentDepthClient:
    return TencentDepthClient(transport=httpx.MockTransport(handler))


def test_client_decodes_gbk_and_parses_lines(monkeypatch):
    monkeypatch.setattr(client_module.time, "sleep", lambda _s: None)
    seen = []

    def handler(request):
        seen.append(str(request.url))
        return httpx.Response(200, content=LIVE_LINE.encode("gbk"))

    client = _client_with(handler)
    rows = client.depth_lines(["sh600000"])
    assert seen == ["https://qt.gtimg.cn/q=sh600000"]
    assert rows["sh600000"][1] == "浦发银行"
    assert rows["sh600000"][10] == "737"
    client.close()


def test_client_unknown_codes_return_empty(monkeypatch):
    monkeypatch.setattr(client_module.time, "sleep", lambda _s: None)
    client = _client_with(lambda request: httpx.Response(200, content=b'v_pv_none_match="1";'))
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
    client = _client_with(lambda request: httpx.Response(200, content=b'v_sh600000="\xff\xfe";'))
    with pytest.raises(ProviderRequestError, match="GBK"):
        client.depth_lines(["sh600000"])
    client.close()