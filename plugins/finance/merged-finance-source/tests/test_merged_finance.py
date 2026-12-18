from __future__ import annotations

import importlib
import importlib.util
import json
import sys
import types
from datetime import date
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from zipfile import ZipFile

import polars as pl
import pytest
import yaml


def _package_builder(root: Path):
    spec = importlib.util.spec_from_file_location(
        "_merged_finance_package_builder", root / "build_package.py"
    )
    builder = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(builder)
    return builder


def load_plugin(workdir: Path):
    root = Path(__file__).resolve().parents[1]
    builder = _package_builder(root)
    archive_path = workdir / "merged-finance.zip"
    builder.build(archive_path)
    package_root = workdir / "package"
    with ZipFile(archive_path) as archive:
        archive.extractall(package_root)

    namespace = "_merged_finance_source_tests"
    package = types.ModuleType(namespace)
    package.__path__ = [str(package_root)]
    package.__package__ = namespace
    sys.modules[namespace] = package
    spec = importlib.util.spec_from_file_location(
        f"{namespace}.provider", package_root / "provider.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    module.package_root = package_root
    module.baostock_provider = importlib.import_module(f"{namespace}.baostock_provider")
    module.cninfo_provider = importlib.import_module(f"{namespace}.cninfo_provider")
    module.cninfo_client = importlib.import_module(f"{namespace}.cninfo_client")
    return module


@pytest.fixture(scope="module")
def plugin(tmp_path_factory):
    return load_plugin(tmp_path_factory.mktemp("merged-finance-plugin"))


class FakeSource:
    def __init__(self, name, frames=None, errors=None, **methods):
        self.name = name
        self.frames = frames or {}
        self.errors = errors or {}
        self.calls = []
        for key, value in methods.items():
            setattr(self, key, value)

    def get_financials(self, table, symbols, latest_only=True):
        self.calls.append((table, tuple(symbols), latest_only))
        error = self.errors.get(table)
        if error:
            raise error
        value = self.frames.get(table)
        if callable(value):
            return value(table, symbols, latest_only)
        return value if value is not None else pl.DataFrame()

    def close(self):
        pass


class UnavailableSource:
    reason = "已停用"


def _registry_getter(plugin, *, fuyao=None, calls=None):
    def getter(name):
        if calls is not None:
            calls.append(name)
        if name == plugin.FUYAO and fuyao is not None:
            return fuyao
        raise KeyError(name)

    return getter


def _provider(
    plugin,
    *,
    fuyao=None,
    baostock=None,
    cninfo=None,
    registry_calls=None,
):
    return plugin.Provider(
        provider_getter=_registry_getter(plugin, fuyao=fuyao, calls=registry_calls),
        baostock_provider=baostock if baostock is not None else FakeSource(plugin.BAOSTOCK),
        cninfo_provider=cninfo if cninfo is not None else FakeSource(plugin.CNINFO),
    )


def _report(symbol="600519.SH", period_end="2026-06-30", **values):
    return pl.DataFrame([{
        "symbol": symbol,
        "period_end": period_end,
        "announce_date": "2026-08-15",
        **values,
    }])


def _shares(symbol="600519.SH"):
    return pl.DataFrame([{
        "symbol": symbol,
        "period_end": None,
        "change_date": "2026-06-30",
        "announce_date": "2026-08-15",
        "total_shares": 1000,
        "float_shares": 800,
        "source": "cninfo:p_stock2215",
    }])


class Response:
    def __init__(self, content: bytes):
        self.content = content

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        pass

    def read(self, size):
        return self.content[:size]


class Clock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, duration):
        self.now += duration


def _cninfo_row(
    symbol,
    *,
    vary_date="2021-01-28 00:00:00",
    declared_date="2021-01-29",
    total_wan="1000",
    float_wan="800",
):
    return {
        "SECCODE": symbol[:6],
        "VARYDATE": vary_date,
        "DECLAREDATE": declared_date,
        "F003N": total_wan,
        "F022N": float_wan,
        "F002V": "增发",
    }


def _cninfo_opener(rows_by_code):
    def opener(request, **_kwargs):
        params = parse_qs(urlsplit(request.full_url).query)
        rows = rows_by_code.get(params["scode"][0], [])
        body = json.dumps({
            "resultcode": 200,
            "count": len(rows),
            "records": rows,
        }).encode()
        return Response(body)

    return opener


def _cninfo_client(plugin, rows_by_code):
    clock = Clock()
    return plugin.cninfo_client.Client(
        cache_dir=None,
        opener=_cninfo_opener(rows_by_code),
        monotonic=clock.monotonic,
        sleeper=clock.sleep,
        key_factory=lambda: "test-enckey",
    )


