"""复盘「最近 N 个交易日」资金趋势 — 多日量能/情绪/板块资金聚合。

单日快照只能看到今天钱在哪, 看不出"持续吸金还是一日游"。本模块用一次
enriched 区间读取聚合最近 N 日的市场量能、涨跌停结构与概念板块资金,
供 AI 复盘注入多日上下文; 不逐日重复读盘、不额外扫全市场。

口径:
- change_pct 小数制(0.0321=+3.21%), amount 为元, 展示转亿元;
- 概念成分为当前快照回看历史(与 rps_rotation/market_mainline 同一口径),
  越近越准, 不适用于很早的历史复盘。
"""
from __future__ import annotations

import logging
from datetime import date, timedelta

import polars as pl

from app.services.rps_rotation import _load_concept_map_df

logger = logging.getLogger(__name__)

DEFAULT_DAYS = 10
_MIN_DAYS = 5
_MAX_DAYS = 20

_COLS = [
    "symbol", "date", "amount", "change_pct",
    "consecutive_limit_ups", "signal_broken_limit_up", "signal_limit_down",
]


def _load_range(repo, start: date, end: date) -> pl.DataFrame | None:
    """区间 enriched 读取; 缓存不覆盖时退回内存历史缓存(与 rps_rotation 同法)。"""
    df = repo.get_enriched_range(start, end, columns=_COLS)
    if df is not None and not df.is_empty():
        return df
    hist = getattr(repo, "_enriched_history_cache", None)
    if hist is None or hist.is_empty() or "date" not in hist.columns:
        return None
    cols = [c for c in _COLS if c in hist.columns]
    return hist.select(cols).filter(
        (pl.col("date") >= start) & (pl.col("date") <= end)
    )


def _daily_market(df: pl.DataFrame, dates: list[str]) -> list[dict]:
    """每个交易日的量能与涨跌停结构。"""
    out: list[dict] = []
    for d in dates:
        day = df.filter(pl.col("_d") == d)
        if day.is_empty():
            continue
        total = day.height
        change = day["change_pct"] if "change_pct" in day.columns else None
        up = int((change > 0).sum()) if change is not None else 0
        boards = day["consecutive_limit_ups"].fill_null(0) if "consecutive_limit_ups" in day.columns else None
        limit_up = int((boards >= 1).sum()) if boards is not None else 0
        max_boards = int(boards.max() or 0) if boards is not None else 0
        broken = 0
        if "signal_broken_limit_up" in day.columns:
            broken = int(day["signal_broken_limit_up"].fill_null(False).sum())
        limit_down = 0
        if "signal_limit_down" in day.columns:
            limit_down = int(day["signal_limit_down"].fill_null(False).sum())
        out.append({
            "date": d,
            "amount": float(day["amount"].sum() or 0) if "amount" in day.columns else 0.0,
            "up_pct": up / total * 100 if total else 0.0,
            "limit_up": limit_up,
            "broken": broken,
            "limit_down": limit_down,
            "max_boards": max_boards,
        })
    return out


