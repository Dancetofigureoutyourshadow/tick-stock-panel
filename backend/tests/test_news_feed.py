from __future__ import annotations

import asyncio
import json
from datetime import datetime
from types import SimpleNamespace

import pytest

from app.services import news_feed
from app.services.news_feed import NewsFeedError, NewsFeedService


class FakeResponse:
    def __init__(self, rows=(), *, first_rows=None):
        if first_rows is None:
            self.result_sets = (
                SimpleNamespace(rows=({"num": len(rows)},)),
                SimpleNamespace(rows=tuple(rows)),
            )
            self.rows = tuple(rows)
        else:
            self.result_sets = (SimpleNamespace(rows=tuple(first_rows)),)
            self.rows = tuple(first_rows)


class FakeClient:
    def __init__(self):
        self.calls = []
        self.now = datetime.now().replace(microsecond=0)

    def _news(self, title, **extra):
        return {
            "Title": title,
            "Summary": "公开摘要",
            "Info_Src": "财联社",
            "Issue_date": self.now.strftime("%Y-%m-%d %H:%M:%S"),
            "Url": "https://example.com/news",
            "rec_id": str(abs(hash(title))),
            **extra,
        }

    def news_channels(self):
        return [(201, "财经要闻"), (202, "国内财经"), (203, "国际财经"), (206, "宏观经济"), (207, "产经动态"), (213, "时政要闻")]

    def market_news(self, tab, *, page=1, page_size=50):
        self.calls.append(("home", tab, page, page_size))
        if page > 1:
            return FakeResponse()
        return FakeResponse([self._news(f"市场要闻 {tab}")])

    def channel_news(self, channel, *, page=1, page_size=50, keyword="", query1="1"):
        self.calls.append(("channel", channel, page, keyword))
        if page > 1:
            return FakeResponse()
        title = f"{keyword or channel} 行业新闻" if keyword else f"频道 {channel} 宏观政策新闻"
        return FakeResponse([self._news(title)])

    def news(self, code):
        self.calls.append(("stock_news", code))
        return FakeResponse([self._news("平安银行个股新闻")], first_rows=[self._news("平安银行个股新闻")])

    def company_news(self, code, section="gsyj", **kwargs):
        self.calls.append(("research", code, section))
        response = FakeResponse(first_rows=[{"T039": "平安银行业绩点评", "T012": self.now.strftime("%Y%m%d"), "T004": "买入", "T009": "分析师", "T011": 1234, "ybdz": "hash"}])
        response.result_sets = (
            SimpleNamespace(rows=({"T039": "平安银行业绩点评", "T012": self.now.strftime("%Y%m%d"), "T004": "买入", "T009": "分析师", "T011": 1234, "ybdz": "hash"},)),
            SimpleNamespace(rows=({"zs": 145},)),
        )
        return response

    def announcements(self, code):
        self.calls.append(("announcements", code))
        return FakeResponse(first_rows=[{"title": "平安银行公告", "issue_date": self.now.strftime("%Y-%m-%d"), "typename": "公司公告", "source": "深交所", "url": "https://example.com/a.pdf"}])

    def industry_analysis(self, code, section, **kwargs):
        self.calls.append(("industry", code, section))
        if section == "summary":
            return FakeResponse(first_rows=[{"bkname": "银行-全国性银行"}])
        return FakeResponse(first_rows=[{"Title": f"银行业{section}", "issue": self.now.strftime("%H:%M"), "rec_id": section}])


@pytest.fixture
def service(monkeypatch, tmp_path):
    fake = FakeClient()
    news_feed.clear_cache()
    monkeypatch.setattr(news_feed, "_CLIENT", fake)
    monkeypatch.setattr(news_feed, "_module_available", lambda: True)
    monkeypatch.setattr(news_feed, "_now", lambda: fake.now)
    service = NewsFeedService(tmp_path)
    return service, fake