class BaoResult:
    def __init__(self, fields=(), rows=(), error_code="0"):
        self.fields = list(fields)
        self.error_code = error_code
        self._rows = [list(row) for row in rows]
        self._index = 0

    def next(self):
        if self._index >= len(self._rows):
            return False
        self._index += 1
        return True

    def get_row_data(self):
        return list(self._rows[self._index - 1])


def _bao_result(spec):
    if spec is None:
        return BaoResult()
    return BaoResult(fields=spec["fields"], rows=spec["rows"])


def _install_fake_baostock(
    monkeypatch,
    *,
    profit=None,
    balance=None,
    cash_flow=None,
    history=None,
):
    calls = {
        "login": 0,
        "logout": 0,
        "profit": [],
        "balance": [],
        "cash_flow": [],
        "history": [],
    }
    module = types.ModuleType("baostock")

    def login():
        calls["login"] += 1
        return types.SimpleNamespace(error_code="0", error_msg="")

    def logout():
        calls["logout"] += 1
        return types.SimpleNamespace(error_code="0")

    def query_profit_data(symbol, year, quarter):
        calls["profit"].append((symbol, year, quarter))
        return _bao_result(profit(symbol, year, quarter) if profit else None)

    def query_balance_data(symbol, year, quarter):
        calls["balance"].append((symbol, year, quarter))
        return _bao_result(balance(symbol, year, quarter) if balance else None)

    def query_cash_flow_data(symbol, year, quarter):
        calls["cash_flow"].append((symbol, year, quarter))
        return _bao_result(cash_flow(symbol, year, quarter) if cash_flow else None)

    def query_history_k_data_plus(
        symbol,
        fields,
        *,
        start_date,
        end_date,
        frequency,
        adjustflag,
    ):
        calls["history"].append((symbol, fields, start_date, end_date, frequency, adjustflag))
        return _bao_result(history(symbol, fields) if history else None)

    module.login = login
    module.logout = logout
    module.query_profit_data = query_profit_data
    module.query_balance_data = query_balance_data
    module.query_cash_flow_data = query_cash_flow_data
    module.query_history_k_data_plus = query_history_k_data_plus
    monkeypatch.setitem(sys.modules, "baostock", module)
    return calls


def _profit_probe(today_year, period_end):
    def query(_symbol, year, quarter):
        if year == today_year and quarter == 2:
            return {
                "fields": ["pubDate", "statDate", "netProfit", "epsTTM", "roeAvg"],
                "rows": [[f"{today_year}-08-15", period_end, "20", "2.0", "6.0"]],
            }
        if year == today_year and quarter == 1:
            return {
                "fields": ["pubDate", "statDate", "netProfit", "epsTTM", "roeAvg"],
                "rows": [[f"{today_year}-04-20", f"{today_year}-03-31", "10", "1.0", "4.0"]],
            }
        return None

    return query


def _valuation_probe(_symbol, fields):
    return {
        "fields": fields.split(","),
        "rows": [["2005-01-04", "sh.600519", "10.0", "12.5", "1.2", "8.7"]],
    }


def test_each_table_routes_to_bundled_sources_and_fuyao(plugin):
    cninfo = FakeSource(plugin.CNINFO, {"shares": _shares()})
    fuyao = FakeSource(
        plugin.FUYAO,
        {table: _report(revenue=10) for table in plugin.REPORT_TABLES},
    )
    baostock = FakeSource(
        plugin.BAOSTOCK,
        {table: _report(netProfit=9) for table in plugin.REPORT_TABLES},
    )
    registry_calls = []
    provider = _provider(
        plugin,
        fuyao=fuyao,
        baostock=baostock,
        cninfo=cninfo,
        registry_calls=registry_calls,
    )

    shares = provider.get_financials("shares", ["600519.SH"], latest_only=False)
    assert shares["source"][0] == "cninfo:p_stock2215"
    assert shares["source_provider"][0] == plugin.CNINFO
    assert cninfo.calls == [("shares", ("600519.SH",), False)]
    assert fuyao.calls == [] and baostock.calls == []
    assert registry_calls == []

    for table in plugin.REPORT_TABLES:
        result = provider.get_financials(table, ["600519.SH"], latest_only=False)
        assert result.height == 1
        start = plugin.REPORT_TABLES.index(table) + 1
        assert [call[0] for call in fuyao.calls] == list(plugin.REPORT_TABLES[:start])
        assert [call[0] for call in baostock.calls] == list(plugin.REPORT_TABLES[:start])

    assert registry_calls == [plugin.FUYAO] * len(plugin.REPORT_TABLES)
    assert plugin.TABLE_ROUTES == {
        "metrics": (plugin.FUYAO, plugin.BAOSTOCK),
        "income": (plugin.FUYAO, plugin.BAOSTOCK),
        "balance_sheet": (plugin.FUYAO, plugin.BAOSTOCK),
        "cash_flow": (plugin.FUYAO, plugin.BAOSTOCK),
        "shares": (plugin.CNINFO,),
    }


