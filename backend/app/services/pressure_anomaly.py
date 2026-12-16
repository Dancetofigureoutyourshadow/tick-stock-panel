"""压异动扫描 — 基于 3/10/30 日偏离值与板块/分钟特征识别接近监管阈值的候选。"""
from __future__ import annotations

import logging
from datetime import date, timedelta
from pathlib import Path

import polars as pl

from app.services import abnormal_moves
from app.services.rps_rotation import _load_concept_map_df

logger = logging.getLogger(__name__)

WINDOWS = (3, 10, 30)
CLOSE_WATCH = 0.5
CLOSE_EDGE = 0.7
FLAT_DAY = 0.02
STRONG_DAY = 0.03
LOW_POS_RATIO = 0.3
SECTOR_STRONG = 0.05
WAVE_LOOKBACK = 250

_DAILY_COLS = [
    "symbol", "date", "close", "change_pct", "amount", "volume",
    "turnover_rate", "vol_ratio_5d", "high_60d", "low_60d",
    "deviate_3d", "deviate_10d", "deviate_30d",
]


def _ensure_limit_column(repo, df: pl.DataFrame, start: date, end: date) -> pl.DataFrame:
    """区间窄投影缺连板列时, 从日线 enriched 分区补齐。"""
    if df is None or df.is_empty() or "consecutive_limit_ups" in df.columns:
        return df
    root = repo.store.data_dir / "kline_daily_enriched"
    frames = []
    for part in sorted(root.glob("date=*")):
        try:
            d = date.fromisoformat(part.name.split("=", 1)[1])
        except (IndexError, ValueError):
            continue
        if not (start <= d <= end):
            continue
        fp = part / "part.parquet"
        if not fp.exists():
            continue
        try:
            frames.append(pl.read_parquet(
                fp, columns=["symbol", "date", "consecutive_limit_ups"],
            ))
        except Exception:  # noqa: BLE001
            continue
    if not frames:
        return df
    lim = pl.concat(frames, how="diagonal_relaxed")
    return df.join(lim, on=["symbol", "date"], how="left")


def _load_daily(repo, start: date, end: date) -> pl.DataFrame | None:
    df = repo.get_enriched_range(start, end, columns=_DAILY_COLS)
    if df is not None and not df.is_empty():
        return _ensure_limit_column(repo, df, start, end)
    hist = getattr(repo, "_enriched_history_cache", None)
    if hist is None or hist.is_empty() or "date" not in hist.columns:
        return None
    cols = [c for c in _DAILY_COLS if c in hist.columns]
    out = hist.select(cols).filter(
        (pl.col("date") >= start) & (pl.col("date") <= end)
    )
    return _ensure_limit_column(repo, out, start, end)


def _closeness(dev: float, threshold: float) -> float:
    return abs(dev) / threshold if threshold > 0 else 0.0


def _first_board_date(daily: pl.DataFrame, symbol: str) -> str | None:
    """当前波段的第一个涨停日, 用 MA60 与连续跌破识别新波段。"""
    rows = daily.filter(pl.col("symbol") == symbol).sort("_d")
    vals = [
        (str(r["_d"]), int(r.get("consecutive_limit_ups") or 0), float(r.get("close") or 0))
        for r in rows.iter_rows(named=True)
    ][-WAVE_LOOKBACK:]
    if len(vals) < 8:
        return None
    closes = [v[2] for v in vals]
    ma60 = [
        sum(closes[max(0, i - 59):i + 1]) / len(closes[max(0, i - 59):i + 1])
        for i in range(len(closes))
    ]
    streak_end = -1
    index = 60
    while index < len(vals):
        if closes[index] < ma60[index]:
            end = index
            while end + 1 < len(vals) and closes[end + 1] < ma60[end + 1]:
                end += 1
            if end - index + 1 >= 3:
                streak_end = end
            index = end + 1
        else:
            index += 1
    start_index = streak_end + 1 if streak_end >= 0 else 0
    limit_indices = [
        i for i, (_, boards, _) in enumerate(vals) if boards >= 1 and i >= start_index
    ]
    if not limit_indices:
        limit_indices = [i for i, (_, boards, _) in enumerate(vals) if boards >= 1]
    return vals[limit_indices[0]][0] if limit_indices else None


