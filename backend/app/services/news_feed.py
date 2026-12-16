"""ELTDX 新闻/公告服务。

提供首页要闻、政策频道、个股新闻/研报/公告，以及按重要性和相关性排名的
brief/query 查询。所有外部数据在边界归一化，不进入行情 Provider 或回测数据。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
import time
from collections.abc import Iterable
from datetime import date, datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, ClassVar

from app.config import settings
from app.market_time import CN_TZ
from app.services.news_rank import (
    dedupe_news,
    published_at,
    rank_news,
    split_terms,
)
from app.services.news_sectors import (
    SectorEntry,
    build_sector_vocabulary,
    prefilter_sectors,
    validate_sector_names,
)

logger = logging.getLogger(__name__)

_SYMBOL_RE = re.compile(r"^\d{6}\.(SH|SZ|BJ)$")
_ALLOWED_TABS = {1, 2, 3, 4, 5, 6, 7, 9}
_POLICY_CHANNELS = (201, 202, 206, 213)
_MACRO_CHANNELS = (206, 213, 202, 203, 201)
_INDUSTRY_CHANNELS = (207, 201, 202, 206, 213)
_HOME_SOURCES = ((3, "headlines"), (2, "today_focus"), (6, "essence"), (1, "rolling"))
_CACHE_TTL = {"page": 60.0, "query": 120.0, "stock": 300.0}
_CLIENT: Any = None
_CLIENT_LOCK = threading.Lock()
_REQUEST_LOCK = threading.Lock()
_LAST_REQUEST = 0.0
_CACHE: dict[tuple, tuple[float, Any]] = {}


class NewsFeedError(RuntimeError):
    """新闻源不可用或上游请求失败。"""


def _now() -> datetime:
    return datetime.now(CN_TZ).replace(tzinfo=None)


def _module_available() -> bool:
    try:
        import importlib.util

        return importlib.util.find_spec("eltdx") is not None
    except Exception:  # noqa: BLE001
        return False


def _version() -> str:
    try:
        import importlib.metadata

        return importlib.metadata.version("eltdx")
    except Exception:  # noqa: BLE001
        return ""


def _client():
    global _CLIENT
    if not _module_available():
        raise NewsFeedError('未安装 eltdx，请在 backend 虚拟环境执行 pip install "eltdx>=3.3.5"')
    if _CLIENT is None:
        try:
            from eltdx import F10Client

            _CLIENT = F10Client(timeout=8)
        except Exception as exc:
            raise NewsFeedError(f"ELTDX 新闻客户端初始化失败: {type(exc).__name__}") from exc
    return _CLIENT


def _safe_url(value: object) -> str | None:
    text = str(value or "").strip()
    return text if re.match(r"^https?://", text, flags=re.I) else None


class _ArticleTextParser(HTMLParser):
    """Convert upstream mixed HTML/plain text into safe display text."""

    _BLOCK_TAGS: ClassVar[set[str]] = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._hidden = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() in {"script", "style"}:
            self._hidden += 1
        elif not self._hidden and tag.lower() in self._BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in {"script", "style"} and self._hidden:
            self._hidden -= 1
        elif not self._hidden and tag.lower() in self._BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._hidden:
            self.parts.append(data)


def _plain_article_text(value: object) -> str:
    text = str(value or "").strip()
    if "<" not in text or ">" not in text:
        return text
    parser = _ArticleTextParser()
    try:
        parser.feed(text[:100_000])
        parser.close()
        return re.sub(r"[ \t]+", " ", "".join(parser.parts)).strip()
    except Exception:  # noqa: BLE001
        return re.sub(r"<[^>]*>", " ", text)


def _rows(response: Any) -> list[dict]:
    """Extract the data table from an ELTDX response.

    F10 endpoints are inconsistent: market/channel feeds put a one-row count
    table before the news rows, while company research puts the article rows in
    the first table and the count in the second.  Select the table with the
    strongest article-shaped fields instead of assuming a fixed index.
    """
    sets = getattr(response, "result_sets", None)
    if sets is None:
        rows = getattr(response, "rows", ()) or ()
        return [dict(row) for row in rows]
    candidates: list[tuple[int, int, list[dict]]] = []
    article_fields = {
        "title", "Title", "T039", "Issue_date", "issue_date", "T012",
        "rec_id", "T011", "Summary", "summary", "url", "Url",
    }
    for result_set in sets:
        rows = [dict(row) for row in (getattr(result_set, "rows", ()) or ())]
        if not rows:
            continue
        field_score = sum(1 for key in rows[0] if key in article_fields)
        # Prefer article-shaped rows; use row count as the main tie breaker.
        candidates.append((field_score, len(rows), rows))
    if not candidates:
        return []
    field_score, _count, rows = max(candidates, key=lambda item: (item[0], item[1]))
    # Count/error tables contain no article-shaped fields and must not leak out
    # as if they were news rows when an endpoint has no data.
    return rows if field_score else []


def _request(method: str, *args, **kwargs) -> Any:
    global _LAST_REQUEST
    client = _client()
    try:
        with _REQUEST_LOCK:
            delay = max(0.0, 0.15 - (time.monotonic() - _LAST_REQUEST))
            if delay:
                time.sleep(delay)
            _LAST_REQUEST = time.monotonic()
            return getattr(client, method)(*args, **kwargs)
    except NewsFeedError:
        raise
    except Exception as exc:
        raise NewsFeedError(f"ELTDX 新闻请求失败: {type(exc).__name__}") from exc


def _cache_get(key: tuple, refresh: bool = False) -> Any:
    if refresh:
        return None
    hit = _CACHE.get(key)
    if hit and time.monotonic() - hit[0] < _CACHE_TTL.get(str(key[0]), 60.0):
        return hit[1]
    return None


def _cache_put(key: tuple, value: Any) -> Any:
    _CACHE[key] = (time.monotonic(), value)
    if len(_CACHE) > 512:
        oldest = sorted(_CACHE, key=lambda k: _CACHE[k][0])[:128]
        for old in oldest:
            _CACHE.pop(old, None)
    return value


def _iso(value: datetime | None) -> str | None:
    return value.isoformat(sep=" ", timespec="seconds") if value else None


def _item(
    raw: dict, *, kind: str, symbol: str | None = None,
    channel: int | None = None, default_day: date | None = None,
    sector: str | None = None,
) -> dict | None:
    title = str(raw.get("Title") or raw.get("title") or raw.get("T039") or "").strip()
    if not title:
        return None
    stamp = published_at({
        "published_at": raw.get("Issue_date") or raw.get("issue_date") or raw.get("T012") or raw.get("issue"),
    }, default_day)
    item_id = raw.get("rec_id") or raw.get("T011") or raw.get("id")
    summary = raw.get("Summary") or raw.get("summary") or raw.get("summary_text") or ""
    source = raw.get("Info_Src") or raw.get("source") or raw.get("InfoSrc") or raw.get("sourse") or ""
    if raw.get("T004"):
        source = f"{source} · {raw['T004']}" if source else str(raw["T004"])
    if raw.get("T009"):
        summary = f"分析师: {raw['T009']}" + (f"；{summary}" if summary else "")
    # Preserve the upstream namespace so a later detail request cannot confuse
    # a cache record ID with an idreq record from another table.
    detail_type: str | None = None
    detail_table = str(raw.get("tableid") or "").strip() or None
    if kind == "research":
        detail_type = "lcyj"
    elif kind == "industry_report":
        detail_type = "hyyb"
    elif kind in {"industry_news", "channel", "rolling", "today_focus", "headlines", "essence", "home"}:
        detail_type = "zx"
    elif kind == "stock_news":
        detail_type = "zx_cache" if detail_table else "zx"
    elif kind == "announcement" and detail_table:
        detail_type = "zx_cache"
    return {
        "id": str(item_id or f"{title}:{_iso(stamp) or ''}"),
        "title": title,
        "summary": str(summary or "").strip(),
        "source": str(source or "").strip(),
        "published_at": _iso(stamp),
        "url": _safe_url(raw.get("Url") or raw.get("url")),
        "kind": kind,
        "channel": channel,
        "symbol": symbol,
        "sector": sector,
        "detail_type": detail_type,
        "detail_table": detail_table,
        "detail_id": str(item_id) if item_id is not None else None,
        "coverage_count": 1,
        "also_in": [str(channel)] if channel is not None else [kind],
    }


def _home_kind(tab: int) -> str:
    return {1: "rolling", 2: "today_focus", 3: "headlines", 6: "essence"}.get(tab, "home")


def _valid_page(page: int, page_size: int) -> tuple[int, int]:
    return max(1, min(20, int(page))), max(1, min(50, int(page_size)))


class NewsFeedService:
    """新闻服务；F10 客户端和词表都按需初始化。"""

    def __init__(self, data_dir: Path | None = None) -> None:
        self.data_dir = Path(data_dir) if data_dir is not None else Path(settings.data_dir)

    def status(self) -> dict:
        return {
            "available": _module_available(),
            "provider": "eltdx",
            "version": _version(),
            "install_hint": 'pip install "eltdx>=3.3.5"',
        }

    def channels(self) -> list[dict]:
        try:
            return [{"id": int(cid), "name": name} for cid, name in _client().news_channels()]
        except NewsFeedError:
            raise
        except Exception as exc:
            raise NewsFeedError(f"资讯频道读取失败: {type(exc).__name__}") from exc

    def home(self, tab: int = 3, page: int = 1, page_size: int = 20, refresh: bool = False) -> dict:
        if int(tab) not in _ALLOWED_TABS:
            raise ValueError("不支持的首页资讯栏目")
        page, page_size = _valid_page(page, page_size)
        key = ("page", "home", int(tab), page, page_size)
        cached = _cache_get(key, refresh)
        if cached is not None:
            return cached
        response = _request("market_news", int(tab), page=page, page_size=page_size)
        items = [item for row in _rows(response) if (item := _item(row, kind=_home_kind(int(tab)), default_day=_now().date()))]
        return _cache_put(key, self._page_result(items, page, page_size))

    def channel(
        self, channel: int, *, page: int = 1, page_size: int = 20,
        keyword: str = "", refresh: bool = False,
    ) -> dict:
        channel = int(channel)
        if channel not in {int(item["id"]) for item in self.channels()}:
            raise ValueError("不支持的资讯频道")
        page, page_size = _valid_page(page, page_size)
        keyword = str(keyword or "").strip()[:50]
        key = ("page", "channel", channel, page, page_size, keyword)
        cached = _cache_get(key, refresh)
        if cached is not None:
            return cached
        response = _request("channel_news", channel, page=page, page_size=page_size, keyword=keyword)
        items = [item for row in _rows(response) if (item := _item(row, kind="channel", channel=channel, default_day=_now().date()))]
        return _cache_put(key, self._page_result(items, page, page_size))

    def policy(self, page_size: int = 30, refresh: bool = False) -> dict:
        page_size = max(1, min(50, int(page_size)))
        items: list[dict] = []
        for channel in _POLICY_CHANNELS:
            items.extend(self.channel(channel, page_size=min(50, page_size), refresh=refresh)["items"])
        items.sort(key=lambda item: item.get("published_at") or "", reverse=True)
        return self._page_result(items[:page_size], 1, page_size)

    def detail(
        self, detail_type: str, record_id: str | int, *, tableid: str | None = None,
    ) -> dict:
        """Fetch one article body using its source-specific ELTDX namespace.

        ``zx_cache`` is the special ``CWSearch.zx_content`` path used by
        ``F10Client.news()`` cache rows; all other supported types use
        ``CWServ.tdxf10_gg_idreq``.  The endpoint may return ``{'0': 0}`` for
        an unsupported namespace despite reporting a successful transport, so
        usable title/body fields are required before declaring success.
        """
        detail_type = str(detail_type or "").strip().lower()
        if detail_type not in {"zx", "lcyj", "hyyb", "yj", "cwfx", "zx_cache"}:
            raise ValueError("不支持的资讯详情类型")
        record = str(record_id or "").strip()
        if not record or len(record) > 64 or not re.fullmatch(r"[A-Za-z0-9_-]+", record):
            raise ValueError("资讯详情记录 ID 不合法")
        table = str(tableid or "").strip()
        if detail_type == "zx_cache":
            if table not in {"tb_news_common", "tb_gg_abg"}:
                raise ValueError("资讯缓存详情 tableid 不受支持")
            response = _request("params", "CWSearch.zx_content", record, table)
        else:
            response = _request("detail", detail_type, record)
        rows = _rows(response)
        row = next(
            (
                item for item in rows
                if item.get("Title") or item.get("title") or item.get("Txt") or item.get("contents")
            ),
            None,
        )
        if row is None:
            return {"available": False, "detail_type": detail_type, "record_id": record}
        title = str(row.get("Title") or row.get("title") or "").strip()
        body = _plain_article_text(row.get("Txt") or row.get("contents") or row.get("summary") or "")
        return {
            "available": bool(title or body),
            "detail_type": detail_type,
            "record_id": record,
            "title": title or None,
            "body": body[:100_000],
            "published_at": str(row.get("Issue_date") or row.get("date") or "").strip() or None,
            "source": str(row.get("Info_Src") or row.get("sourse") or row.get("source") or "").strip(),
            "url": _safe_url(row.get("Url") or row.get("url") or row.get("url_ys")),
        }

    def stock(self, symbol: str, kind: str = "news", page: int = 1, page_size: int = 20, refresh: bool = False) -> dict:
        symbol = self._validate_symbol(symbol)
        if kind == "industry":
            return self.industry(symbol, refresh=refresh)
        if kind not in {"news", "research", "announcements"}:
            raise ValueError("kind 必须是 news/research/announcements/industry")
        page, page_size = _valid_page(page, page_size)
        key = ("stock", symbol, kind, page, page_size)
        cached = _cache_get(key, refresh)
        if cached is not None:
            return cached
        code = symbol[:6]
        if kind == "news":
            response = _request("news", code)
            raw_kind = "stock_news"
        elif kind == "research":
            response = _request("company_news", code, section="gsyj", page=page, page_size=page_size)
            raw_kind = "research"
        else:
            response = _request("announcements", code)
            raw_kind = "announcement"
        items = [item for row in _rows(response) if (item := _item(row, kind=raw_kind, symbol=symbol, default_day=_now().date()))]
        if kind == "news":
            stock_name = self._stock_name(symbol)
            if stock_name:
                # f10.news 是个股相关缓存，但实测会混入全市场快讯；只保留明确提及
                # 该股票名称或代码的记录，避免把别的公司新闻展示在个股详情里。
                items = [item for item in items if code in str(item.get("title") or "") or stock_name in str(item.get("title") or "") or stock_name in str(item.get("summary") or "")]
        return _cache_put(key, self._page_result(items[:page_size], page, page_size))

    def _stock_name(self, symbol: str) -> str:
        for path, name_column in (
            (self.data_dir / "instruments" / "instruments.parquet", "name"),
            (self.data_dir / "ext_data" / "ext_hy_ths" / "part.parquet", "股票简称"),
        ):
            try:
                import polars as pl
                if not path.exists():
                    continue
                df = pl.read_parquet(path, glob=False)
                symbol_column = "symbol" if "symbol" in df.columns else "股票代码" if "股票代码" in df.columns else None
                if symbol_column is None or name_column not in df.columns:
                    continue
                rows = df.filter(pl.col(symbol_column) == symbol).select(name_column).to_series().to_list()
                if rows and rows[0]:
                    return str(rows[0])
            except Exception as exc:  # noqa: BLE001
                logger.debug("个股名称读取失败 %s: %s", symbol, exc)
        return ""

    def industry(self, symbol: str, *, refresh: bool = False) -> dict:
        symbol = self._validate_symbol(symbol)
        key = ("stock", symbol, "industry")
        cached = _cache_get(key, refresh)
        if cached is not None:
            return cached
        code = symbol[:6]
        summary = _request("industry_analysis", code, "summary")
        summary_rows = getattr(summary, "rows", ()) or ()
        industry_name = str(summary_rows[0].get("bkname") or "") if summary_rows else ""
        news = _request("industry_analysis", code, "news")
        reports = _request("industry_analysis", code, "reports")
        items = []
        for raw in getattr(news, "rows", ()) or ():
            item = _item(raw, kind="industry_news", symbol=symbol, sector=industry_name, default_day=_now().date())
            if item:
                items.append(item)
        for raw in getattr(reports, "rows", ()) or ():
            item = _item(raw, kind="industry_report", symbol=symbol, sector=industry_name, default_day=_now().date())
            if item:
                items.append(item)
        return _cache_put(key, {"symbol": symbol, "industry_name": industry_name, "items": items})

    def brief(self, *, window_hours: int = 24, limit: int = 30, refresh: bool = False) -> dict:
        window_hours = self._window(window_hours)
        limit = max(1, min(50, int(limit)))
        key = ("query", "brief", window_hours, limit)
        cached = _cache_get(key, refresh)
        if cached is not None:
            return cached
        now = _now()
        start = now - timedelta(hours=window_hours)
        items = self._collect_brief(start, now, refresh=refresh)
        ranked = rank_news(items, mode="brief", now=now, limit=limit)
        return _cache_put(key, {
            "scope": "market", "window_hours": window_hours,
            "window_start": start.isoformat(), "window_end": now.isoformat(),
            "candidate_count": len(items), "items": ranked,
        })

    async def query(
        self, *, query: str = "", scope: str = "auto", symbol: str | None = None,
        sector: str | None = None, window_hours: int = 72, limit: int = 30,
        refresh: bool = False,
    ) -> dict:
        query = str(query or "").strip()[:200]
        scope = str(scope or "auto").lower()
        if scope not in {"auto", "market", "stock", "industry", "macro", "theme"}:
            raise ValueError("scope 不合法")
        if symbol:
            scope = "stock"
        elif sector:
            scope = "industry" if scope == "auto" else scope
        elif scope == "auto":
            scope = self._infer_scope(query)
        if scope == "stock" and not symbol:
            symbol = self._find_symbol(query)
        if scope == "stock" and not symbol:
            raise ValueError("个股查询请提供 600519.SH 这样的证券代码")
        if scope in {"market", "policy"}:
            return self.brief(window_hours=window_hours, limit=limit, refresh=refresh)
        if scope == "stock":
            return await asyncio.to_thread(self._query_stock, query, symbol, window_hours, limit, refresh)
        if scope == "macro":
            return await asyncio.to_thread(self._query_macro, query, window_hours, limit, refresh)
        return await self._query_industry(query, sector, window_hours, limit, refresh)

    async def _query_industry(
        self, query: str, sector: str | None, window_hours: int, limit: int, refresh: bool,
    ) -> dict:
        vocabulary = build_sector_vocabulary(self.data_dir)
        candidates = prefilter_sectors(sector or query, vocabulary)
        selected = prefilter_sectors(sector or query, vocabulary)
        # 精确命中时无需消耗 AI；其余情况让 AI 把自然语言翻译成词表名称。
        exact = validate_sector_names([sector or query], vocabulary)
        keywords = split_terms([sector or query])
        ai_used = False
        if not exact and query:
            translated = await self._translate_query(query, candidates)
            if translated is not None:
                selected = translated["sectors"]
                keywords = translated["keywords"] or keywords
                ai_used = True
        if exact:
            selected = exact
        if not selected:
            selected = prefilter_sectors(query or sector or "", vocabulary, limit=8)
        names = [entry.name for entry in selected]
        terms = split_terms([*(names), *keywords, sector or ""])
        if not terms:
            terms = split_terms([query])
        return await asyncio.to_thread(
            self._query_industry_sync, query, sector, selected, terms,
            window_hours, limit, refresh, ai_used,
        )

    async def _translate_query(self, query: str, candidates: list[SectorEntry]) -> dict | None:
        """调用现有 AI 提供方；失败或非法输出都交给本地回退。"""
        try:
            from app.services.ai_provider import generate_ai_text

            candidate_text = "\n".join(
                f"- {item.name} ({item.kind})" for item in candidates[:40]
            )
            text = await generate_ai_text([
                {"role": "system", "content": (
                    "你是 A 股行业/概念分类器。把用户问题翻译成候选列表中真实存在的行业/概念。"
                    "只输出 JSON，不要 Markdown。sectors 只能从候选列表选择；keywords 是用于新闻检索的短词。"
                    "格式：{\"scope\":\"industry\",\"sectors\":[{\"name\":\"...\"}],\"keywords\":[\"...\"]}"
                )},
                {"role": "user", "content": f"问题：{query}\n候选：\n{candidate_text}"},
            ], temperature=0.1, max_tokens=1200, timeout=20)
            match = re.search(r"\{.*\}", text, flags=re.S)
            if not match:
                return None
            payload = json.loads(match.group(0))
            names = [str(item.get("name") or "") for item in payload.get("sectors") or [] if isinstance(item, dict)]
            sectors = validate_sector_names(names, candidates)
            keywords = split_terms(payload.get("keywords") or [])[:20]
            if not sectors and not keywords:
                return None
            return {"sectors": sectors, "keywords": keywords}
        except Exception as exc:  # noqa: BLE001
            logger.info("新闻行业 AI 翻译回退本地匹配: %s", type(exc).__name__)
            return None

    def _query_stock(self, query: str, symbol: str, window_hours: int, limit: int, refresh: bool) -> dict:
        now = _now()
        start = now - timedelta(hours=self._window(window_hours))
        items: list[dict] = []
        for kind in ("news", "research", "announcements"):
            items.extend(self.stock(symbol, kind=kind, page_size=50, refresh=refresh)["items"])
        industry = self.industry(symbol, refresh=refresh)
        items.extend(industry["items"])
        sector = industry.get("industry_name") or ""
        ranked = rank_news(
            self._filter_window(items, start, now), mode="stock",
            query_terms=split_terms([query, symbol, symbol[:6]]), sector_terms=[sector],
            now=now, limit=limit,
        )
        return self._query_result(query, "stock", start, now, len(items), ranked, symbol=symbol, sector=sector)

    def _query_macro(self, query: str, window_hours: int, limit: int, refresh: bool) -> dict:
        now = _now()
        start = now - timedelta(hours=self._window(window_hours))
        items: list[dict] = []
        for channel in _MACRO_CHANNELS:
            items.extend(self._collect_channel(channel, start, refresh=refresh))
        ranked = rank_news(
            self._filter_window(items, start, now), mode="macro",
            query_terms=split_terms([query, "宏观", "政策", "经济"]), now=now, limit=limit,
        )
        return self._query_result(query, "macro", start, now, len(items), ranked)

    def _query_industry_sync(
        self, query: str, sector: str | None, selected: list[SectorEntry], terms: list[str],
        window_hours: int, limit: int, refresh: bool, ai_used: bool,
    ) -> dict:
        now = _now()
        start = now - timedelta(hours=self._window(window_hours))
        items: list[dict] = []
        for channel in _INDUSTRY_CHANNELS:
            for term in terms[:8] or [""]:
                # 定向关键词查询只取每频道首页候选；全局 brief 才负责多页覆盖。
                items.extend(self.channel(channel, page=1, page_size=50, keyword=term, refresh=refresh)["items"])
        symbols = [symbol for entry in selected for symbol in entry.sample_symbols][:8]
        for symbol in symbols:
            try:
                industry = self.industry(symbol, refresh=refresh)
                items.extend(industry["items"])
            except NewsFeedError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.debug("行业代表股新闻读取失败 %s: %s", symbol, exc)
        ranked = rank_news(
            self._filter_window(items, start, now), mode="industry",
            query_terms=split_terms([query, sector or "", *terms]), sector_terms=terms,
            now=now, limit=limit,
        )
        result = self._query_result(query, "industry", start, now, len(items), ranked, sector=sector)
        result["resolved"] = {
            "scope": "industry", "theme": sector or query,
            "sectors": [entry.to_dict() for entry in selected],
            "related_keywords": terms[:40],
            "seed_symbols": symbols,
            "ai_used": ai_used,
            "confidence": 0.9 if selected else 0.3,
        }
        return result

    def _collect_brief(self, start: datetime, now: datetime, refresh: bool) -> list[dict]:
        items: list[dict] = []
        for tab, _kind in _HOME_SOURCES:
            for page in range(1, 6):
                result = self.home(tab, page=page, page_size=50, refresh=refresh)
                rows = result["items"]
                items.extend(rows)
                if not rows or self._oldest_before(rows, start):
                    break
        for channel in _POLICY_CHANNELS:
            items.extend(self._collect_channel(channel, start, refresh=refresh))
        return self._filter_window(items, start, now)

    def _collect_channel(self, channel: int, start: datetime, *, keyword: str = "", refresh: bool = False) -> list[dict]:
        items: list[dict] = []
        for page in range(1, 6):
            result = self.channel(channel, page=page, page_size=50, keyword=keyword, refresh=refresh)
            rows = result["items"]
            items.extend(rows)
            if not rows or self._oldest_before(rows, start):
                break
        return items

    @staticmethod
    def _oldest_before(items: list[dict], start: datetime) -> bool:
        dates = [published_at(item) for item in items]
        valid = [item for item in dates if item is not None]
        return bool(valid) and min(valid) < start

    @staticmethod
    def _filter_window(items: Iterable[dict], start: datetime, now: datetime) -> list[dict]:
        result = []
        for item in items:
            stamp = published_at(item)
            if stamp is None or start <= stamp <= now:
                result.append(item)
        return result

    @staticmethod
    def _page_result(items: list[dict], page: int, page_size: int) -> dict:
        source_count = len(items)
        items = dedupe_news(items)
        return {
            "items": items, "page": page, "page_size": page_size,
            "has_more": source_count >= page_size,
            "provider": "eltdx", "fetched_at": _now().isoformat(),
        }

    @staticmethod
    def _query_result(query: str, scope: str, start: datetime, now: datetime, count: int, items: list[dict], **extra) -> dict:
        return {
            "query": query, "scope": scope,
            "window": {"start": start.isoformat(), "end": now.isoformat(), "hours": int((now - start).total_seconds() // 3600)},
            "candidate_count": count, "items": items, **extra,
        }

    @staticmethod
    def _window(value: int) -> int:
        return max(1, min(720, int(value)))

    @staticmethod
    def _validate_symbol(symbol: str) -> str:
        value = str(symbol or "").strip().upper()
        if not _SYMBOL_RE.fullmatch(value):
            raise ValueError("证券代码格式应为 000001.SZ / 600519.SH / 920001.BJ")
        return value

    def _find_symbol(self, query: str) -> str | None:
        match = re.search(r"\b\d{6}\.(?:SH|SZ|BJ)\b", query.upper())
        return match.group(0) if match else None

    @staticmethod
    def _infer_scope(query: str) -> str:
        if re.search(r"宏观|CPI|PPI|PMI|社融|美联储|降息|通胀|汇率|货币政策|财政政策", query, re.I):
            return "macro"
        if re.search(r"行业|板块|概念|产业链|半导体|科技|新能源|医药|消费|金融|地产|军工", query):
            return "industry"
        return "market"

    def recap_news(
        self,
        limit: int = 20,
        with_body: bool = True,
        body_limit: int = 1200,
    ) -> list[dict]:
        """复盘新闻：优先附带前 12 条正文，单条详情失败不影响其余条目。"""
        items = self.brief(limit=limit)["items"]
        result: list[dict] = []
        for index, item in enumerate(items):
            body = ""
            detail_type = item.get("detail_type")
            detail_id = item.get("detail_id")
            if with_body and index < 12 and detail_type and detail_id:
                try:
                    detail = self.detail(
                        str(detail_type),
                        str(detail_id),
                        tableid=item.get("detail_table"),
                    )
                    body = str(detail.get("body") or "").strip()
                except Exception:  # noqa: BLE001 — 单条详情失败不阻断列表
                    body = ""
            summary = str(item.get("summary") or "").strip()
            if not summary and body:
                summary = body[:180]
            result.append({
                "title": item.get("title") or "",
                "snippet": summary,
                "body": body[:body_limit],
                "has_body": bool(body),
                "url": item.get("url") or "",
                "source": item.get("source") or "",
                "published_date": item.get("published_at") or "",
                "rank": item.get("rank"),
                "importance_tier": item.get("importance_tier"),
                "importance_score": item.get("final_score"),
                "rank_reasons": item.get("rank_reasons") or [],
            })
        return result


_SERVICE: NewsFeedService | None = None


def service(data_dir: Path | None = None) -> NewsFeedService:
    global _SERVICE
    if data_dir is not None:
        return NewsFeedService(data_dir)
    if _SERVICE is None:
        _SERVICE = NewsFeedService()
    return _SERVICE


def recap_news(data_dir: Path, limit: int = 20) -> list[dict]:
    return service(data_dir).recap_news(limit=limit)


def clear_cache() -> None:
    global _CLIENT
    _CACHE.clear()
    with _CLIENT_LOCK:
        _CLIENT = None


__all__ = ["NewsFeedError", "NewsFeedService", "clear_cache", "recap_news", "service"]