def test_overlap_priority_field_sources_and_conflicts_are_visible(plugin):
    fuyao = FakeSource(plugin.FUYAO, {"income": _report(net_income=10, revenue=20)})
    baostock = FakeSource(plugin.BAOSTOCK, {"income": _report(netProfit=999, epsTTM=1.5)})
    provider = _provider(plugin, fuyao=fuyao, baostock=baostock)

    result = provider.get_financials("income", ["600519.SH"], latest_only=True)
    row = result.to_dicts()[0]
    owners = json.loads(row["source_by_field_json"])
    conflicts = json.loads(row["source_conflicts_json"])
    statuses = json.loads(row["source_statuses_json"])

    assert row["net_income"] == 10
    assert row["eps_ttm"] == 1.5
    assert row["source"] == "fuyao+baostock_source"
    assert row["source_provider"] == "fuyao+baostock_source"
    assert row["provider_status"] == "degraded"
    assert owners["net_income"] == [plugin.FUYAO]
    assert owners["epsTTM"] == [plugin.BAOSTOCK]
    assert conflicts == [{
        "field": "net_income",
        "kept_source": plugin.FUYAO,
        "ignored_source": plugin.BAOSTOCK,
        "kept_value": 10,
        "ignored_value": 999,
    }]
    assert statuses[plugin.FUYAO]["status"] == "ok"
    assert statuses[plugin.BAOSTOCK]["status"] == "ok"
    assert provider.get_last_status()["income"]["conflict_count"] == 1


def test_baostock_supplements_missing_periods_without_overriding_fuyao(plugin):
    fuyao = FakeSource(plugin.FUYAO, {"income": _report(net_income=10, revenue=20)})
    baostock = FakeSource(plugin.BAOSTOCK, {
        "income": pl.DataFrame([
            {
                "symbol": "600519.SH", "period_end": "2026-03-31",
                "announce_date": "2026-04-20", "netProfit": 8,
            },
            {
                "symbol": "600519.SH", "period_end": "2026-06-30",
                "announce_date": "2026-08-15", "netProfit": 99, "epsTTM": 1.5,
            },
        ]),
    })
    provider = _provider(plugin, fuyao=fuyao, baostock=baostock)

    history = provider.get_financials("income", ["600519.SH"], latest_only=False)
    by_period = {row["period_end"]: row for row in history.to_dicts()}
    assert set(by_period) == {"2026-03-31", "2026-06-30"}
    assert by_period["2026-03-31"]["source_provider"] == plugin.BAOSTOCK
    assert by_period["2026-03-31"]["net_income"] == 8
    assert by_period["2026-06-30"]["source_provider"] == "fuyao+baostock_source"
    assert by_period["2026-06-30"]["net_income"] == 10
    assert by_period["2026-06-30"]["eps_ttm"] == 1.5

    latest = provider.get_financials("income", ["600519.SH"], latest_only=True)
    assert latest.height == 1
    assert latest["period_end"][0] == "2026-06-30"
    assert latest["net_income"][0] == 10


def test_baostock_extensions_and_empty_results_have_status(plugin):
    def fetch_valuations(symbols, start, end, *, on_chunk_done=None):
        assert (symbols, start, end) == (["600519.SH"], "2005-01-01", "2005-01-10")
        return pl.DataFrame({"symbol": symbols, "source": ["baostock"]})

    def fetch_financial_quarters(symbols, start_year, end_year, *, on_chunk_done=None):
        return pl.DataFrame({"symbol": symbols, "year": [start_year], "quarter": [1]})

    baostock = FakeSource(
        plugin.BAOSTOCK,
        fetch_valuations=fetch_valuations,
        fetch_financial_quarters=fetch_financial_quarters,
    )
    provider = _provider(plugin, baostock=baostock)

    valuation = provider.fetch_valuations(["600519.SH"], "2005-01-01", "2005-01-10")
    quarters = provider.fetch_financial_quarters(["600519.SH"], 2005, 2005)
    assert valuation["source_provider"][0] == plugin.BAOSTOCK
    assert quarters["source_provider"][0] == plugin.BAOSTOCK
    assert json.loads(valuation["source_statuses_json"][0])[plugin.BAOSTOCK]["status"] == "ok"
    assert json.loads(valuation["source_by_field_json"][0])["symbol"] == plugin.BAOSTOCK
    assert valuation["source_conflicts_json"][0] == "[]"
    assert valuation["degradation_reason"][0] == "[]"
    assert provider.get_last_status()["financial_quarters"]["status"] == "ok"

    empty_provider = _provider(
        plugin,
        fuyao=FakeSource(plugin.FUYAO, {"metrics": pl.DataFrame()}),
        baostock=FakeSource(plugin.BAOSTOCK, {"metrics": pl.DataFrame()}),
    )
    assert empty_provider.get_financials("metrics", ["600519.SH"]).is_empty()
    status = empty_provider.get_last_status()["metrics"]
    assert status["status"] == "empty"
    assert status["source_statuses"][plugin.FUYAO]["empty_semantics"] == "empty_or_soft_failure"
    trial = empty_provider.test_dataset("financial", ["600519.SH"])
    assert trial["error"]
    assert trial["status"]["status"] == "empty"
    assert trial["table_routes"]["shares"][0]["provider"] == plugin.CNINFO