def _wave_metrics(daily: pl.DataFrame, symbol: str, first_board: str | None) -> dict:
    if not first_board:
        return {}
    rows = daily.filter(pl.col("symbol") == symbol).sort("_d")
    data = list(rows.iter_rows(named=True))
    dates = [str(row["_d"]) for row in data]
    if first_board not in dates:
        return {}
    index = dates.index(first_board)
    try:
        start_close = float(data[index].get("close") or 0)
        end_close = float(data[-1].get("close") or 0)
        pre = [float(row.get("amount") or 0) for row in data[max(0, index - 20):index]]
        post = [float(row.get("amount") or 0) for row in data[index:index + 20]]
        turnover = [float(row.get("turnover_rate") or 0) for row in data[index:]]
        return {
            "ret": (end_close / start_close - 1.0) if start_close else None,
            "amount_ratio": (sum(post) / len(post)) / (sum(pre) / len(pre))
            if pre and sum(pre) > 0 and post else None,
            "turnover_sum": sum(turnover),
        }
    except (TypeError, ValueError, IndexError):
        return {}


def _event_dates(daily: pl.DataFrame, symbol: str) -> list[str]:
    rows = daily.filter(pl.col("symbol") == symbol).sort("_d")
    out: list[str] = []
    previous = None
    for row in rows.iter_rows(named=True):
        close = float(row.get("close") or 0)
        boards = int(row.get("consecutive_limit_ups") or 0)
        change = close / previous - 1.0 if previous else 0.0
        if boards >= 1 or abs(change) >= 0.05:
            out.append(str(row["_d"]))
        previous = close or previous
    return out


def _candidates(
    daily: pl.DataFrame,
    names: dict[str, str],
    latest: str,
    board_history: pl.DataFrame | None = None,
) -> list[dict]:
    today = daily.filter(pl.col("_d") == latest)
    if today.is_empty():
        return []
    recent_dates = sorted({str(d) for d in daily["_d"].unique().to_list()})[-3:]
    recent = daily.filter(pl.col("_d").is_in(recent_dates)).group_by("symbol").agg(
        pl.col("change_pct").sort_by("_d").alias("chgs")
    )
    recent_map = {
        str(row["symbol"]): [float(c) for c in (row["chgs"] or []) if c is not None]
        for row in recent.iter_rows(named=True)
    }
    out: list[dict] = []
    for row in today.iter_rows(named=True):
        symbol = str(row["symbol"])
        today_change = float(row["change_pct"] or 0)
        if today_change >= abnormal_moves.rule_for(symbol, None).thresholds[3][0] * 0.95:
            continue
        changes = recent_map.get(symbol, [])
        if len(changes) < 3 or max(changes) < STRONG_DAY or abs(changes[-1]) > FLAT_DAY:
            continue
        name = names.get(symbol, symbol)
        if row.get("is_st") is not False:
            continue
        rule = abnormal_moves.rule_for(symbol, name)
        windows: dict[str, dict] = {}
        max_close = 0.0
        for day_count in WINDOWS:
            dev = row.get(f"deviate_{day_count}d")
            if dev is None or float(dev) <= 0:
                continue
            dev = float(dev)
            threshold = rule.thresholds[day_count][0]
            close = _closeness(dev, threshold)
            windows[f"{day_count}d"] = {
                "value": dev, "threshold": threshold, "closeness": close,
            }
            max_close = max(max_close, close)
        if not windows or not (CLOSE_WATCH <= max_close < 1.0):
            continue
        history = board_history if board_history is not None else daily
        first_board = _first_board_date(history, symbol)
        out.append({
            "symbol": symbol,
            "name": name,
            "first_board": first_board,
            "event_dates": _event_dates(history, symbol),
            "wave": _wave_metrics(history, symbol, first_board),
            "chgs": changes,
            "windows": windows,
            "max_closeness": max_close,
            "status": "edge" if max_close >= CLOSE_EDGE else "watch",
            "amount": float(row["amount"] or 0),
            "volume": float(row["volume"] or 0),
            "vol_ratio": float(row.get("vol_ratio_5d") or 0),
        })
    return out


