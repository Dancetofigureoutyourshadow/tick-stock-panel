"""历史股本解析。

财务股本按公告日可用，历史缺失时回退 instruments 最新股本。
总股本与流通股本都按同一口径解析，供回测矩阵按交易日读取 PIT 值。
"""
from __future__ import annotations

from datetime import date
from pathlib import Path

import polars as pl


def load_share_history(data_dir: Path) -> pl.DataFrame:
    """读取本地财务股本表；未同步或损坏时返回空表。"""
    path = data_dir / "financials" / "shares" / "part.parquet"
    if not path.exists():
        return pl.DataFrame()
    try:
        shares = pl.read_parquet(path, glob=False)
        if not {"symbol", "period_end", "float_shares"} <= set(shares.columns):
            return pl.DataFrame()
        return shares
    except Exception:
        return pl.DataFrame()


def load_st_history(data_dir: Path) -> pl.DataFrame:
    """读取本地 ST 简称变更事件；未同步或损坏时返回空表。

    change_date 是生效日期，announce_date 是已知日期，由状态解析器分别校验。
    缺少公告日期的事件不能作为已知历史状态。
    """
    path = data_dir / "financials" / "st_name_changes" / "part.parquet"
    if not path.exists():
        return pl.DataFrame()
    try:
        history = pl.read_parquet(path, glob=False)
        if not {"symbol", "change_date", "name", "is_st"} <= set(history.columns):
            return pl.DataFrame()
        return history
    except (OSError, pl.exceptions.PolarsError):
        return pl.DataFrame()


def _apply_historical_shares(
    rows: pl.DataFrame,
    shares: pl.DataFrame | None,
    column: str,
    *,
    today: date,
) -> pl.DataFrame:
    """为行情行解析某一类股本（total_shares / float_shares）。

    当日保留 rows[column]（维表最新值）；历史日期使用公告日不晚于交易日的最新
    股本事件，找不到历史记录时继续使用 rows[column]。公告日为空的事件不可用，
    不提前泄露尚未公告的数据。
    """
    required = {"symbol", "date", column}
    if (
        rows.is_empty()
        or not required <= set(rows.columns)
        or shares is None
        or shares.is_empty()
        or not {"symbol", "period_end", column} <= set(shares.columns)
    ):
        return rows

    def as_date_expr(source: pl.DataFrame, name: str) -> pl.Expr:
        dtype = source.schema[name]
        if dtype == pl.Utf8:
            return pl.col(name).str.to_date(strict=False)
        return pl.col(name).cast(pl.Date, strict=False)

    # 严格按公告日生效 (CONTRIBUTING §3.4): 缺失 announce_date 不可回退到 period_end,
    # 否则年报 12-31 会在次年 3-4 月公告前提前生效造成未来函数。
    if "announce_date" not in shares.columns:
        return rows
    available_date = as_date_expr(shares, "announce_date")

    history = (
        shares
        .select(
            pl.col("symbol").cast(pl.Utf8),
            available_date.alias("_share_available_date"),
            pl.col("period_end").cast(pl.Utf8).alias("_share_period_end"),
            pl.col(column).cast(pl.Float64, strict=False).alias(f"_historical_{column}"),
        )
        .filter(
            pl.col("symbol").is_not_null()
            & pl.col("_share_available_date").is_not_null()
            & (pl.col(f"_historical_{column}") > 0)
        )
        .sort(["symbol", "_share_available_date", "_share_period_end"])
        .unique(subset=["symbol", "_share_available_date"], keep="last")
        .sort(["symbol", "_share_available_date"])
    )
    if history.is_empty():
        return rows

    resolved = (
        rows
        .with_row_index("_share_row_order")
        .with_columns(
            pl.col("symbol").cast(pl.Utf8),
            pl.col("date").cast(pl.Date, strict=False).alias("_share_trade_date"),
        )
        .sort(["symbol", "_share_trade_date"])
        .join_asof(
            history,
            left_on="_share_trade_date",
            right_on="_share_available_date",
            by="symbol",
            strategy="backward",
            check_sortedness=False,
        )
        .with_columns(
            pl.when(pl.col("_share_trade_date") == pl.lit(today))
            .then(pl.col(column))
            .otherwise(
                pl.coalesce(f"_historical_{column}", column)
            )
            .alias(column)
        )
        .sort("_share_row_order")
    )
    return resolved.drop(
        "_share_row_order",
        "_share_trade_date",
        "_share_available_date",
        "_share_period_end",
        f"_historical_{column}",
    )


def apply_historical_float_shares(
    rows: pl.DataFrame,
    shares: pl.DataFrame | None,
    *,
    today: date,
) -> pl.DataFrame:
    """为行情行解析有效流通股本（历史按公告日，缺失降级维表）。"""
    return _apply_historical_shares(rows, shares, "float_shares", today=today)


def apply_historical_total_shares(
    rows: pl.DataFrame,
    shares: pl.DataFrame | None,
    *,
    today: date,
) -> pl.DataFrame:
    """为行情行解析有效总股本（历史按公告日，缺失降级维表）。

    供 enriched 落盘 total_shares 历史列使用：策略通过 market.field("total_shares")
    读取的是回测矩阵中的按日股本，而非 instruments 当前快照，消除市值前视。
    """
    return _apply_historical_shares(rows, shares, "total_shares", today=today)