def test_missing_fuyao_is_visible_on_successful_baostock_data(plugin):
    baostock = FakeSource(plugin.BAOSTOCK, {"metrics": _report(roeAvg=15)})
    registry_calls = []
    provider = _provider(plugin, baostock=baostock, registry_calls=registry_calls)

    result = provider.get_financials("metrics", ["600519.SH"])
    row = result.to_dicts()[0]
    statuses = json.loads(row["source_statuses_json"])

    assert row["provider_status"] == "degraded"
    assert row["source_provider"] == plugin.BAOSTOCK
    assert statuses[plugin.FUYAO]["status"] == "missing"
    assert "宿主保留的内置来源 fuyao" in statuses[plugin.FUYAO]["reason"]
    assert statuses[plugin.BAOSTOCK]["status"] == "ok"
    assert json.loads(row["degradation_reason"]) == [f"{plugin.FUYAO}:missing"]
    assert provider.get_last_status()["metrics"]["missing_sources"] == [plugin.FUYAO]
    assert registry_calls == [plugin.FUYAO]

    empty_provider = _provider(
        plugin,
        baostock=FakeSource(plugin.BAOSTOCK, {"metrics": pl.DataFrame()}),
    )
    with pytest.raises(plugin.ProviderRequestError, match="missing"):
        empty_provider.get_financials("metrics", ["600519.SH"])
    assert empty_provider.get_last_status()["metrics"]["status"] == "missing"


def test_empty_primary_source_still_returns_supplemental_data_as_degraded(plugin):
    fuyao = FakeSource(plugin.FUYAO, {"income": pl.DataFrame()})
    baostock = FakeSource(plugin.BAOSTOCK, {"income": _report(netProfit=9)})
    provider = _provider(plugin, fuyao=fuyao, baostock=baostock)

    result = provider.get_financials("income", ["600519.SH"])
    row = result.to_dicts()[0]
    statuses = json.loads(row["source_statuses_json"])
    assert row["source_provider"] == plugin.BAOSTOCK
    assert row["provider_status"] == "degraded"
    assert statuses[plugin.FUYAO]["status"] == "empty"
    assert statuses[plugin.FUYAO]["empty_semantics"] == "empty_or_soft_failure"
    assert statuses[plugin.BAOSTOCK]["status"] == "ok"
    assert json.loads(row["degradation_reason"]) == [f"{plugin.FUYAO}:empty"]


def test_failure_and_timeout_statuses_are_not_reported_as_success(plugin):
    baostock_frame = _report(netProfit=9)
    provider = _provider(
        plugin,
        fuyao=FakeSource(plugin.FUYAO, errors={"income": TimeoutError("upstream timeout")}),
        baostock=FakeSource(plugin.BAOSTOCK, {"income": baostock_frame}),
    )
    result = provider.get_financials("income", ["600519.SH"])
    row = result.to_dicts()[0]
    statuses = json.loads(row["source_statuses_json"])
    assert row["provider_status"] == "degraded"
    assert row["source_provider"] == plugin.BAOSTOCK
    assert statuses[plugin.FUYAO]["status"] == "timeout"
    assert json.loads(row["degradation_reason"]) == [f"{plugin.FUYAO}:timeout"]
    assert provider.get_last_status()["income"]["status"] == "degraded"

    failed_provider = _provider(
        plugin,
        fuyao=FakeSource(plugin.FUYAO, errors={"income": RuntimeError("upstream failed")}),
        baostock=FakeSource(
            plugin.BAOSTOCK,
            errors={"income": RuntimeError("upstream failed")},
        ),
    )
    with pytest.raises(plugin.ProviderRequestError, match="failed"):
        failed_provider.get_financials("income", ["600519.SH"])
    assert failed_provider.get_last_status()["income"]["status"] == "failed"


