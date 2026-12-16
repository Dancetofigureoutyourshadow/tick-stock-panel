from __future__ import annotations

import asyncio
from datetime import date
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import market_recap
from app.services.market_recap import _build_user_prompt


class Repo:
    def __init__(self, latest):
        self._latest = latest
        self.store = SimpleNamespace(data_dir="/tmp/news-test")

    def latest_daily_date(self):
        return self._latest


def _client(monkeypatch, latest, target):
    app = FastAPI()
    app.include_router(market_recap.router)
    app.state.repo = Repo(latest)
    app.state.quote_service = None
    app.state.depth_service = None
    captured = {}

    async def fake_stream(_repo, _quote, _depth, as_of, focus, news=None):
        captured["as_of"] = as_of
        captured["news"] = news
        yield '{"type":"done"}'

    monkeypatch.setattr(market_recap, "recap_market_stream", fake_stream)
    monkeypatch.setattr("app.services.news_feed.recap_news", lambda _path, limit: [{"title": "政策新闻", "rank": 1, "importance_tier": "policy", "published_date": "2026-11-28 10:00:00"}])
    return TestClient(app), captured


def test_latest_recap_receives_ranked_news(monkeypatch):
    client, captured = _client(monkeypatch, date(2026, 11, 28), None)
    response = client.post("/api/market-recap/analyze", json={"focus": ""})
    assert response.status_code == 200
    assert captured["news"][0]["rank"] == 1


def test_historical_recap_does_not_inject_current_news(monkeypatch):
    client, captured = _client(monkeypatch, date(2026, 11, 28), date(2026, 11, 1))
    response = client.post("/api/market-recap/analyze", json={"as_of": "2026-11-01"})
    assert response.status_code == 200
    assert captured["news"] == []


def test_recap_prompt_marks_ranked_candidates():
    prompt = _build_user_prompt({"as_of": "2026-11-28"}, [{"title": "政策新闻", "snippet": "摘要", "source": "证监会", "published_date": "2026-11-28", "rank": 1, "importance_tier": "policy"}], "")
    assert "已按重要性预排名" in prompt
    assert "#1·policy" in prompt


def test_recap_prompt_includes_article_body_and_marks_title_only():
    prompt = _build_user_prompt(
        {"as_of": "2026-11-28"},
        [
            {"title": "有正文", "body": "政策原文第一段"},
            {"title": "仅标题"},
        ],
        "",
    )

    assert "正文: 政策原文第一段" in prompt
    assert "正文: （无正文，仅标题）" in prompt


def test_load_recap_news_only_for_latest_trading_day(monkeypatch):
    from app.services.market_recap import _load_recap_news

    calls = []

    def fake_recap_news(data_dir, limit):
        calls.append((data_dir, limit))
        return [{"title": "最新新闻"}]

    monkeypatch.setattr("app.services.news_feed.recap_news", fake_recap_news)
    latest_repo = Repo(date(2026, 11, 28))
    historical_repo = Repo(date(2026, 11, 27))

    latest = asyncio.run(_load_recap_news(latest_repo, "2026-11-28"))
    historical = asyncio.run(_load_recap_news(historical_repo, "2026-11-01"))

    assert latest == [{"title": "最新新闻"}]
    assert historical == []
    assert calls == [("/tmp/news-test", 20)]
