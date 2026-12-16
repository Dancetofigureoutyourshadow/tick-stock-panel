from __future__ import annotations

import asyncio

import httpx
import pytest

from app.panel_client import PanelClient, PanelError


def test_daily_sends_bearer_and_parses_rows() -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers.get("authorization", "")
        seen["path"] = request.url.path
        seen["query"] = str(request.url.query)
        return httpx.Response(200, json={"rows": [{"date": "2026-11-14", "close": 1.0}]})

    async def run() -> list[dict]:
        client = PanelClient("http://panel", "tok", transport=httpx.MockTransport(handler))
        try:
            return await client.daily("000001.SZ", start_date="2026-01-01", end_date="2026-11-14")
        finally:
            await client.close()

    rows = asyncio.run(run())
    assert rows[0]["date"] == "2026-11-14"
    assert seen["auth"] == "Bearer tok"
    assert seen["path"] == "/api/kline/daily"
    assert "symbol=000001.SZ" in seen["query"]


def test_missing_token_maps_to_actionable_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"detail": "unauthorized"})

    async def run() -> None:
        client = PanelClient("http://panel", "", transport=httpx.MockTransport(handler))
        try:
            with pytest.raises(PanelError, match="PANEL_TOKEN"):
                await client.daily("000001.SZ", start_date="2026-01-01", end_date="2026-11-14")
        finally:
            await client.close()

    asyncio.run(run())


def test_scope_error_mentions_read_market() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"detail": "forbidden"})

    async def run() -> None:
        client = PanelClient("http://panel", "tok", transport=httpx.MockTransport(handler))
        try:
            with pytest.raises(PanelError, match="read:market"):
                await client.minute_range("000001.SZ", days=20)
        finally:
            await client.close()

    asyncio.run(run())


def test_connect_error_is_wrapped() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    async def run() -> None:
        client = PanelClient("http://127.0.0.1:1", "tok", transport=httpx.MockTransport(handler))
        try:
            with pytest.raises(PanelError, match="无法连接面板"):
                await client.search("000001")
        finally:
            await client.close()

    asyncio.run(run())