def test_shares_fail_closed_without_cninfo_and_reject_partial_history(plugin):
    fuyao = FakeSource(plugin.FUYAO, {"shares": _shares()})
    baostock = FakeSource(plugin.BAOSTOCK, {"shares": _shares()})
    registry_calls = []
    provider = _provider(
        plugin,
        fuyao=fuyao,
        baostock=baostock,
        cninfo=UnavailableSource(),
        registry_calls=registry_calls,
    )

    with pytest.raises(plugin.ProviderRequestError, match="missing"):
        provider.get_financials("shares", ["600519.SH"], latest_only=False)
    assert provider.get_last_status()["shares"]["missing_sources"] == [plugin.CNINFO]
    assert fuyao.calls == [] and baostock.calls == []
    assert registry_calls == []

    cninfo = FakeSource(plugin.CNINFO, {"shares": _shares("600519.SH")})
    partial = _provider(plugin, cninfo=cninfo)
    with pytest.raises(plugin.ProviderRequestError, match="未返回全部标的"):
        partial.get_financials("shares", ["600519.SH", "000001.SZ"], latest_only=False)
    assert partial.get_last_status()["shares"]["status"] == "partial"


def test_empty_share_history_is_visible_and_does_not_fall_back(plugin, caplog):
    cninfo = FakeSource(plugin.CNINFO, {"shares": pl.DataFrame()})
    provider = _provider(plugin, cninfo=cninfo)

    assert provider.get_financials("shares", ["600519.SH"], latest_only=False).is_empty()
    status = provider.get_last_status()["shares"]
    assert status["status"] == "empty"
    assert status["source_statuses"][plugin.CNINFO]["empty_semantics"] == "valid_empty"
    assert "returned empty" in caplog.text
    assert cninfo.calls == [("shares", ("600519.SH",), False)]


def test_clean_host_only_fuyao_runs_bundled_sources_and_extensions(plugin, monkeypatch):
    today_year = date.today().year
    latest_period = f"{today_year}-06-30"
    calls = _install_fake_baostock(
        monkeypatch,
        profit=_profit_probe(today_year, latest_period),
        history=_valuation_probe,
    )
    rows_by_code = {
        "600519": [
            _cninfo_row(
                "600519.SH",
                vary_date="2005-06-30 00:00:00",
                declared_date="2005-08-01",
                total_wan="1000",
                float_wan="800",
            ),
            _cninfo_row(
                "600519.SH",
                vary_date="2021-01-28 00:00:00",
                declared_date="2021-01-29",
                total_wan="1200",
                float_wan="900",
            ),
        ],
        "000001": [
            _cninfo_row(
                "000001.SZ",
                vary_date="2020-06-30 00:00:00",
                declared_date="2020-07-10",
                total_wan="500",
                float_wan="400",
            ),
        ],
    }
    fuyao = FakeSource(
        plugin.FUYAO,
        {
            "income": _report(
                "600519.SH",
                period_end=latest_period,
                net_income=99,
                revenue=50,
            ),
        },
    )
    registry_calls = []
    provider = plugin.Provider(
        provider_getter=_registry_getter(plugin, fuyao=fuyao, calls=registry_calls),
        baostock_provider=plugin.BaoStockProvider(),
        cninfo_provider=plugin.CNInfoProvider(
            client=_cninfo_client(plugin, rows_by_code),
        ),
    )

    shares = provider.get_financials(
        "shares", ["600519.SH", "000001.SZ"], latest_only=True
    )
    assert shares.height == 3
    assert registry_calls == []
    shares_600519 = shares.filter(pl.col("symbol") == "600519.SH").sort("change_date")
    assert shares_600519["total_shares"].to_list() == [10_000_000, 12_000_000]
    assert shares_600519["float_shares"].to_list() == [8_000_000, 9_000_000]
    assert set(shares["source_provider"].to_list()) == {plugin.CNINFO}
    assert set(shares["provider_status"].to_list()) == {"ok"}
    assert json.loads(shares["source_statuses_json"][0])[plugin.CNINFO]["status"] == "ok"
    assert shares["source_conflicts_json"][0] == "[]"

    income = provider.get_financials(
        "income", ["600519.SH", "000001.SZ"], latest_only=True
    )
    by_symbol = {row["symbol"]: row for row in income.to_dicts()}
    row_600519 = by_symbol["600519.SH"]
    assert row_600519["period_end"] == latest_period
    assert row_600519["net_income"] == 99
    assert row_600519["revenue"] == 50
    assert row_600519["eps_ttm"] == 2.0
    assert row_600519["roe"] == 6.0
    assert row_600519["source_provider"] == "fuyao+baostock_source"
    assert row_600519["provider_status"] == "degraded"
    conflicts = json.loads(row_600519["source_conflicts_json"])
    assert conflicts[0]["field"] == "net_income"
    assert conflicts[0]["kept_source"] == plugin.FUYAO
    assert conflicts[0]["kept_value"] == 99
    assert conflicts[0]["ignored_source"] == plugin.BAOSTOCK
    assert conflicts[0]["ignored_value"] == 20
    statuses = json.loads(row_600519["source_statuses_json"])
    assert statuses[plugin.FUYAO]["status"] == "partial"
    assert statuses[plugin.BAOSTOCK]["status"] == "ok"
    row_000001 = by_symbol["000001.SZ"]
    assert row_000001["period_end"] == latest_period
    assert row_000001["source_provider"] == plugin.BAOSTOCK
    assert row_000001["net_income"] == 20
    assert row_000001["eps_ttm"] == 2.0
    assert json.loads(row_000001["degradation_reason"]) == [f"{plugin.FUYAO}:partial"]
    assert registry_calls == [plugin.FUYAO]
    assert fuyao.calls == [("income", ("600519.SH", "000001.SZ"), True)]

    valuation_progress = []
    valuations = provider.fetch_valuations(
        ["600519.SH"],
        "2005-01-01",
        "2005-01-10",
        on_chunk_done=lambda done, total: valuation_progress.append((done, total)),
    )
    assert valuation_progress == [(1, 1)]
    assert valuations["symbol"].to_list() == ["600519.SH"]
    assert valuations["date"].to_list() == ["2005-01-04"]
    assert valuations["pe_ttm"].to_list() == [12.5]
    assert valuations["pb_mrq"].to_list() == [1.2]
    assert valuations["pcf_ncf_ttm"].to_list() == [8.7]
    assert valuations["source"].to_list() == ["baostock"]
    assert valuations["source_provider"].to_list() == [plugin.BAOSTOCK]
    assert valuations["provider_status"].to_list() == ["ok"]
    assert json.loads(valuations["source_statuses_json"][0])[plugin.BAOSTOCK]["status"] == "ok"

    quarter_progress = []
    quarters = provider.fetch_financial_quarters(
        ["600519.SH"],
        today_year,
        today_year,
        on_chunk_done=lambda done, total: quarter_progress.append((done, total)),
    )
    assert quarter_progress == [(1, 1)]
    filled = quarters.filter(pl.col("statDate").is_not_null())
    assert filled.height == 2
    assert filled.sort("quarter")["netProfit"].to_list() == [10.0, 20.0]
    assert filled.sort("quarter")["source_provider"].to_list() == [
        plugin.BAOSTOCK,
        plugin.BAOSTOCK,
    ]
    assert set(quarters["provider_status"].to_list()) == {"ok"}
    assert registry_calls == [plugin.FUYAO]
    assert calls["login"] == calls["logout"]
    assert calls["login"] == 3