def _sector_stats(daily: pl.DataFrame, latest: str, repo) -> tuple[dict, dict]:
    try:
        map_df, _ = _load_concept_map_df(repo, "concept")
    except Exception:  # noqa: BLE001
        return {}, {}
    if map_df is None or map_df.is_empty():
        return {}, {}
    try:
        from app.services import preferences
        cfg = preferences.get_mainline_filter_config()
    except Exception:  # noqa: BLE001
        cfg = {"min_members": 4, "max_members": 600, "blacklist": []}
    member_counts = map_df.group_by("concept").len().rename({"len": "_members"})
    keep = member_counts.filter(
        (pl.col("_members") >= int(cfg["min_members"]))
        & (pl.col("_members") <= int(cfg["max_members"]))
    )
    if cfg.get("blacklist"):
        keep = keep.filter(~pl.col("concept").is_in(list(cfg["blacklist"])))
    map_df = map_df.join(keep.select("concept"), on="concept", how="semi")
    if map_df.is_empty():
        return {}, {}
    today = daily.filter(pl.col("_d") == latest).with_columns(
        pl.col("symbol").str.to_uppercase().alias("_sym_up")
    )
    joined = today.join(map_df, on="_sym_up", how="inner")
    if joined.is_empty():
        return {}, {}

    def column(name: str):
        return pl.col(name) if name in joined.columns else pl.lit(None)

    span = column("high_60d") - column("low_60d")
    position = (
        pl.when(span > 0)
        .then((column("close") - column("low_60d")) / span)
        .otherwise(1.0)
    )
    limit_threshold = (
        pl.when(pl.col("symbol").str.ends_with(".BJ"))
        .then(0.295)
        .when(pl.col("symbol").str.slice(0, 2).is_in(["30", "68"]))
        .then(0.195)
        .otherwise(0.095)
    )
    joined = joined.with_columns([
        position.alias("_pos60"),
        ((column("change_pct") >= SECTOR_STRONG) | (column("change_pct") >= limit_threshold)).alias("_strong"),
        (column("change_pct") >= limit_threshold).alias("_limit_up"),
    ])
    agg = joined.group_by("concept").agg([
        pl.col("change_pct").mean().alias("avg_pct"),
        (pl.col("change_pct") > 0).sum().alias("up_count"),
        (pl.col("change_pct") < 0).sum().alias("down_count"),
        pl.col("_limit_up").sum().alias("limit_up_count"),
        (pl.col("_pos60") <= LOW_POS_RATIO).sum().alias("low_count"),
        ((pl.col("_pos60") <= LOW_POS_RATIO) & pl.col("_strong")).sum().alias("low_catchup"),
        pl.col("amount").sum().alias("amount"),
    ])
    stats = {row["concept"]: row for row in agg.iter_rows(named=True)}
    symbol_concepts: dict[str, list[str]] = {}
    for row in map_df.select(["_sym_up", "concept"]).iter_rows(named=True):
        symbol_concepts.setdefault(str(row["_sym_up"]), []).append(str(row["concept"]))
    return stats, symbol_concepts