def test_rows_selects_article_table_for_both_eltdx_layouts():
    market = SimpleNamespace(result_sets=(
        SimpleNamespace(rows=({"count": 3},)),
        SimpleNamespace(rows=({"Title": "市场新闻", "rec_id": "1"},)),
    ))
    research = SimpleNamespace(result_sets=(
        SimpleNamespace(rows=({"T039": "研报标题", "T011": 123},)),
        SimpleNamespace(rows=({"zs": 1},)),
    ))
    assert news_feed._rows(market)[0]["Title"] == "市场新闻"
    assert news_feed._rows(research)[0]["T039"] == "研报标题"


def test_home_and_stock_field_mapping(service):
    source, fake = service
    home = source.home(3)
    assert home["items"][0]["title"] == "市场要闻 3"
    assert home["items"][0]["url"].startswith("https://")
    research = source.stock("000001.SZ", kind="research")
    assert research["items"][0]["title"] == "平安银行业绩点评"
    assert research["items"][0]["detail_type"] == "lcyj"
    assert research["items"][0]["detail_id"] == "1234"
    announcements = source.stock("000001.SZ", kind="announcements")
    assert announcements["items"][0]["kind"] == "announcement"
    assert ("research", "000001", "gsyj") in fake.calls


def test_industry_news_and_reports_are_available_on_stock_detail(service):
    source, _fake = service
    result = source.stock("000001.SZ", kind="industry")
    assert result["industry_name"] == "银行-全国性银行"
    assert {item["kind"] for item in result["items"]} == {"industry_news", "industry_report"}


def test_channel_removes_duplicate_provider_rows_without_losing_has_more(service, monkeypatch):
    source, fake = service
    duplicate_rows = [
        fake._news("新修订的规则公布", rec_id="first-copy"),
        fake._news("新修订的规则公布", rec_id="second-copy"),
    ]
    monkeypatch.setattr(news_feed, "_request", lambda *_args, **_kwargs: FakeResponse(duplicate_rows))

    result = source.channel(201, page_size=2)

    assert len(result["items"]) == 1
    assert result["items"][0]["title"] == "新修订的规则公布"
    assert result["has_more"] is True


def test_item_preserves_detail_namespace_for_cache_and_industry_reports():
    cache = news_feed._item(
        {"title": "快讯", "rec_id": 88, "tableid": "tb_news_common", "issue_date": "2026-11-28"},
        kind="stock_news",
    )
    report = news_feed._item({"Title": "行业研报", "rec_id": 99}, kind="industry_report")
    assert cache["detail_type"] == "zx_cache"
    assert cache["detail_table"] == "tb_news_common"
    assert report["detail_type"] == "hyyb"
    assert report["detail_id"] == "99"


def test_detail_normalizes_article_body_and_cache_namespace(service, monkeypatch):
    source, _fake = service
    detail_response = SimpleNamespace(result_sets=(SimpleNamespace(rows=(
        {"Title": "行业研报", "Txt": "<p>正文</p><script>alert(1)</script>", "Url": "https://example.com/report"},
    )),))
    monkeypatch.setattr(news_feed, "_request", lambda *args, **kwargs: detail_response)
    result = source.detail("hyyb", "123")
    assert result["available"] is True
    assert result["title"] == "行业研报"
    assert result["body"] == "正文"
    assert "alert" not in result["body"]
    assert result["url"] == "https://example.com/report"

    monkeypatch.setattr(news_feed, "_request", lambda *args, **kwargs: SimpleNamespace(result_sets=(SimpleNamespace(rows=({"0": 0},)),)))
    assert source.detail("lcyj", "456")["available"] is False

    with pytest.raises(ValueError):
        source.detail("zx_cache", "123")


def test_invalid_symbol_and_upstream_failure(service, monkeypatch):
    source, _fake = service
    with pytest.raises(ValueError):
        source.stock("bad")
    monkeypatch.setattr(news_feed, "_request", lambda *_args, **_kwargs: (_ for _ in ()).throw(news_feed.NewsFeedError("upstream")))
    with pytest.raises(NewsFeedError):
        source.home(3)


def test_brief_returns_ranked_candidates(service):
    source, _fake = service
    result = source.brief(window_hours=24, limit=10)
    assert result["candidate_count"] > 0
    assert result["items"]
    assert result["items"][0]["rank"] == 1
    assert result["items"][0]["score_breakdown"]


