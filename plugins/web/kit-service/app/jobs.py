"""Sequential batch jobs for multiple symbols (persisted status, no auto-resume)."""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from typing import Any

from .contracts import BatchRequest, PredictRequest
from .service import KitService

logger = logging.getLogger(__name__)


class JobManager:
    def __init__(self, service: KitService) -> None:
        self.service = service
        self._tasks: dict[str, asyncio.Task[None]] = {}

    def submit(self, req: BatchRequest) -> dict[str, Any]:
        job_id = f"job_{uuid.uuid4().hex[:12]}"
        job = {
            "id": job_id,
            "status": "queued",
            "total": len(req.symbols),
            "done": 0,
            "params": req.model_dump(),
            "results": [],
            "error": None,
            "created_at": time.time(),
        }
        self.service.store.upsert_job(job)
        self._tasks[job_id] = asyncio.create_task(self._run(job, req))
        return self.service.store.get_job(job_id) or job

    async def _run(self, job: dict[str, Any], req: BatchRequest) -> None:
        job["status"] = "running"
        self.service.store.upsert_job(job)
        try:
            for symbol in req.symbols:
                entry: dict[str, Any]
                try:
                    result = await self.service.predict(
                        PredictRequest(
                            symbol=symbol,
                            scale=req.scale,
                            asof=req.asof,
                            n_paths=req.n_paths,
                            steps=req.steps,
                            seed=req.seed,
                        )
                    )
                    entry = {
                        "symbol": symbol,
                        "ok": True,
                        "id": result["id"],
                        "asof_bar": result["asof_bar"],
                        "probability_up": result["probability_up"],
                        "terminal_return_q50": result["terminal_return"]["q50"],
                        "cached": result["cached"],
                    }
                except Exception as exc:  # noqa: BLE001
                    entry = {"symbol": symbol, "ok": False, "error": str(exc)}
                job["results"].append(entry)
                job["done"] += 1
                self.service.store.upsert_job(job)
            job["status"] = "succeeded"
        except Exception as exc:
            logger.exception("batch job failed")
            job["status"] = "failed"
            job["error"] = str(exc)
        finally:
            self.service.store.upsert_job(job)
            self._tasks.pop(job["id"], None)
