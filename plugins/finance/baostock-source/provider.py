"""baostock data source provider: 2005 起历史估值 + 财务季度数据。

只依赖 baostock 官方 SDK；不 import 任何 app.* 模块（插件隔离契约）。
宿主通过 get_financials(table, symbols) 消费；历史估值回填通过 fetch_valuations 提供。
"""
from __future__ import annotations

import threading
from types import SimpleNamespace
from datetime import date

import polars as pl

SCHEMA_VERSION = 1
VALID_TABLES = ("shares", "metrics", "income", "balance_sheet", "cash_flow")

# baostock 季度财务 → 宿主财务表字段映射
_FIN_FIELDS = {
    "income": ("pubDate", "statDate", "netProfit", "epsTTM", "roeAvg"),
    "balance_sheet": ("pubDate", "statDate", "liabilityToAsset", "currentRatio"),
    "cash_flow": ("pubDate", "statDate", "CFOToOR", "CFOToNP", "CFOToGr"),
    "metrics": ("pubDate", "statDate", "roeAvg", "npMargin", "gpMargin"),
}


def availability() -> tuple[bool, str]:
    try:
        import baostock  # noqa: F401
    except ImportError:
        return False, "未安装 baostock，请在 backend venv 执行 pip install baostock"
    return True, "baostock 已就绪；免费无需账号，支持 2005 起历史估值与财务"


def _to_bs(symbol: str) -> str:
    """600519.SH → sh.600519；000001.SZ → sz.000001。"""
    code, ex = symbol.split(".", 1)
    return f"{'sh' if ex.upper() == 'SH' else 'sz'}.{code}"


def _to_internal(symbol: str) -> str:
    """sh.600519 → 600519.SH。"""
    ex, code = symbol.split(".", 1)
    return f"{code}.{ex.upper()}"


def _f(v):
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


class Provider:
    name = "baostock_source"
    datasets = {"financial": {}}
    share_history_schema_version = SCHEMA_VERSION

    def __init__(self):
        self._lock = threading.Lock()
        self.config = SimpleNamespace(datasets={"financial": {}})

    def _login(self):
        import baostock as bs

        lg = bs.login()
        if str(lg.error_code) != "0":
            raise RuntimeError(f"baostock 登录失败: {lg.error_msg}")
        return bs

    def fetch_valuations(
        self, symbols: list[str], start: str, end: str, *, on_chunk_done=None
    ) -> pl.DataFrame:
        """拉日频估值(peTTM/pbMRQ/pcfNcfTTM)，2005 起。天然按日对齐=PIT。

        返回列: symbol/date/pe_ttm/pb_mrq/pcf_ncf_ttm/source
        """
        bs = self._login()
        out = []
        try:
            for i, sym in enumerate(symbols):
                rs = bs.query_history_k_data_plus(
                    _to_bs(sym),
                    "date,code,close,peTTM,pbMRQ,pcfNcfTTM",
                    start_date=start,
                    end_date=end,
                    frequency="d",
                    adjustflag="3",  # 不复权
                )
                while str(rs.error_code) == "0" and rs.next():
                    r = rs.get_row_data()
                    out.append({
                        "symbol": sym, "date": r[0],
                        "pe_ttm": _f(r[3]), "pb_mrq": _f(r[4]),
                        "pcf_ncf_ttm": _f(r[5]), "source": "baostock",
                    })
                if on_chunk_done:
                    on_chunk_done(i + 1, len(symbols))
        finally:
            bs.logout()
        return pl.DataFrame(out) if out else pl.DataFrame(
            schema={"symbol": pl.Utf8, "date": pl.Utf8, "pe_ttm": pl.Float64,
                    "pb_mrq": pl.Float64, "pcf_ncf_ttm": pl.Float64, "source": pl.Utf8}
        )

    def fetch_financial_quarters(
        self, symbols: list[str], start_year: int, end_year: int, *, on_chunk_done=None
    ) -> pl.DataFrame:
        """拉季度财务(pubDate/statDate)，用于 PIT 验证。"""
        bs = self._login()
        out = []
        try:
            for i, sym in enumerate(symbols):
                bs_sym = _to_bs(sym)
                for year in range(start_year, end_year + 1):
                    for quarter in (1, 2, 3, 4):
                        row = {"symbol": sym, "year": year, "quarter": quarter}
                        try:
                            rp = bs.query_profit_data(bs_sym, year, quarter)
                            if str(rp.error_code) == "0" and rp.next():
                                d = dict(zip(rp.fields, rp.get_row_data()))
                                row.update({"pubDate": d.get("pubDate"), "statDate": d.get("statDate"),
                                            "netProfit": _f(d.get("netProfit")), "epsTTM": _f(d.get("epsTTM")),
                                            "roeAvg": _f(d.get("roeAvg"))})
                        except Exception:
                            pass
                        out.append(row)
                if on_chunk_done:
                    on_chunk_done(i + 1, len(symbols))
        finally:
            bs.logout()
        return pl.DataFrame(out)

    def get_financials(self, table: str, symbols: list[str], latest_only: bool = True) -> pl.DataFrame:
        """宿主标准财务接口。baostock 只提供估值+有限财务比率，按 table 返回。"""
        if table not in VALID_TABLES:
            raise ValueError(f"不支持的财务表: {table}")
        if table == "shares":
            # 股本已由 cninfo 插件覆盖；baostock 的 totalShare 仅季度频率，不冒充事件表
            return pl.DataFrame(schema={"symbol": pl.Utf8, "change_date": pl.Utf8,
                                        "total_shares": pl.Float64, "source": pl.Utf8})
        fields = _FIN_FIELDS.get(table, ())
        bs = self._login()
        out = []
        try:
            for sym in symbols:
                bs_sym = _to_bs(sym)
                for year in (date.today().year, date.today().year - 1):
                    for quarter in (1, 2, 3, 4):
                        try:
                            fn = {"income": bs.query_profit_data, "metrics": bs.query_profit_data,
                                  "balance_sheet": bs.query_balance_data,
                                  "cash_flow": bs.query_cash_flow_data}[table]
                            rs = fn(bs_sym, year, quarter)
                        except Exception:
                            continue
                        if str(rs.error_code) != "0" or not rs.next():
                            continue
                        d = dict(zip(rs.fields, rs.get_row_data()))
                        rec = {"symbol": sym, "period_end": d.get("statDate"),
                               "announce_date": d.get("pubDate"), "source": "baostock"}
                        for f in fields:
                            if f in ("pubDate", "statDate"):
                                continue
                            rec[f] = _f(d.get(f))
                        out.append(rec)
                        if latest_only:
                            break
                    if latest_only and out:
                        break
        finally:
            bs.logout()
        return pl.DataFrame(out)

    def test_dataset(self, dataset: str, symbols: list[str] | None = None) -> dict:
        result = {"provider": self.name, "dataset": dataset, "rows": 0, "columns": [], "preview": []}
        if dataset != "financial":
            return {**result, "error": "此插件仅提供财务/估值数据"}
        symbols = symbols or ["000001.SZ"]
        if not 1 <= len(symbols) <= 4:
            return {**result, "error": "试拉请选择 1 至 4 只股票"}
        try:
            df = self.fetch_valuations(symbols, "2005-01-01", "2005-12-31")
            result.update(rows=df.height, columns=df.columns,
                          preview=df.head(3).to_dicts(), unit="倍")
            if df.is_empty():
                result["error"] = "请求成功但未返回估值记录"
        except Exception as exc:  # noqa: BLE001
            result["error"] = f"估值试拉失败: {type(exc).__name__}"
        return result

    def close(self) -> None:
        pass