def _minute_features(data_dir: Path, day: str, symbols: list[str]) -> dict[str, dict]:
    path = data_dir / "kline_minute" / f"date={day}" / "part.parquet"
    if not path.exists() or not symbols:
        return {}
    try:
        bars = (
            pl.scan_parquet(path)
            .select(["symbol", "datetime", "high", "close"])
            .filter(pl.col("symbol").is_in(symbols))
            .collect()
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("分钟数据读取失败: %s", exc)
        return {}
    out: dict[str, dict] = {}
    for sym, group in bars.group_by("symbol"):
        group = group.sort("datetime")
        closes = [float(value) for value in group["close"].to_list() if value is not None]
        highs = [float(value) for value in group["high"].to_list() if value is not None]
        if not closes or not highs or closes[0] <= 0:
            continue
        tail_start = closes[-31] if len(closes) >= 31 else closes[0]
        key = str(sym[0] if isinstance(sym, tuple) else sym)
        out[key] = {
            "fade": max(highs) / closes[0] - closes[-1] / closes[0],
            "tail30": (closes[-1] / tail_start - 1.0) if tail_start else 0.0,
        }
    return out


def _latest_metrics(repo, latest: str) -> dict[str, dict]:
    path = repo.store.data_dir / "kline_daily_enriched" / f"date={latest}" / "part.parquet"
    if not path.exists():
        return {}
    try:
        df = pl.read_parquet(path, columns=["symbol", "turnover_rate", "volume", "amount"])
    except Exception:  # noqa: BLE001
        return {}
    return {
        str(row["symbol"]): {
            "turnover": row.get("turnover_rate"),
            "volume": row.get("volume"),
            "amount": row.get("amount"),
        }
        for row in df.iter_rows(named=True)
    }


def _names(repo) -> dict[str, str]:
    try:
        instruments = repo.get_instruments_asset("stock")
        if instruments is None or instruments.is_empty() or "name" not in instruments.columns:
            return {}
        return {
            str(row["symbol"]): str(row["name"])
            for row in instruments.select(["symbol", "name"]).iter_rows(named=True)
            if row["name"]
        }
    except Exception:  # noqa: BLE001
        return {}


def _load_board_history(repo, latest: date, days: int = 400) -> pl.DataFrame | None:
    root = repo.store.data_dir / "kline_daily_enriched"
    frames = []
    for part in sorted(root.glob("date=*")):
        try:
            d = date.fromisoformat(part.name.split("=", 1)[1])
        except (IndexError, ValueError):
            continue
        if not (latest - timedelta(days=days) <= d <= latest):
            continue
        fp = part / "part.parquet"
        if not fp.exists():
            continue
        try:
            frames.append(pl.read_parquet(
                fp, columns=["symbol", "date", "close", "amount", "turnover_rate", "consecutive_limit_ups"],
            ))
        except Exception:  # noqa: BLE001
            continue
    if not frames:
        return None
    return pl.concat(frames, how="diagonal_relaxed").with_columns(
        pl.col("date").cast(pl.Utf8).alias("_d")
    )


def build_pressure_scan(repo, top: int = 8, end: date | None = None) -> dict:
    latest = end or repo.latest_daily_date()
    if latest is None:
        return {}
    daily = _load_daily(repo, latest - timedelta(days=20), latest)
    if daily is None or daily.is_empty() or "date" not in daily.columns:
        return {}
    from app.risk_warning import attach_repo_st_status
    daily = attach_repo_st_status(daily, repo)
    daily = daily.with_columns(pl.col("date").cast(pl.Utf8).alias("_d"))
    latest_str = latest.isoformat()
    if latest_str not in set(daily["_d"].unique().to_list()):
        return {}

    candidates = _candidates(
        daily, _names(repo), latest_str, _load_board_history(repo, latest),
    )
    if not candidates:
        return {}
    stats, symbol_concepts = _sector_stats(daily, latest_str, repo)
    metrics = _latest_metrics(repo, latest_str)
    for candidate in candidates:
        metric = metrics.get(str(candidate["symbol"])) or {}
        candidate["turnover"] = metric.get("turnover")
        if metric.get("volume"):
            candidate["volume"] = float(metric["volume"])
        best = None
        for name in symbol_concepts.get(str(candidate["symbol"]).upper(), []):
            sector = stats.get(name)
            if not sector:
                continue
            score = ((sector["low_catchup"] or 0), (sector["avg_pct"] or 0))
            if best is None or score > ((best[1]["low_catchup"] or 0), (best[1]["avg_pct"] or 0)):
                best = (name, sector)
        candidate["concept"] = best[0] if best else None
        candidate["sector"] = best[1] if best else None

    candidates.sort(
        key=lambda c: ((c["sector"] or {}).get("low_catchup") or 0, c["max_closeness"]),
        reverse=True,
    )
    rows = candidates[:top]
    features = _minute_features(
        repo.store.data_dir, latest_str, [str(candidate["symbol"]) for candidate in rows],
    )
    for candidate in rows:
        candidate["minute"] = features.get(str(candidate["symbol"]))
    return {"date": latest_str, "rows": rows}


def _pct(value: float | None) -> str:
    return f"{value * 100:+.1f}%" if value is not None else "—"


def _window_text(window: dict) -> str:
    return (
        f"{_pct(window['value'])}/{window['threshold'] * 100:.0f}%"
        f"({window['closeness'] * 100:.0f}%)"
    )


def build_recap_context(repo, top: int = 6, end: date | None = None) -> str:
    try:
        scan = build_pressure_scan(repo, top, end)
        rows = scan.get("rows") or []
        if not rows:
            return ""
        lines = [
            "(口径: 偏离值=个股N日累计涨幅-基准指数同期涨幅; 括号内为接近度=偏离值/阈值; "
            "压异动=任一窗口接近度50%-99%且当日未涨停, 近3日出现单日大涨后横盘; "
            f"板块低位=60日区间下{LOW_POS_RATIO * 100:.0f}%; 量能看成交额/换手率/量比)"
        ]
        for candidate in rows:
            sequence = "/".join(_pct(value) for value in candidate["chgs"])
            segment = f"{candidate['name']}({candidate['symbol']}) 每日{sequence}"
            for day_count in WINDOWS:
                window = candidate["windows"].get(f"{day_count}d")
                if window:
                    segment += f" | {day_count}日偏离{_window_text(window)}"
            wave = candidate.get("wave") or {}
            if wave.get("ret") is not None:
                segment += f" | 波段涨幅{wave['ret'] * 100:+.0f}%"
            if wave.get("amount_ratio") is not None:
                segment += f" 首板后20日均额/前20日{wave['amount_ratio']:.2f}倍"
            if wave.get("turnover_sum") is not None:
                segment += f" 区间累计换手{wave['turnover_sum']:.0f}%"
            sector = candidate.get("sector")
            if sector:
                segment += (
                    f" | 概念[{candidate['concept']}] 板块{_pct(sector['avg_pct'])}"
                    f"(涨{sector['up_count']}/跌{sector['down_count']}, 涨停{sector['limit_up_count']}, "
                    f"低位补涨{sector['low_catchup']}/{sector['low_count']}只, 成交{sector['amount'] / 1e8:.0f}亿)"
                )
            volume_bits = []
            if candidate.get("amount"):
                volume_bits.append(f"成交{candidate['amount'] / 1e8:.1f}亿")
            if candidate.get("turnover") is not None:
                volume_bits.append(f"换手{float(candidate['turnover']):.1f}%")
            if candidate.get("vol_ratio"):
                volume_bits.append(f"量比{candidate['vol_ratio']:.2f}")
            if volume_bits:
                segment += " | " + " ".join(volume_bits)
            minute = candidate.get("minute")
            if minute:
                segment += f" | 分时冲高回落{minute['fade'] * 100:.1f}%、尾盘30分{minute['tail30'] * 100:+.1f}%"
            lines.append(f"- {segment}")
        try:
            from app.services import dragon_tiger
            history = dragon_tiger.build_stock_history_context(
                repo.store.data_dir, rows, date.fromisoformat(scan["date"]),
            )
            if history:
                lines.extend(["", "## 首板至今龙虎榜", history])
        except Exception as exc:  # noqa: BLE001
            logger.info("压异动龙虎榜历史读取失败，按无降级: %s", exc)
        return "\n".join(lines)
    except Exception as exc:  # noqa: BLE001
        logger.warning("压异动摘要构建失败: %s", exc)
        return ""
