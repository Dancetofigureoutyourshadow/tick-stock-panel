from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from app.custom.assistant import tools


def test_query_news_tool_uses_same_ranked_query_service(monkeypatch, tmp_path):
    captured = {}

    class FakeService:
        async def query(self, **kwargs):
            captured.update(kwargs)
            return {"query": kwargs["query"], "scope": "industry", "items": [{"title": "半导体政策", "rank": 1}], "candidate_count": 1}

    monkeypatch.setattr("app.services.news_feed.service", lambda _path: FakeService())
    result = asyncio.run(tools._query_news({
        "query": "科技行业政策", "scope": "auto", "sector": "科技", "limit": 10,
    }, tools.ToolContext(data_dir=Path(tmp_path))))
    assert captured["sector"] == "科技"
    assert captured["limit"] == 10
    assert result["items"][0]["rank"] == 1
    assert result["count"] == 1


def test_query_news_schema_is_registered():
    schemas = tools.build_tool_schemas()
    item = next(schema for schema in schemas if schema["function"]["name"] == "query_news")
    assert "query" in item["function"]["parameters"]["properties"]
    assert "sector" in item["function"]["parameters"]["properties"]


def test_query_news_requires_data_dir():
    with pytest.raises(ValueError):
        asyncio.run(tools._query_news({"query": "新闻"}, tools.ToolContext()))
