"""Historical A-share name-change sources used to complete ST timelines.

CNInfo remains the point-in-time announcement source.  Eastmoney supplies the
long opening histories that CNInfo omits, while SZSE's official change table
reconciles Shenzhen effective dates.  Calls and responses stay bounded and are
validated before rows can reach the published history table.
"""
from __future__ import annotations

import io
import json
import re
import time
import zipfile
from datetime import date
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from xml.etree import ElementTree

EASTMONEY_ENDPOINT = "https://datacenter-web.eastmoney.com/api/data/v1/get"
EASTMONEY_SOURCE = "eastmoney:RPT_IPO_ABSTOCK"
SZSE_ENDPOINT = "https://www.szse.cn/api/report/ShowReport"
SZSE_SOURCE = "szse:SSGSGMXX"
MAX_RESPONSE_BYTES = 20 * 1024 * 1024
MAX_RECORDS = 100_000
MAX_PAGES = 1000
PAGE_SIZE = 500
_SYMBOL = re.compile(r"(?:[06]\d{5}\.SH|[03]\d{5}\.SZ|[489]\d{5}\.BJ)\Z")
_EXCEL_COLUMN = re.compile(r"[A-Z]+")


class HistorySourceError(RuntimeError):
    """A name-change source failed or returned a malformed response."""


