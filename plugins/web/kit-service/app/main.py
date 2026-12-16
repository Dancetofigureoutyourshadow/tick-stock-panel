"""FastAPI entrypoint: serves the embedded UI and the prediction API."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response

from .adapter import DataError
from .contracts import BatchRequest, JobResponse, PredictRequest, PredictResponse
from .jobs import JobManager
from .kit_engine import EngineUnavailable
from .panel_client import PanelError
from .service import KitService
from .settings import Settings, get_settings

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

UI_INDEX = Path(__file__).resolve().parent / "ui" / "index.html"


def create_app(settings: Settings | None = None, service: KitService | None = None) -> FastAPI:
    cfg = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        svc = service or KitService(cfg)
        app.state.svc = svc
        app.state.jobs = JobManager(svc)
        await svc.startup()
        try:
            yield
        finally:
            await svc.close()

    app = FastAPI(title="KiT forecasting service", version="0.1.0", lifespan=lifespan)

    @app.exception_handler(DataError)
    async def _data_error(_: Request, exc: DataError) -> JSONResponse:
        return JSONResponse(status_code=422, content={"detail": str(exc)})

    @app.exception_handler(EngineUnavailable)
    async def _engine_error(_: Request, exc: EngineUnavailable) -> JSONResponse:
        return JSONResponse(status_code=503, content={"detail": str(exc)})

    @app.exception_handler(PanelError)
    async def _panel_error(_: Request, exc: PanelError) -> JSONResponse:
        status = exc.status if exc.status in (401, 403, 429, 502, 503) else 502
        return JSONResponse(status_code=status, content={"detail": str(exc)})

    def svc(request: Request) -> KitService:
        return request.app.state.svc

    def jobs(request: Request) -> JobManager:
        return request.app.state.jobs

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(UI_INDEX, media_type="text/html; charset=utf-8")

    @app.get("/favicon.ico", include_in_schema=False)
    async def favicon() -> Response:
        return Response(status_code=204)

    @app.get("/healthz")
    async def healthz(request: Request) -> dict:
        return svc(request).healthz()

    @app.get("/api/meta")
    async def meta(request: Request) -> dict:
        return svc(request).meta()

    @app.get("/api/search")
    async def search(request: Request, q: str = "", limit: int = 20) -> dict:
        return {"items": await svc(request).search(q, limit=max(1, min(limit, 50)))}

    @app.post("/api/predict", response_model=PredictResponse)
    async def predict(request: Request, body: PredictRequest) -> dict:
        return await svc(request).predict(body)

    @app.get("/api/predict/{run_id}", include_in_schema=False)
    async def download(request: Request, run_id: str) -> FileResponse:
        row = svc(request).store.get_by_id(run_id)
        if row is None:
            raise HTTPException(404, "结果不存在或已清理")
        path = Path(row["npz_path"])
        if not path.is_file():
            raise HTTPException(410, "结果文件已丢失，请重新预测")
        return FileResponse(path, media_type="application/octet-stream", filename=f"{run_id}.npz")

    @app.delete("/api/predict/{run_id}")
    async def delete(request: Request, run_id: str) -> dict:
        ok = svc(request).store.delete(run_id)
        if not ok:
            raise HTTPException(404, "结果不存在")
        return {"ok": True}

    @app.get("/api/cache/stats")
    async def cache_stats(request: Request) -> dict:
        return svc(request).store.stats()

    @app.post("/api/jobs/batch", response_model=JobResponse)
    async def submit_batch(request: Request, body: BatchRequest) -> dict:
        return jobs(request).submit(body)

    @app.get("/api/jobs", response_model=list[JobResponse])
    async def list_jobs(request: Request) -> list[dict]:
        return svc(request).store.list_jobs()

    @app.get("/api/jobs/{job_id}", response_model=JobResponse)
    async def get_job(request: Request, job_id: str) -> dict:
        row = svc(request).store.get_job(job_id)
        if row is None:
            raise HTTPException(404, "任务不存在")
        return row

    return app


app = create_app()