def test_bundled_cninfo_partial_history_fails_closed_in_clean_host(plugin):
    rows_by_code = {
        "600519": [_cninfo_row("600519.SH")],
        "000001": [],
    }
    registry_calls = []
    provider = plugin.Provider(
        provider_getter=_registry_getter(plugin, calls=registry_calls),
        baostock_provider=FakeSource(plugin.BAOSTOCK),
        cninfo_provider=plugin.CNInfoProvider(
            client=_cninfo_client(plugin, rows_by_code),
        ),
    )

    with pytest.raises(plugin.ProviderRequestError, match="未返回全部标的"):
        provider.get_financials(
            "shares", ["600519.SH", "000001.SZ"], latest_only=False
        )
    assert provider.get_last_status()["shares"]["status"] == "partial"
    assert registry_calls == []


def test_standalone_package_zip_is_complete_and_installs_with_only_fuyao(
    plugin, monkeypatch, tmp_path
):
    from app.config import settings
    from app.data_providers.custom import loader, packages
    from app.data_providers.custom.managed import ManagedProvider

    package_root = Path(__file__).resolve().parents[1]
    archive_path = tmp_path / "merged-finance.zip"
    digest = _package_builder(package_root).build(archive_path)
    data = archive_path.read_bytes()
    expected_entries = {
        "plugin.yaml",
        "provider.py",
        "README.md",
        "baostock_provider.py",
        "cninfo_provider.py",
        "cninfo_client.py",
    }
    with ZipFile(archive_path) as archive:
        assert set(archive.namelist()) == expected_entries
        for name in expected_entries:
            if name.endswith(".py"):
                compile(archive.read(name), name, "exec")
        manifest = yaml.safe_load(archive.read("plugin.yaml"))
        readme = archive.read("README.md").decode("utf-8")
    assert manifest["name"] == "merged_finance_source"
    assert manifest["version"] == "1.0.0"
    assert manifest["datasets"] == ["financial"]
    assert not any(
        dependency.split(">=")[0].split("==")[0] in {"baostock_source", "cninfo_shares"}
        for dependency in manifest["requires"]
    )
    assert "无需安装或启用" in readme
    assert "可以直接卸载" in readme
    assert "宿主保留的内置来源" in readme

    today_year = date.today().year
    latest_period = f"{today_year}-06-30"
    _install_fake_baostock(
        monkeypatch,
        profit=_profit_probe(today_year, latest_period),
        history=_valuation_probe,
    )
    rows_by_code = {
        "600519": [
            _cninfo_row(
                "600519.SH",
                vary_date="2021-01-28 00:00:00",
                declared_date="2021-01-29",
                total_wan="1000",
                float_wan="800",
            ),
        ],
    }
    fuyao = FakeSource(
        plugin.FUYAO,
        {
            "income": _report(
                "600519.SH",
                period_end=latest_period,
                net_income=99,
                revenue=50,
            ),
        },
    )
    fuyao_handle = ManagedProvider(fuyao)
    monkeypatch.setattr(settings, "data_dir", tmp_path / "isolated_data")
    monkeypatch.setattr(packages, "_started", set())
    monkeypatch.setattr(loader, "_PROVIDERS", {plugin.FUYAO: fuyao_handle})
    monkeypatch.setattr(loader, "_PLUGIN_STATUS", {
        plugin.FUYAO: {
            "name": plugin.FUYAO,
            "origin": "builtin",
            "available": True,
            "datasets": ["financial"],
        },
    })
    assert loader.names() == {plugin.FUYAO}

    preview, _files = packages.inspect_archive(data)
    assert preview["manifest"]["name"] == "merged_finance_source"
    assert preview["manifest"]["version"] == "1.0.0"
    assert preview["errors"] == []
    installed = packages.install(data, digest, revision=preview["revision"])

    assert installed["name"] == "merged_finance_source"
    assert loader.names() == {plugin.FUYAO, "merged_finance_source"}
    assert loader.get_provider(plugin.FUYAO) is fuyao_handle
    merged = loader.get_provider("merged_finance_source")
    merged_impl = merged._current[0]
    assert type(merged_impl._baostock).__module__.endswith(".baostock_provider")
    assert type(merged_impl._cninfo).__module__.endswith(".cninfo_provider")
    assert type(merged_impl._cninfo._client).__module__.endswith(".cninfo_client")

    client_cls = type(merged_impl._cninfo._client)
    clock = Clock()
    merged_impl._cninfo._client = client_cls(
        cache_dir=None,
        opener=_cninfo_opener(rows_by_code),
        monotonic=clock.monotonic,
        sleeper=clock.sleep,
        key_factory=lambda: "test-enckey",
    )

    shares = merged.get_financials("shares", ["600519.SH"], latest_only=False)
    assert shares["total_shares"].to_list() == [10_000_000]
    assert shares["source_provider"].to_list() == [plugin.CNINFO]

    income = merged.get_financials("income", ["600519.SH"], latest_only=True)
    row = income.to_dicts()[0]
    assert row["net_income"] == 99
    assert row["eps_ttm"] == 2.0
    assert row["source_provider"] == "fuyao+baostock_source"
    assert row["provider_status"] == "degraded"
    assert json.loads(row["source_statuses_json"])[plugin.FUYAO]["status"] == "ok"
    assert json.loads(row["source_statuses_json"])[plugin.BAOSTOCK]["status"] == "ok"

    valuations = merged.fetch_valuations(["600519.SH"], "2005-01-01", "2005-01-10")
    assert valuations["pe_ttm"].to_list() == [12.5]
    assert valuations["source_provider"].to_list() == [plugin.BAOSTOCK]
    quarters = merged.fetch_financial_quarters(["600519.SH"], today_year, today_year)
    assert quarters.filter(pl.col("statDate").is_not_null()).height == 2
    assert loader.names() == {plugin.FUYAO, "merged_finance_source"}
    assert fuyao.calls == [("income", ("600519.SH",), True)]
    merged.close()