def build_capital_trend(repo, days: int = DEFAULT_DAYS, end: date | None = None) -> dict:
    """聚合最近 N 个交易日资金趋势; 无数据返回 {}。"""
    days = max(_MIN_DAYS, min(_MAX_DAYS, int(days)))
    latest = end or repo.latest_daily_date()
    if latest is None:
        return {}
    start = latest - timedelta(days=days * 2 + 10)
    df = _load_range(repo, start, latest)
    if df is None or df.is_empty() or "date" not in df.columns:
        return {}

    dates = sorted({str(d) for d in df["date"].unique().to_list()})[-days:]
    if not dates:
        return {}
    df = df.with_columns(pl.col("date").cast(pl.Utf8).alias("_d")).filter(
        pl.col("_d").is_in(dates)
    )

    market = _daily_market(df, dates)

    concept_top: dict[str, list[dict]] = {}
    persist: dict[str, dict] = {}
    try:
        map_df, _ = _load_concept_map_df(repo, "concept")
    except Exception:  # noqa: BLE001 — 概念映射不可用不阻断量能趋势
        map_df = None
    if map_df is not None and not map_df.is_empty():
        joined = df.with_columns(
            pl.col("symbol").str.to_uppercase().alias("_sym_up")
        ).join(map_df, on="_sym_up", how="inner")
        if not joined.is_empty():
            agg = joined.group_by(["_d", "concept"]).agg(
                pl.col("amount").sum().alias("amount"),
                pl.col("change_pct").mean().alias("avg_pct"),
                (pl.col("change_pct") > 0).sum().alias("up_count"),
                (pl.col("change_pct") < 0).sum().alias("down_count"),
            ).rename({"_d": "date"})
            for d in dates:
                rows = (
                    agg.filter(pl.col("date") == d)
                    .sort("amount", descending=True)
                    .head(3)
                )
                items = []
                for r in rows.iter_rows(named=True):
                    item = {
                        "name": r["concept"],
                        "amount": float(r["amount"] or 0),
                        "avg_pct": float(r["avg_pct"] or 0),
                        "up_count": int(r["up_count"] or 0),
                        "down_count": int(r["down_count"] or 0),
                    }
                    items.append(item)
                    p = persist.setdefault(
                        item["name"], {"name": item["name"], "days": 0, "amount_sum": 0.0}
                    )
                    p["days"] += 1
                    p["amount_sum"] += item["amount"]
                concept_top[d] = items

    persist_list = sorted(
        persist.values(), key=lambda p: (-p["days"], -p["amount_sum"])
    )[:8]

    return {
        "days": len(dates),
        "dates": dates,
        "market": market,
        "concept_top": concept_top,
        "concept_persist": persist_list,
    }


def _md(d: str) -> str:
    """2026-11-18 → 11-18。"""
    return d[5:] if len(d) >= 10 else d


def _fmt_trend(trend: dict) -> str:
    if not trend or not trend.get("dates"):
        return ""
    dates = trend["dates"]
    market = {m["date"]: m for m in trend.get("market") or []}
    lines = [f"(统计区间: {dates[0]} ~ {dates[-1]}, 共 {len(dates)} 个交易日)"]

    amount_line = " / ".join(
        f"{_md(d)} {market[d]['amount'] / 1e8:.0f}" for d in dates if d in market
    )
    if amount_line:
        lines.append(f"- 每日成交额(亿元): {amount_line}")

    limit_line = " / ".join(
        f"{_md(d)} {market[d]['limit_up']}/{market[d]['broken']}/{market[d]['limit_down']}/{market[d]['max_boards']}"
        for d in dates if d in market
    )
    if limit_line:
        lines.append(f"- 每日涨停/炸板/跌停/最高连板: {limit_line}")

    breadth_line = " / ".join(
        f"{_md(d)} {market[d]['up_pct']:.1f}" for d in dates if d in market
    )
    if breadth_line:
        lines.append(f"- 每日上涨占比(%): {breadth_line}")

    sector_line = " / ".join(
        f"{_md(d)} " + "、".join(
            f"{i['name']}({i['avg_pct'] * 100:+.2f}%,{i['amount'] / 1e8:.0f}亿)"
            for i in (trend.get("concept_top") or {}).get(d, [])
        )
        for d in dates if (trend.get("concept_top") or {}).get(d)
    )
    if sector_line:
        lines.append(f"- 每日概念成交额Top3(涨幅%,成交额): {sector_line}")

    persist = trend.get("concept_persist") or []
    if persist:
        lines.append(
            "- 概念持续吸金榜(上榜天数/区间): " + "、".join(
                f"{p['name']} {p['days']}/{len(dates)}天"
                f"(日均{p['amount_sum'] / max(p['days'], 1) / 1e8:.0f}亿)"
                for p in persist
            )
        )
        lines.append("- 说明: 概念成分为当前快照回看历史, 越近越准。")
    return "\n".join(lines)


def build_recap_context(repo, days: int = DEFAULT_DAYS, end: date | None = None) -> str:
    """供复盘注入的多日资金趋势文本; 失败返回空串, 不阻断复盘主流程。"""
    try:
        return _fmt_trend(build_capital_trend(repo, days, end))
    except Exception as e:  # noqa: BLE001 — 趋势是增强维度, 失败降级
        logger.warning("资金趋势摘要构建失败: %s", e)
        return ""
