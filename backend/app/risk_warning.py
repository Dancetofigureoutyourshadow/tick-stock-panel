"""Point-in-time security status shared by screening, research and display.

Only plugin-synchronized dated events are evidence. Names and snapshots never
resolve an unknown historical state.
"""
from __future__ import annotations

import hashlib
from bisect import bisect_right
from datetime import date
from functools import lru_cache
from pathlib import Path

import polars as pl

from app.market_time import cn_today

STATUS_VERSION = "plugin-history-only-v2"
STATUS_COLUMNS = ("is_st", "is_delisted")


def history_signature(data_dir: Path) -> tuple:
    path = Path(data_dir).resolve() / "financials/st_name_changes/part.parquet"
    try:
        stat = path.stat()
        return str(path), stat.st_ino, stat.st_mtime_ns, stat.st_size, STATUS_VERSION
    except FileNotFoundError:
        return str(path), None, STATUS_VERSION


@lru_cache(maxsize=8)
def _load_history(signature: tuple) -> pl.DataFrame:
    from app.share_capital import load_st_history

    return load_st_history(Path(signature[0]).parents[2])


def get_st_history(data_dir: Path | None = None) -> pl.DataFrame:
    if data_dir is None:
        from app.config import settings

        data_dir = settings.data_dir
    return _load_history(history_signature(data_dir))


def history_version(data_dir: Path) -> str:
    return hashlib.sha256(repr(history_signature(data_dir)).encode()).hexdigest()


def _day(column: str) -> pl.Expr:
    return pl.col(column).cast(pl.String).str.slice(0, 10).str.to_date("%Y-%m-%d", strict=False)


def attach_st_status(
    rows: pl.DataFrame,
    history: pl.DataFrame | None = None,
    *,
    instruments: pl.DataFrame | None = None,
    data_dir: Path | None = None,
    today: date | None = None,
    overwrite_name: bool = False,
) -> pl.DataFrame:
    """Attach nullable ``is_st``/``is_delisted`` for each row's Beijing date.

    Select the latest *effective* event, then require its announcement to be
    known. A late/missing announcement leaves that interval unknown, rather
    than reviving a superseded state. Conflicting same-day events fail closed.
    ``instruments`` is accepted for compatibility but never used as evidence.
    """
    if rows.is_empty() or "symbol" not in rows.columns:
        return rows
    today = today or cn_today()
    history = get_st_history(data_dir) if history is None else history
    original_date = "date" if "date" in rows.columns else "datetime" if "datetime" in rows.columns else None
    out = rows.drop([c for c in (*STATUS_COLUMNS, "_is_st") if c in rows.columns]).with_row_index("_st_order")
    out = out.with_columns((_day(original_date) if original_date else pl.lit(today)).alias("_st_day"))
    out = out.with_columns(
        pl.lit(None, dtype=pl.String).alias("_st_name"),
        pl.lit(None, dtype=pl.Boolean).alias("is_st"),
        pl.lit(None, dtype=pl.Boolean).alias("is_delisted"),
    )
    if not history.is_empty() and {"symbol", "change_date", "name", "is_st"} <= set(history.columns):
        events = history.select(
            "symbol", _day("change_date").alias("_st_effective"),
            (_day("announce_date") if "announce_date" in history.columns else pl.lit(None, dtype=pl.Date)).alias("_st_announced"),
            pl.col("name").cast(pl.String).alias("_event_name"),
            pl.col("is_st").cast(pl.Boolean, strict=False).alias("_event_st"),
        ).filter(pl.col("_st_effective").is_not_null())
        # Even two conflicting ordinary names cannot be arbitrarily selected.
        events = events.group_by("symbol", "_st_effective").agg(
            pl.col("_st_announced").max(), pl.col("_event_name").first(),
            pl.col("_event_st").first(),
            pl.struct("_event_name", "_event_st").n_unique().alias("_st_variants"),
        ).sort("symbol", "_st_effective")
        if not events.is_empty():
            out = out.sort("symbol", "_st_day").join_asof(
                events, left_on="_st_day", right_on="_st_effective", by="symbol",
                strategy="backward", check_sortedness=False,
            )
            known = ((pl.col("_st_announced") <= pl.col("_st_day"))
                     & (pl.col("_st_variants") == 1) & pl.col("_event_st").is_not_null())
            out = out.with_columns(
                pl.when(known).then(pl.col("_event_st")).alias("is_st"),
                pl.when(known).then(pl.col("_event_name").str.contains("退", literal=True)).alias("is_delisted"),
                pl.when(known).then(pl.col("_event_name")).alias("_st_name"),
            ).drop("_st_effective", "_st_announced", "_event_name", "_event_st", "_st_variants")

    if "asset_type" in out.columns:
        out = out.with_columns(
            pl.when(pl.col("asset_type") != "stock").then(False).otherwise(pl.col(c)).alias(c)
            for c in STATUS_COLUMNS
        )
    if overwrite_name:
        out = out.with_columns(pl.col("_st_name").alias("name"))
    return out.sort("_st_order").drop("_st_order", "_st_day", "_st_name")