def test_old_finance_packages_uninstall_before_standalone_merged_install(
    plugin, monkeypatch, tmp_path
):
    from app.config import settings
    from app.data_providers.custom import loader, packages
    from app.data_providers.custom.managed import ManagedProvider
    from app.services import preferences

    package_root = Path(__file__).resolve().parents[1]
    finance_root = package_root.parent
    archives = {}
    for package_name, source_dir in (
        ("baostock_source", "baostock-source"),
        ("cninfo_shares", "cninfo-share-source"),
        ("merged_finance_source", "merged-finance-source"),
    ):
        archive = tmp_path / f"{package_name}.zip"
        _package_builder(finance_root / source_dir).build(archive)
        archives[package_name] = archive

    today_year = date.today().year
    latest_period = f"{today_year}-06-30"
    _install_fake_baostock(
        monkeypatch,
        profit=_profit_probe(today_year, latest_period),
        history=_valuation_probe,
    )
    rows_by_code = {"600519": [_cninfo_row("600519.SH")]}
    fuyao = FakeSource(
        plugin.FUYAO,
        {
            "income": _report(
                "600519.SH",
                period_end=latest_period,
                net_income=99,
                revenue=50,
            ),
        },
    )
    fuyao_handle = ManagedProvider(fuyao)
    monkeypatch.setattr(settings, "data_dir", tmp_path / "isolated_data")
    monkeypatch.setattr(packages, "_started", set())
    monkeypatch.setattr(loader, "_PROVIDERS", {plugin.FUYAO: fuyao_handle})
    monkeypatch.setattr(loader, "_PLUGIN_STATUS", {
        plugin.FUYAO: {
            "name": plugin.FUYAO,
            "origin": "builtin",
            "available": True,
            "datasets": ["financial"],
        },
    })
    monkeypatch.setattr(preferences, "_cache", None)
    monkeypatch.setattr(preferences, "_cache_sig", None)

    def install(package_name):
        data = archives[package_name].read_bytes()
        preview, _files = packages.inspect_archive(data)
        assert preview["errors"] == []
        installed = packages.install(
            data,
            preview["digest"],
            revision=preview["revision"],
        )
        assert installed["name"] == package_name

    install("baostock_source")
    install("cninfo_shares")
    old_names = {"baostock_source", "cninfo_shares"}
    assert loader.names() == {plugin.FUYAO, *old_names}
    for name in old_names:
        assert packages.directory(name).is_dir()
        assert (packages.directory(name) / "versions").is_dir()

    for name in old_names:
        packages.manage(name, "remove", reset_routes=True)
        assert packages.read_state(name)["remove"] is True
        assert loader._PLUGIN_STATUS[name]["pending_remove"] is True

    # A fresh process starts with only retained built-ins before applying removals.
    monkeypatch.setattr(loader, "_PROVIDERS", {plugin.FUYAO: fuyao_handle})
    monkeypatch.setattr(loader, "_PLUGIN_STATUS", {
        plugin.FUYAO: {
            "name": plugin.FUYAO,
            "origin": "builtin",
            "available": True,
            "datasets": ["financial"],
        },
    })
    packages._started.clear()
    packages.discover()

    assert loader.names() == {plugin.FUYAO}
    assert all(not packages.directory(name).exists() for name in old_names)
    assert packages.directory("merged_finance_source").exists() is False

    install("merged_finance_source")

    assert loader.names() == {plugin.FUYAO, "merged_finance_source"}
    assert loader.get_provider(plugin.FUYAO) is fuyao_handle
    assert all(not packages.directory(name).exists() for name in old_names)
    merged = loader.get_provider("merged_finance_source")
    merged_impl = merged._current[0]
    assert type(merged_impl._baostock).__module__.endswith(".baostock_provider")
    assert type(merged_impl._cninfo).__module__.endswith(".cninfo_provider")
    assert type(merged_impl._cninfo._client).__module__.endswith(".cninfo_client")

    client_cls = type(merged_impl._cninfo._client)
    clock = Clock()
    merged_impl._cninfo._client = client_cls(
        cache_dir=None,
        opener=_cninfo_opener(rows_by_code),
        monotonic=clock.monotonic,
        sleeper=clock.sleep,
        key_factory=lambda: "test-enckey",
    )

    shares = merged.get_financials("shares", ["600519.SH"], latest_only=False)
    assert shares["total_shares"].to_list() == [10_000_000]
    assert shares["source_provider"].to_list() == [plugin.CNINFO]

    income = merged.get_financials("income", ["600519.SH"], latest_only=True)
    row = income.to_dicts()[0]
    assert row["net_income"] == 99
    assert row["eps_ttm"] == 2.0
    assert row["source_provider"] == "fuyao+baostock_source"
    statuses = json.loads(row["source_statuses_json"])
    assert statuses[plugin.FUYAO]["status"] == "ok"
    assert statuses[plugin.BAOSTOCK]["status"] == "ok"

    valuations = merged.fetch_valuations(["600519.SH"], "2005-01-01", "2005-01-10")
    assert valuations["pe_ttm"].to_list() == [12.5]
    assert valuations["source_provider"].to_list() == [plugin.BAOSTOCK]
    quarters = merged.fetch_financial_quarters(["600519.SH"], today_year, today_year)
    assert quarters.filter(pl.col("statDate").is_not_null()).height == 2
    assert loader.names() == {plugin.FUYAO, "merged_finance_source"}
    merged.close()
