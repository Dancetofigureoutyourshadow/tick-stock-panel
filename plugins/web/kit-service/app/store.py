"""Persistent result store: one compressed npz per prediction + sqlite index."""

from __future__ import annotations

import io
import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

import numpy as np

_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
  id TEXT PRIMARY KEY,
  cache_key TEXT UNIQUE NOT NULL,
  symbol TEXT NOT NULL,
  scale TEXT NOT NULL,
  asof_bar TEXT NOT NULL,
  summary_json TEXT NOT NULL,
  npz_path TEXT NOT NULL,
  created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS jobs (
  id TEXT PRIMARY KEY,
  status TEXT NOT NULL,
  total INTEGER NOT NULL,
  done INTEGER NOT NULL,
  params_json TEXT NOT NULL,
  results_json TEXT NOT NULL,
  error TEXT,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
"""


class ResultStore:
    def __init__(self, results_dir: Path) -> None:
        self.results_dir = results_dir
        self.results_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(
            str(results_dir / "index.sqlite"), check_same_thread=False
        )
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(_SCHEMA)
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # -- prediction results ---------------------------------------------
    def get_by_key(self, cache_key: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM runs WHERE cache_key = ?", (cache_key,)
            ).fetchone()
        if row is None:
            return None
        return {
            "id": row["id"],
            "cache_key": row["cache_key"],
            "summary": json.loads(row["summary_json"]),
            "npz_path": row["npz_path"],
            "created_at": row["created_at"],
        }

    def get_by_id(self, run_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        if row is None:
            return None
        return {
            "id": row["id"],
            "cache_key": row["cache_key"],
            "summary": json.loads(row["summary_json"]),
            "npz_path": row["npz_path"],
            "created_at": row["created_at"],
        }

    def put(
        self,
        *,
        run_id: str,
        cache_key: str,
        symbol: str,
        scale: str,
        asof_bar: str,
        summary: dict[str, Any],
        arrays: dict[str, np.ndarray],
    ) -> str:
        npz_path = self.results_dir / f"{run_id}.npz"
        buf = io.BytesIO()
        np.savez_compressed(buf, **arrays)
        tmp = npz_path.with_suffix(".npz.tmp")
        tmp.write_bytes(buf.getvalue())
        tmp.replace(npz_path)
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO runs"
                " (id, cache_key, symbol, scale, asof_bar, summary_json, npz_path, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    run_id,
                    cache_key,
                    symbol,
                    scale,
                    asof_bar,
                    json.dumps(summary, ensure_ascii=False),
                    str(npz_path),
                    time.time(),
                ),
            )
            self._conn.commit()
        return str(npz_path)

    def delete(self, run_id: str) -> bool:
        with self._lock:
            row = self._conn.execute("SELECT npz_path FROM runs WHERE id = ?", (run_id,)).fetchone()
            if row is None:
                return False
            self._conn.execute("DELETE FROM runs WHERE id = ?", (run_id,))
            self._conn.commit()
        try:
            Path(row["npz_path"]).unlink(missing_ok=True)
        except OSError:
            pass
        return True

    def stats(self) -> dict[str, Any]:
        with self._lock:
            runs = self._conn.execute("SELECT COUNT(*) AS n FROM runs").fetchone()["n"]
            latest = self._conn.execute(
                "SELECT symbol, scale, asof_bar, created_at FROM runs ORDER BY created_at DESC LIMIT 5"
            ).fetchall()
        total_bytes = sum(p.stat().st_size for p in self.results_dir.glob("*.npz"))
        return {
            "runs": runs,
            "result_bytes": total_bytes,
            "latest": [dict(row) for row in latest],
        }

    # -- jobs -------------------------------------------------------------
    def upsert_job(self, job: dict[str, Any]) -> None:
        now = time.time()
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO jobs"
                " (id, status, total, done, params_json, results_json, error, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    job["id"],
                    job["status"],
                    job["total"],
                    job["done"],
                    json.dumps(job.get("params") or {}, ensure_ascii=False),
                    json.dumps(job.get("results") or [], ensure_ascii=False),
                    job.get("error"),
                    job.get("created_at") or now,
                    now,
                ),
            )
            self._conn.commit()

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return self._job_row(row) if row else None

    def list_jobs(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [self._job_row(row) for row in rows]

    def mark_interrupted_jobs(self) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE jobs SET status = 'failed', error = '服务重启，任务中断'"
                " WHERE status IN ('queued', 'running')"
            )
            self._conn.commit()

    @staticmethod
    def _job_row(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "status": row["status"],
            "total": row["total"],
            "done": row["done"],
            "params": json.loads(row["params_json"]),
            "results": json.loads(row["results_json"]),
            "error": row["error"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
