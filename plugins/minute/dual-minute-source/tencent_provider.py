from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import tempfile
import threading
from collections import deque
from concurrent.futures import FIRST_COMPLETED, CancelledError, ThreadPoolExecutor, wait
from datetime import date, datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4
from zoneinfo import ZoneInfo

import polars as pl

from app.config import settings
from app.data_providers.base import ProviderRequestError

from .tencent_client import TencentClient, TencentRateLimitError

logger = logging.getLogger(__name__)
BEIJING = ZoneInfo("Asia/Shanghai")
MAX_PAGES = 32
MAX_WORKERS = 5
OUTPUT_ROWS = 50_000
SCHEMA = {
    "symbol": pl.String,
    "datetime": pl.Datetime("us"),
    "open": pl.Float64,
    "high": pl.Float64,
    "low": pl.Float64,
    "close": pl.Float64,
    "volume": pl.Float64,
    "amount": pl.Float64,
}


def _now() -> datetime:
    return datetime.now(BEIJING).replace(tzinfo=None)


def _wallclock(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.astimezone(BEIJING).replace(tzinfo=None) if value.tzinfo else value


def _in_session(stamp: datetime) -> bool:
    clock = stamp.time()
    return time(9, 30) <= clock <= time(11, 30) or time(13, 1) <= clock <= time(15)


def _parse_bars(raw: list, symbol: str) -> list[dict]:
    rows = {}
    for item in raw:
        try:
            if not isinstance(item, list) or len(item) < 6 or not re.fullmatch(r"\d{12}", item[0]):
                raise ValueError("invalid minute row")
            stamp = datetime.strptime(item[0], "%Y%m%d%H%M")
            opened, close, high, low, volume = (float(value) for value in item[1:6])
            if not all(math.isfinite(value) for value in (opened, high, low, close, volume)):
                raise ValueError("non-finite minute value")
            if volume < 0 or low <= 0 or low > min(opened, close) or high < max(opened, close):
                raise ValueError("invalid OHLCV")
        except (TypeError, ValueError, OverflowError) as exc:
            raise ProviderRequestError(f"腾讯分钟 K 字段异常: {symbol}") from exc
        if not _in_session(stamp):
            continue
        row = dict(
            symbol=symbol,
            datetime=stamp,
            open=opened,
            high=high,
            low=low,
            close=close,
            volume=volume,
            amount=None,
        )
        if stamp in rows and rows[stamp] != row:
            raise ProviderRequestError(f"腾讯分钟 K 存在冲突时间记录: {symbol}")
        rows[stamp] = row
    return sorted(rows.values(), key=lambda row: row["datetime"])


def _attach_amounts(rows: list[dict], lines: list[str], asset_type: str) -> None:
    points = {}
    for line in lines:
        if not isinstance(line, str):
            continue
        parts = line.split()
        if len(parts) != 4 or not re.fullmatch(r"\d{4}", parts[0]):
            continue
        clock = parts[0]
        try:
            point = tuple(float(value) for value in parts[1:])
            if not all(math.isfinite(value) and value >= 0 for value in point) or point[0] <= 0:
                point = None
        except (ValueError, OverflowError):
            point = None
        points[clock] = None if clock in points else point
    for row in rows:
        stamp = row["datetime"]
        clock = stamp.strftime("%H%M")
        current = points.get(clock)
        if current is None:
            continue
        if clock == "0930":
            previous = (0.0, 0.0, 0.0)
        else:
            # 13:00 is a duplicate boundary snapshot, not a separate minute K.
            previous_clock = (
                "1130" if clock == "1301" else (stamp - timedelta(minutes=1)).strftime("%H%M")
            )
            previous = points.get(previous_clock)
        if previous is None:
            continue
        volume = current[1] - previous[1]
        amount = current[2] - previous[2]
        if amount < 0 or not math.isclose(volume, row["volume"], rel_tol=0, abs_tol=1e-6):
            continue
        if not math.isclose(current[0], row["close"], rel_tol=0, abs_tol=1e-8):
            continue
        if volume == 0 and amount != 0:
            continue
        if (
            asset_type != "index"
            and not row["low"] * volume * 100 - 0.01 <= amount <= row["high"] * volume * 100 + 0.01
        ):
            continue
        row["amount"] = round(amount, 2)


def _complete_days(symbols, start, end, asset_type):
    if asset_type == "index":
        return {}
    folder = settings.data_dir / ("kline_etf_minute" if asset_type == "etf" else "kline_minute")
    first = start.date() if start is not None else end.date()
    today = _now().date()
    complete = {}
    for partition in sorted(folder.glob("date=*")):
        try:
            day = date.fromisoformat(partition.name.removeprefix("date="))
        except ValueError:
            continue
        if day < first or day > end.date() or day >= today:
            continue
        files = list(partition.glob("*.parquet"))
        if not files:
            continue
        stamp = pl.col("datetime")
        clock = stamp.dt.time()
        session = clock.is_between(time(9, 31), time(11, 30)) | clock.is_between(time(13, 1), time(15))
        counts = (
            pl.scan_parquet(files, hive_partitioning=False)
            .select("symbol", "datetime")
            .filter(
                pl.col("symbol").is_in(symbols)
                & (stamp.dt.date() == day)
                & (stamp.dt.second() == 0)
                & (stamp.dt.microsecond() == 0)
                & session
            )
            .group_by("symbol").agg(stamp.n_unique().alias("minutes"))
            .filter(pl.col("minutes") == 240)
            .collect(engine="streaming")
        )
        complete[day] = set(counts["symbol"].to_list())
    return complete


def _write_checkpoint(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, suffix=".tmp", delete=False,
        ) as handle:
            temporary = Path(handle.name)
            json.dump(record, handle)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


class Provider:
    name = "tencent_minute"
    minute_history_days = 22

    def __init__(self, client=None):
        self.config = SimpleNamespace(datasets={"minute": {}})
        self._client = client if client is not None else TencentClient()
        self._resume_lock = threading.Lock()
        self.last_request_stats = {
            "requests": 0,
            "rate_limits": 0,
            "retries": 0,
            "failures": 0,
            "failed_symbols": 0,
            "failed_symbol_samples": [],
        }

    def _begin_resume(self, symbols, start, end, asset_type):
        key = hashlib.sha256("\0".join([asset_type, *sorted(symbols)]).encode()).hexdigest()
        path = settings.data_dir / "plugin_cache" / self.name / "resume" / f"{key}.json"
        token = uuid4().hex
        with self._resume_lock:
            if path.exists():
                record = json.loads(path.read_text(encoding="utf-8"))
                previous_start = datetime.fromisoformat(record["start"]) if record["start"] else None
                previous_end = datetime.fromisoformat(record["end"])
                if previous_start is not None:
                    start = min(start, previous_start) if start is not None else previous_start
                end = max(end, previous_end)
            _write_checkpoint(path, {
                "token": token, "start": start.isoformat() if start is not None else None,
                "end": end.isoformat(),
            })
        return path, token, start, end

    def _finish_resume(self, path, token):
        with self._resume_lock:
            if path.exists() and json.loads(path.read_text(encoding="utf-8"))["token"] == token:
                path.unlink()

    def iter_minute(
        self,
        symbols,
        start_time=None,
        end_time=None,
        asset_type="stock",
        freq="1m",
        on_chunk_done=None,
        *,
        resume=True,
    ):
        if freq != "1m":
            raise ProviderRequestError("腾讯分钟数据源仅支持 1m，其他周期请使用本地聚合")
        if asset_type not in ("stock", "etf", "index"):
            raise ProviderRequestError("腾讯分钟数据源仅支持股票、ETF 和指数")
        start, end = _wallclock(start_time), _wallclock(end_time) or _now()
        if start is not None and start > end:
            raise ProviderRequestError("分钟请求起始时间不能晚于截止时间")
        targets = list(dict.fromkeys(symbols))
        for symbol in targets:
            if not isinstance(symbol, str) or not re.fullmatch(r"\d{6}\.(SH|SZ|BJ)", symbol):
                raise ProviderRequestError(f"分钟标的代码格式不支持: {symbol}")
        pending = []
        current = 0
        total = len(targets)
        if on_chunk_done is not None:
            on_chunk_done(current, total)
        if not targets:
            return
        checkpoint = None
        complete = {}
        failures = {}
        stats_before = (
            self._client.stats_snapshot()
            if callable(getattr(self._client, "stats_snapshot", None))
            else {}
        )
        if resume and asset_type != "index":
            checkpoint, token, start, end = self._begin_resume(targets, start, end, asset_type)
            complete = _complete_days(targets, start, end, asset_type)
        cancelled = threading.Event()

        def fetch(symbol, cursor, timeline):
            try:
                if cancelled.is_set():
                    raise CancelledError()
                if symbol in complete.get(cursor, ()):
                    return [], cursor, timeline
                code = symbol[-2:].lower() + symbol[:6]
                rows = _parse_bars(
                    self._client.minute_page(code, cursor, cancelled=cancelled), symbol,
                )
                if not rows:
                    return [], None, timeline
                latest_day = rows[-1]["datetime"].date()
                if latest_day > cursor:
                    raise ProviderRequestError(f"腾讯分钟分页返回截止日期以后的数据: {symbol}")
                if start is not None and latest_day < start.date():
                    return [], None, timeline
                if cancelled.is_set():
                    raise CancelledError()
                if timeline is None:
                    try:
                        timeline = self._client.timeline(code, cancelled=cancelled)
                    except TencentRateLimitError:
                        raise
                    except ProviderRequestError as exc:
                        logger.warning("腾讯分钟成交额暂不可用，保留 OHLCV: %s: %s", symbol, exc)
                        timeline = {}
                daily_rows = [row for row in rows if row["datetime"].date() == latest_day]
                _attach_amounts(
                    daily_rows, timeline.get(latest_day.strftime("%Y%m%d"), []), asset_type,
                )
                return [
                    row for row in daily_rows
                    if row["datetime"] <= end and (start is None or row["datetime"] >= start)
                ], latest_day, timeline
            except CancelledError:
                raise

        executor = ThreadPoolExecutor(max_workers=MAX_WORKERS, thread_name_prefix="tencent-minute")
        futures = {}
        symbol_queue = deque()
        timelines = {}
        pages = {}
        for symbol in targets:
            if symbol.endswith(".BJ"):
                logger.warning("腾讯暂无北交所完整分钟 K，跳过 %s", symbol)
                current += 1
                if on_chunk_done is not None:
                    on_chunk_done(current, total)
                continue
            cursor = end.date()
            if resume:
                while cursor.weekday() >= 5:
                    cursor -= timedelta(days=1)
            if start is not None and cursor < start.date():
                current += 1
                if on_chunk_done is not None:
                    on_chunk_done(current, total)
                continue
            symbol_queue.append((symbol, cursor))
            timelines[symbol] = None
            pages[symbol] = 0
        try:
            while symbol_queue or futures:
                while symbol_queue and len(futures) < MAX_WORKERS:
                    symbol, cursor = symbol_queue.popleft()
                    futures[executor.submit(fetch, symbol, cursor, timelines[symbol])] = (symbol, cursor)
                done, _ = wait(futures, timeout=0.2, return_when=FIRST_COMPLETED)
                if not done and on_chunk_done is not None:
                    on_chunk_done(current, total)
                for future in done:
                    symbol, cursor = futures.pop(future)
                    try:
                        rows, latest_day, timelines[symbol] = future.result()
                    except CancelledError:
                        if not cancelled.is_set():
                            raise
                        continue
                    except Exception as exc:  # noqa: BLE001
                        failures[symbol] = str(exc)
                        logger.warning("腾讯分钟标的请求失败，保留断点待恢复 %s: %s", symbol, exc)
                        current += 1
                        if on_chunk_done is not None:
                            on_chunk_done(current, total)
                        continue
                    pages[symbol] += 1
                    if latest_day is None or start is None or latest_day <= start.date():
                        current += 1
                        if on_chunk_done is not None:
                            on_chunk_done(current, total)
                    else:
                        if pages[symbol] >= MAX_PAGES:
                            raise ProviderRequestError("腾讯分钟分页达到上限，请缩小请求时间范围")
                        previous = latest_day - timedelta(days=1)
                        if resume:
                            while previous.weekday() >= 5:
                                previous -= timedelta(days=1)
                        if start is not None and previous < start.date():
                            current += 1
                            if on_chunk_done is not None:
                                on_chunk_done(current, total)
                        else:
                            symbol_queue.append((symbol, previous))
                    pending.extend(rows)
                    while len(pending) >= OUTPUT_ROWS:
                        frame = pl.DataFrame(pending[:OUTPUT_ROWS], schema=SCHEMA)
                        del pending[:OUTPUT_ROWS]
                        yield frame.sort("symbol", "datetime")
            if pending:
                yield pl.DataFrame(pending, schema=SCHEMA).sort("symbol", "datetime")
                pending = []
            if failures:
                sample = "; ".join(
                    f"{symbol}: {failures[symbol]}" for symbol in sorted(failures)[:5]
                )
                raise ProviderRequestError(
                    f"腾讯分钟同步有 {len(failures)} 个标的失败，断点已保留: {sample}"
                )
        finally:
            cancelled.set()
            for future in futures:
                future.cancel()
            executor.shutdown(wait=True, cancel_futures=True)
            stats_after = (
                self._client.stats_snapshot()
                if callable(getattr(self._client, "stats_snapshot", None))
                else {}
            )
            self.last_request_stats = {
                key: max(0, stats_after.get(key, 0) - stats_before.get(key, 0))
                for key in ("requests", "rate_limits", "retries", "failures")
            }
            self.last_request_stats.update({
                "failed_symbols": len(failures),
                "failed_symbol_samples": sorted(failures)[:10],
            })
            logger.info("腾讯分钟同步请求统计: %s", self.last_request_stats)
        if checkpoint is not None:
            self._finish_resume(checkpoint, token)

    def get_minute(
        self,
        symbols,
        start_time=None,
        end_time=None,
        asset_type="stock",
        on_chunk_done=None,
        freq="1m",
    ) -> pl.DataFrame:
        stream = self.iter_minute(
            symbols, start_time, end_time, asset_type, freq, on_chunk_done, resume=False,
        )
        try:
            parts = list(stream)
        finally:
            stream.close()
        return pl.concat(parts).sort("symbol", "datetime") if parts else pl.DataFrame(schema=SCHEMA)

    def test_dataset(self, dataset: str, symbols=None) -> dict:
        result = {
            "provider": self.name,
            "dataset": dataset,
            "rows": 0,
            "columns": list(SCHEMA),
            "preview": [],
        }
        if dataset != "minute":
            return {**result, "error": "腾讯分钟数据源仅实现 minute 能力"}
        sample = (symbols or ["000001.SZ"])[:1]
        if sample[0].endswith(".BJ"):
            return {**result, "error": "腾讯暂不提供北交所完整分钟 K"}
        try:
            frame = self.get_minute(sample)
        except ProviderRequestError as exc:
            return {**result, "error": str(exc)}
        preview = frame.head(3).with_columns(pl.col("datetime").dt.strftime("%Y-%m-%d %H:%M:%S"))
        return {
            **result,
            "rows": frame.height,
            "preview": preview.to_dicts(),
            "amount_rows": frame.height - frame["amount"].null_count(),
        }

    def close(self) -> None:
        self._client.close()
