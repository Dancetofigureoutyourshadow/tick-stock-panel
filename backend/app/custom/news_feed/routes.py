"""ELTDX 新闻资讯 API。"""
from __future__ import annotations

import asyncio
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from app.config import settings
from app.services.news_feed import NewsFeedError, service

router = APIRouter(prefix="/api/custom/news", tags=["custom-news"])


class NewsQueryIn(BaseModel):
    query: str = ""
    scope: str = "auto"
    symbol: str | None = None
    sector: str | None = None
    window_hours: int = Field(default=72, ge=1, le=720)
    limit: int = Field(default=30, ge=1, le=50)
    refresh: bool = False


def _service(request: Request):
    repo = getattr(request.app.state, "repo", None)
    data_dir = getattr(getattr(repo, "store", None), "data_dir", None)
    return service(Path(data_dir) if data_dir else Path(settings.data_dir))


def _errors(exc: Exception) -> None:
    if isinstance(exc, NewsFeedError):
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    if isinstance(exc, ValueError):
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    raise exc


@router.get("/status")
def status(request: Request) -> dict:
    return _service(request).status()


@router.get("/channels")
def channels(request: Request) -> dict:
    try:
        return {"items": _service(request).channels()}
    except Exception as exc:
        _errors(exc)
        raise


@router.get("/home")
async def home(
    request: Request, tab: int = 3, page: int = 1, page_size: int = 20,
    refresh: bool = False,
) -> dict:
    try:
        return await asyncio.to_thread(_service(request).home, tab, page, page_size, refresh)
    except Exception as exc:
        _errors(exc)
        raise


@router.get("/channel/{channel}")
async def channel(
    request: Request, channel: int, page: int = 1, page_size: int = 20,
    keyword: str = "", refresh: bool = False,
) -> dict:
    try:
        return await asyncio.to_thread(
            _service(request).channel, channel, page=page, page_size=page_size,
            keyword=keyword, refresh=refresh,
        )
    except Exception as exc:
        _errors(exc)
        raise


@router.get("/policy")
async def policy(request: Request, page_size: int = 30, refresh: bool = False) -> dict:
    try:
        return await asyncio.to_thread(_service(request).policy, page_size, refresh)
    except Exception as exc:
        _errors(exc)
        raise


@router.get("/brief")
async def brief(
    request: Request, window_hours: int = Query(24, ge=1, le=720),
    limit: int = Query(30, ge=1, le=50), refresh: bool = False,
) -> dict:
    try:
        return await asyncio.to_thread(
            _service(request).brief, window_hours=window_hours, limit=limit, refresh=refresh,
        )
    except Exception as exc:
        _errors(exc)
        raise


@router.post("/query")
async def query(request: Request, body: NewsQueryIn) -> dict:
    try:
        return await _service(request).query(
            query=body.query, scope=body.scope, symbol=body.symbol,
            sector=body.sector, window_hours=body.window_hours,
            limit=body.limit, refresh=body.refresh,
        )
    except Exception as exc:
        _errors(exc)
        raise


@router.get("/detail")
async def detail(
    request: Request,
    detail_type: str = Query(..., min_length=1, max_length=20),
    record_id: str = Query(..., min_length=1, max_length=64),
    tableid: str | None = Query(default=None, max_length=64),
) -> dict:
    try:
        return await asyncio.to_thread(
            _service(request).detail, detail_type, record_id, tableid=tableid,
        )
    except Exception as exc:
        _errors(exc)
        raise


@router.get("/stock/{symbol}")
async def stock(
    request: Request, symbol: str, kind: str = "news", page: int = 1,
    page_size: int = 20, refresh: bool = False,
) -> dict:
    try:
        return await asyncio.to_thread(
            _service(request).stock, symbol, kind, page, page_size, refresh,
        )
    except Exception as exc:
        _errors(exc)
        raise


@router.get("/recap")
async def recap(request: Request, limit: int = Query(20, ge=1, le=50)) -> dict:
    try:
        items = await asyncio.to_thread(_service(request).recap_news, limit)
        return {"items": items, "count": len(items)}
    except Exception as exc:
        _errors(exc)
        raise
