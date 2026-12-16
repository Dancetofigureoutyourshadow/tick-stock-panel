"""Prediction cache: sqlite/npz persistence plus per-key single-flight."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Awaitable, Callable
from typing import Any

from .store import ResultStore


def make_run_id(cache_key: str) -> str:
    return f"prd_{cache_key[:32]}"


def make_cache_key(*parts: str) -> str:
    h = hashlib.sha256()
    for part in parts:
        h.update(part.encode("utf-8"))
        h.update(b"\x1f")
    return h.hexdigest()


class PredictionCache:
    def __init__(self, store: ResultStore) -> None:
        self.store = store
        self._inflight: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._lock = asyncio.Lock()

    async def get_or_create(
        self,
        cache_key: str,
        factory: Callable[[], Awaitable[dict[str, Any]]],
    ) -> tuple[dict[str, Any], bool]:
        hit = self.store.get_by_key(cache_key)
        if hit is not None:
            return hit, True

        async with self._lock:
            waiter = self._inflight.get(cache_key)
            leader = waiter is None
            if leader:
                loop = asyncio.get_running_loop()
                waiter = loop.create_future()
                self._inflight[cache_key] = waiter

        assert waiter is not None
        if not leader:
            return await waiter, True

        try:
            result = await factory()
            waiter.set_result(result)
            return result, False
        except BaseException as exc:
            waiter.set_exception(exc)
            raise
        finally:
            async with self._lock:
                self._inflight.pop(cache_key, None)