def _iso_date(value, *, label: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise HistorySourceError(f"{label} 为空")
    text = text[:10].replace("/", "-")
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError as exc:
        raise HistorySourceError(f"{label} 无效: {value!r}") from exc


class _HTTPClient:
    def __init__(
        self,
        *,
        opener=urlopen,
        sleeper=time.sleep,
        timeout: float = 15,
        retries: int = 3,
    ):
        if not 1 <= timeout <= 30 or not 0 <= retries <= 5:
            raise ValueError("简称历史请求限制无效")
        self._opener = opener
        self._sleep = sleeper
        self.timeout = timeout
        self.retries = retries

    def fetch_bytes(self, request: Request, *, label: str) -> bytes:
        for attempt in range(self.retries + 1):
            failed: Exception | None = None
            retryable = False
            try:
                with self._opener(request, timeout=self.timeout) as response:
                    content = response.read(MAX_RESPONSE_BYTES + 1)
                if len(content) > MAX_RESPONSE_BYTES:
                    raise HistorySourceError(f"{label}响应超过 20 MiB 限制")
                return content
            except HistorySourceError:
                raise
            except HTTPError as exc:
                retryable = exc.code == 403 or exc.code == 429 or 500 <= exc.code < 600
                failed = HistorySourceError(f"{label}请求失败（HTTP {exc.code}）")
                failed.__cause__ = exc
                exc.close()
            except TimeoutError as exc:
                retryable = True
                failed = HistorySourceError(f"{label}响应超时")
                failed.__cause__ = exc
            except (URLError, OSError, HTTPException) as exc:
                retryable = True
                failed = HistorySourceError(f"{label}网络请求失败")
                failed.__cause__ = exc
            if failed is None or not retryable or attempt == self.retries:
                raise failed or HistorySourceError(f"{label}请求失败")
            self._sleep(min(0.5 * 2**attempt, 4))
        raise HistorySourceError(f"{label}重试次数耗尽")


class EastmoneyClient(_HTTPClient):
    """Bounded pagination over the complete A-share abbreviated-name table."""

    def fetch_history(
        self,
        *,
        start: str | None = None,
        end: str | None = None,
    ) -> list[dict]:
        start = _iso_date(start, label="东方财富查询起日") if start else None
        end = _iso_date(end, label="东方财富查询止日") if end else None
        if start and end and start > end:
            raise HistorySourceError("东方财富查询起日不得晚于止日")
        records: list[dict] = []
        expected: int | None = None
        page = 1
        pages = 1
        while page <= pages:
            if page > MAX_PAGES:
                raise HistorySourceError("东方财富简称历史分页超过上限")
            filt = '(SECURITY_TYPE_CODE="058001001")'
            if start:
                filt += f"(CHANGE_DATE>='{start}')"
            if end:
                filt += f"(CHANGE_DATE<='{end}')"
            params = {
                "reportName": "RPT_IPO_ABSTOCK",
                "columns": "SECURITY_CODE,CHANGE_DATE,CHANGE_AFTER_FN,SECUCODE",
                "filter": filt,
                "pageNumber": str(page),
                "pageSize": str(PAGE_SIZE),
                "sortTypes": "1",
                "sortColumns": "CHANGE_DATE",
                "source": "QuoteWeb",
                "client": "WEB",
            }
            request = Request(
                EASTMONEY_ENDPOINT + "?" + urlencode(params),
                headers={
                    "Accept": "application/json, */*",
                    "Referer": "https://quote.eastmoney.com/",
                    "User-Agent": "Mozilla/5.0",
                },
            )
            body = self.fetch_bytes(request, label="东方财富简称历史")
            try:
                payload = json.loads(body.decode("utf-8-sig"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise HistorySourceError("东方财富简称历史不是有效 JSON") from exc
            if not isinstance(payload, dict):
                raise HistorySourceError("东方财富简称历史响应结构错误")
            result = payload.get("result")
            if result is None:
                if page == 1 and str(payload.get("code")) == "9201":
                    return []
                raise HistorySourceError("东方财富简称历史缺少结果")
            if not isinstance(result, dict):
                raise HistorySourceError("东方财富简称历史结果结构错误")
            data = result.get("data")
            if not isinstance(data, list):
                raise HistorySourceError("东方财富简称历史缺少数据列表")
            try:
                count = int(result.get("count"))
                pages = int(result.get("pages"))
            except (TypeError, ValueError) as exc:
                raise HistorySourceError("东方财富简称历史分页计数无效") from exc
            if count < 0 or count > MAX_RECORDS or pages < 1 or pages > MAX_PAGES:
                raise HistorySourceError("东方财富简称历史数量超出限制")
            if expected is None:
                expected = count
            elif count != expected:
                raise HistorySourceError("东方财富简称历史分页期间总数发生变化")
            if not data and page < pages:
                raise HistorySourceError("东方财富简称历史出现空分页")
            for row in data:
                if not isinstance(row, dict):
                    raise HistorySourceError("东方财富简称历史记录格式错误")
                symbol = str(row.get("SECUCODE") or "").strip().upper()
                if not _SYMBOL.fullmatch(symbol):
                    raise HistorySourceError(f"东方财富简称历史证券代码无效: {symbol!r}")
                name = str(row.get("CHANGE_AFTER_FN") or "").strip()
                if not name:
                    raise HistorySourceError("东方财富简称历史缺少变更后简称")
                changed = _iso_date(row.get("CHANGE_DATE"), label="东方财富变更日期")
                records.append({
                    "symbol": symbol,
                    "change_date": changed,
                    "announce_date": changed,
                    "name": name,
                    "source": EASTMONEY_SOURCE,
                })
            if len(records) > MAX_RECORDS:
                raise HistorySourceError("东方财富简称历史记录超过上限")
            page += 1
        if expected is not None and len(records) != expected:
            raise HistorySourceError(
                f"东方财富简称历史记录数不符: 期望 {expected}, 实际 {len(records)}"
            )
        return sorted(
            {(
                row["symbol"],
                row["change_date"],
                row["announce_date"],
                row["name"],
                row["source"],
            ): row for row in records}.values(),
            key=lambda row: (row["symbol"], row["change_date"], row["name"]),
        )


def _column_index(reference: str, fallback: int) -> int:
    match = _EXCEL_COLUMN.match(reference or "")
    if match is None:
        return fallback
    index = 0
    for letter in match.group(0):
        index = index * 26 + ord(letter) - ord("A") + 1
    return index - 1


def _shared_strings(archive: zipfile.ZipFile) -> list[str]:
    try:
        payload = archive.read("xl/sharedStrings.xml")
    except KeyError:
        return []
    root = ElementTree.fromstring(payload)
    values = []
    for item in root.iter():
        if item.tag.endswith("}si") or item.tag == "si":
            values.append("".join(value.text or "" for value in item.iter()
                                 if value.tag.endswith("}t") or value.tag == "t"))
    return values


def parse_szse_xlsx(body: bytes) -> list[dict]:
    """Parse SZSE's inline-string XLSX table without optional dependencies."""
    try:
        archive = zipfile.ZipFile(io.BytesIO(body))
    except zipfile.BadZipFile as exc:
        raise HistorySourceError("深交所简称变更响应不是有效 XLSX") from exc
    with archive:
        names = set(archive.namelist())
        sheet_name = "xl/worksheets/sheet1.xml"
        if sheet_name not in names:
            raise HistorySourceError("深交所简称变更 XLSX 缺少首个工作表")
        shared = _shared_strings(archive)
        header: dict[str, int] | None = None
        rows: list[dict] = []
        try:
            with archive.open(sheet_name) as handle:
                for _event, item in ElementTree.iterparse(handle, events=("end",)):
                    if not (item.tag.endswith("}row") or item.tag == "row"):
                        continue
                    cells: dict[int, str] = {}
                    fallback = 0
                    for cell in item:
                        if not (cell.tag.endswith("}c") or cell.tag == "c"):
                            continue
                        index = _column_index(cell.attrib.get("r", ""), fallback)
                        fallback = index + 1
                        kind = cell.attrib.get("t")
                        if kind == "inlineStr":
                            value = "".join(
                                node.text or "" for node in cell.iter()
                                if node.tag.endswith("}t") or node.tag == "t"
                            )
                        else:
                            raw = next(
                                (node.text or "" for node in cell.iter()
                                 if node.tag.endswith("}v") or node.tag == "v"),
                                "",
                            )
                            if kind == "s":
                                try:
                                    value = shared[int(raw)]
                                except (ValueError, IndexError) as exc:
                                    raise HistorySourceError("深交所简称变更共享字符串索引无效") from exc
                            else:
                                value = raw
                        cells[index] = value.strip()
                    item.clear()
                    if not cells:
                        continue
                    if header is None:
                        labels = {value: index for index, value in cells.items()}
                        required = ("变更日期", "证券代码", "变更后简称")
                        if all(name in labels for name in required):
                            header = labels
                        continue
                    raw_date = cells.get(header["变更日期"], "")
                    code = cells.get(header["证券代码"], "").strip().zfill(6)
                    name = cells.get(header["变更后简称"], "").strip()
                    if not raw_date and not code and not name:
                        continue
                    if not re.fullmatch(r"\d{6}", code):
                        raise HistorySourceError(f"深交所简称变更证券代码无效: {code!r}")
                    if not name:
                        raise HistorySourceError("深交所简称变更缺少变更后简称")
                    changed = _iso_date(raw_date, label="深交所变更日期")
                    rows.append({
                        "symbol": f"{code}.SZ",
                        "change_date": changed,
                        "announce_date": changed,
                        "name": name,
                        "source": SZSE_SOURCE,
                    })
                    if len(rows) > MAX_RECORDS:
                        raise HistorySourceError("深交所简称变更记录超过上限")
        except HistorySourceError:
            raise
        except (zipfile.BadZipFile, ElementTree.ParseError, KeyError, OSError) as exc:
            raise HistorySourceError("深交所简称变更 XLSX 解析失败") from exc
    if header is None:
        raise HistorySourceError("深交所简称变更表缺少标准表头")
    return rows


class SZSEClient(_HTTPClient):
    """Official SZSE abbreviated-name change table, including older intervals."""

    def fetch_history(self) -> list[dict]:
        query = urlencode({
            "SHOWTYPE": "xlsx",
            "CATALOGID": "SSGSGMXX",
            "TABKEY": "tab2",
            "random": "0.1",
        })
        request = Request(
            SZSE_ENDPOINT + "?" + query,
            headers={
                "Accept": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet,*/*",
                "Referer": "https://www.szse.cn/www/market/stock/changename/index.html",
                "User-Agent": "Mozilla/5.0",
            },
        )
        body = self.fetch_bytes(request, label="深交所简称变更")
        return parse_szse_xlsx(body)