def test_recap_news_fetches_bounded_bodies_and_degrades_per_item(service, monkeypatch):
    source, _fake = service
    items = [
        {
            "title": f"新闻{index}",
            "summary": "" if index == 0 else "已有摘要",
            "detail_type": "zx_cache",
            "detail_id": str(index),
            "rank": index + 1,
        }
        for index in range(13)
    ]
    calls = []

    monkeypatch.setattr(source, "brief", lambda limit=20: {"items": items})

    def fake_detail(detail_type, detail_id, **kwargs):
        calls.append((detail_type, detail_id, kwargs))
        if detail_id == "1":
            raise NewsFeedError("detail unavailable")
        return {"body": f"正文{detail_id}-" + "长" * 30}

    monkeypatch.setattr(source, "detail", fake_detail)

    result = source.recap_news(limit=13, body_limit=12)

    assert len(calls) == 12
    assert result[0]["has_body"] is True
    assert result[0]["snippet"].startswith("正文0-")
    assert len(result[0]["snippet"]) > len(result[0]["body"])
    assert len(result[0]["body"]) == 12
    assert result[1]["has_body"] is False
    assert result[1]["body"] == ""
    assert result[12]["body"] == ""
    assert result[0]["rank"] == 1


def test_stock_query_combines_news_research_announcements_and_industry(service):
    source, _fake = service
    result = asyncio.run(source.query(query="平安银行", scope="stock", symbol="000001.SZ", window_hours=72, limit=10))
    assert result["scope"] == "stock"
    assert result["items"]
    assert result["sector"] == "银行-全国性银行"


def test_macro_query_uses_macro_channels(service):
    source, _fake = service
    result = asyncio.run(source.query(query="宏观经济和美联储", scope="macro", window_hours=168, limit=10))
    assert result["scope"] == "macro"
    assert result["items"]


def test_ai_translation_is_whitelist_validated(service, monkeypatch, tmp_path):
    source, _fake = service
    # 用本地假词表，避免测试依赖用户 data 目录。
    from app.services.news_sectors import SectorEntry

    entries = [SectorEntry("半导体-设备", "industry", sample_symbols=("002371.SZ",))]
    monkeypatch.setattr(news_feed, "build_sector_vocabulary", lambda _path: entries)
    monkeypatch.setattr(news_feed, "prefilter_sectors", lambda _query, vocab, **_kwargs: vocab)

    async def fake_ai(*_args, **_kwargs):
        return json.dumps({"sectors": [{"name": "半导体-设备"}, {"name": "编造行业"}], "keywords": ["半导体", "设备"]})

    monkeypatch.setattr("app.services.ai_provider.generate_ai_text", fake_ai)
    monkeypatch.setattr(source, "industry", lambda _symbol, refresh=False: {"industry_name": "半导体-设备", "items": []})
    result = asyncio.run(source.query(query="科技行业政策", scope="industry", window_hours=72, limit=10))
    assert result["resolved"]["sectors"][0]["name"] == "半导体-设备"
    assert all(item["name"] != "编造行业" for item in result["resolved"]["sectors"])
    assert result["resolved"]["ai_used"] is True


def test_ai_failure_falls_back_without_breaking_query(service, monkeypatch):
    source, _fake = service
    from app.services.news_sectors import SectorEntry

    entries = [SectorEntry("半导体", "industry", sample_symbols=())]
    monkeypatch.setattr(news_feed, "build_sector_vocabulary", lambda _path: entries)
    monkeypatch.setattr(news_feed, "prefilter_sectors", lambda _query, vocab, **_kwargs: vocab)

    async def fail_ai(*_args, **_kwargs):
        raise RuntimeError("AI not configured")

    monkeypatch.setattr("app.services.ai_provider.generate_ai_text", fail_ai)
    result = asyncio.run(source.query(query="半导体行业", scope="industry", window_hours=72, limit=5))
    assert result["resolved"]["ai_used"] is False
    assert "items" in result


def test_status_does_not_require_network(monkeypatch, tmp_path):
    monkeypatch.setattr(news_feed, "_module_available", lambda: False)
    assert NewsFeedService(tmp_path).status()["available"] is False
