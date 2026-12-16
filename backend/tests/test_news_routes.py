from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.custom.news_feed import routes


class FakeService:
    def status(self):
        return {"available": True, "provider": "eltdx", "version": "3.3.5"}

    def channels(self):
        return [{"id": 201, "name": "财经要闻"}]

    def home(self, *args, **kwargs):
        return {"items": [{"title": "首页新闻", "published_at": "2026-11-28 10:00:00"}]}

    def channel(self, *args, **kwargs):
        return {"items": []}

    def policy(self, *args, **kwargs):
        return {"items": []}

    def brief(self, *args, **kwargs):
        return {"items": [{"rank": 1, "title": "重点新闻", "final_score": 88}]}

    async def query(self, **kwargs):
        return {"query": kwargs.get("query"), "scope": "industry", "items": [], "resolved": {"scope": "industry"}}

    def stock(self, *args, **kwargs):
        return {"items": [], "industry_name": "银行"}

    def detail(self, *args, **kwargs):
        return {"available": True, "title": "详情标题", "body": "详情正文"}

    def recap_news(self, limit):
        return [{"title": "重点新闻", "rank": 1}]


def _client(monkeypatch):
    app = FastAPI()
    app.include_router(routes.router)
    app.state.repo = None
    monkeypatch.setattr(routes, "_service", lambda _request: FakeService())
    return TestClient(app)


def test_news_routes_cover_status_pages_brief_query_and_stock(monkeypatch):
    client = _client(monkeypatch)
    assert client.get("/api/custom/news/status").json()["available"] is True
    assert client.get("/api/custom/news/channels").json()["items"][0]["id"] == 201
    assert client.get("/api/custom/news/home").json()["items"][0]["title"] == "首页新闻"
    assert client.get("/api/custom/news/brief").json()["items"][0]["rank"] == 1
    response = client.post("/api/custom/news/query", json={"query": "科技行业政策", "scope": "industry"})
    assert response.status_code == 200
    assert response.json()["resolved"]["scope"] == "industry"
    assert client.get("/api/custom/news/stock/000001.SZ?kind=industry").status_code == 200
    detail = client.get("/api/custom/news/detail?detail_type=hyyb&record_id=123")
    assert detail.status_code == 200
    assert detail.json()["body"] == "详情正文"
    assert client.get("/api/custom/news/recap").json()["count"] == 1


def test_news_query_validation_is_bounded(monkeypatch):
    client = _client(monkeypatch)
    response = client.post("/api/custom/news/query", json={"query": "x", "limit": 100})
    assert response.status_code == 422
    response = client.post("/api/custom/news/query", json={"query": "x", "window_hours": 0})
    assert response.status_code == 422