def exclude_st_expr(columns, *, include_delisted: bool = True) -> pl.Expr:
    """Only a known non-ST state passes an exclusion filter."""
    expression = ~pl.col("is_st") if "is_st" in columns else pl.lit(False)
    if include_delisted:
        expression &= ~pl.col("is_delisted") if "is_delisted" in columns else pl.lit(False)
    return expression.fill_null(False)


def status_for(repo, symbol: str, day: date) -> bool | None:
    result = attach_repo_st_status(pl.DataFrame({"symbol": [symbol], "date": [day]}), repo)
    return result["is_st"][0]


def st_status_lookup(history: pl.DataFrame):
    """冻结回放期间的事件；只在生效日或公告日重算状态，无需展开全市场逐日矩阵。"""
    timeline: dict[str, list[tuple[date, bool | None]]] = {}
    if not history.is_empty() and {"symbol", "change_date", "announce_date"} <= set(history.columns):
        keys = pl.concat([
            history.select("symbol", _day(column).alias("date"))
            for column in ("change_date", "announce_date")
        ]).drop_nulls().unique().sort("symbol", "date")
        if not keys.is_empty():
            rows = attach_st_status(keys, history)
            for symbol, day, status in rows.select("symbol", "date", "is_st").iter_rows():
                timeline.setdefault(symbol, []).append((day, status))

    def lookup(symbol: str, day: date) -> bool | None:
        events = timeline.get(symbol, ())
        index = bisect_right(events, day, key=lambda event: event[0])
        return events[index - 1][1] if index else None

    return lookup


def repo_st_history(repo) -> pl.DataFrame:
    if hasattr(repo, "get_st_history"):
        return repo.get_st_history()
    root = getattr(getattr(repo, "store", None), "data_dir", None)
    return get_st_history(root) if root is not None else pl.DataFrame()


def attach_repo_st_status(rows: pl.DataFrame, repo, *, day: date | None = None, overwrite_name=False):
    if rows.is_empty():
        return rows
    if day is not None:
        rows = rows.with_columns(pl.lit(day).alias("date"))
    return attach_st_status(rows, repo_st_history(repo), overwrite_name=overwrite_name)


def matrix_st_status(market, history: pl.DataFrame, instruments: pl.DataFrame | None = None, *, out=None):
    """Resolve a matrix in bounded chunks without materializing the full grid."""
    import numpy as np

    result = out if out is not None else {name: np.full(market.shape, np.nan, dtype=np.float32) for name in STATUS_COLUMNS}
    days = [date.fromisoformat(label[:10]) for label in market.timestamp_labels]
    count = len(days)
    for start in range(0, len(market.symbols), 256):
        symbols = list(market.symbols[start:start + 256])
        frame = pl.DataFrame({"symbol": np.repeat(symbols, count),
                              "date": np.tile(np.asarray(days, dtype="datetime64[D]"), len(symbols))})
        subset = history.filter(pl.col("symbol").is_in(symbols)) if not history.is_empty() else history
        status = attach_st_status(frame, subset)
        for name in STATUS_COLUMNS:
            result[name][:, start:start + len(symbols)] = status[name].cast(pl.Float32).to_numpy().reshape(len(symbols), count).T
    return result


def status_coverage(data, *, start: date, end: date) -> dict[str, int]:
    """Count actual dated price observations, excluding empty matrix cells."""
    import numpy as np

    if isinstance(data, pl.DataFrame):
        selected = data.filter(pl.col("date").is_between(start, end))
        if "close" in selected.columns:
            selected = selected.filter(pl.col("close").is_finite())
        values = {name: selected[name].cast(pl.Float32).to_numpy() if name in selected.columns
                  else np.full(selected.height, np.nan) for name in STATUS_COLUMNS}
        valid = np.ones(selected.height, dtype=bool)
    else:
        days = np.asarray([label[:10] for label in data.timestamp_labels])
        valid = np.isfinite(data.close) & ((days >= str(start)) & (days <= str(end)))[:, None]
        values = {name: data.fields.get(name, np.full(data.shape, np.nan)) for name in STATUS_COLUMNS}
    st, delisted = values["is_st"], values["is_delisted"]
    return {
        "rows": int(np.count_nonzero(valid)),
        "st": int(np.count_nonzero(valid & (st == 1))),
        "non_st": int(np.count_nonzero(valid & (st == 0))),
        "unknown_st": int(np.count_nonzero(valid & ~np.isfinite(st))),
        "unknown_delisted": int(np.count_nonzero(valid & ~np.isfinite(delisted))),
        "eligible": int(np.count_nonzero(valid & (st == 0) & (delisted == 0))),
    }
