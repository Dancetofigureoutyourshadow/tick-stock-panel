"""扶摇估值快照 → ext_data 每日增量（PB/PE/PCF）。

背景与口径
----------
`data/ext_data/valuation_hist` 的**存量**（2020-01-02~2026-11-12）由聚宽因子库中间量
重建（见 `generated/26-082/tools/build_valuation_history.py`）：

    PB  = price_no_fq / net_asset_per_share
    PE  = market_cap  / np_parent_company_owners_ttm   (归母净利润TTM)
    PCF = market_cap  / net_operate_cash_flow_ttm

存量之后的**增量**由本模块每日从扶摇 `valuations/snapshot` 追：其 `pb_mrq / pe_ttm /
pcf_ttm` 与上述重建口径同源同义。实测（2026-11-25）两者接缝误差：PB/PCF 完全相等，
PE 中位 0.03%、最大 0.08%，可无缝拼接。故直接写入同一个 `valuation_hist` 配置，
不引入第二套字段。

设计
----
- 全市场代码由 `prices/snapshot`（snapshot_all）取，再按 100 只/批调 `valuations/snapshot`；
- 写 `write_ext_parquet(snapshot_date=当日)` → `date=D/part.parquet`，与存量同 schema；
- 失败（未配 Key / 接口异常 / 空数据）软返回 0，绝不阻断盘后主管道。
"""
from __future__ import annotations

import logging
import time
from datetime import date
from pathlib import Path

import polars as pl

logger = logging.getLogger(__name__)

CONFIG_ID = "valuation_hist"
_BATCH = 100          # 扶摇 valuations/snapshot 单次上限 100 只
_THROTTLE_S = 0.12    # 批间隔, 实测 200+ 连发未触发 4001 限频

_FIELDS = ("pb_mrq", "pe_ttm", "pcf_ttm")


def _to_float(value) -> float | None:
    if value is None or value == "" or value == "null":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _build_client():
    """按已配置的 fuyao_api_key 建客户端; 未配置返回 None。"""
    from app.plugins.fuyao.client import FuyaoClient
    from app.plugins.fuyao.provider import get_api_key

    key = get_api_key()
    if not key:
        return None
    return FuyaoClient(api_key=key, timeout=30.0)


def fetch_valuation_rows(client) -> list[dict]:
    """全市场估值快照行：先取全部 thscode，再 100/批拉估值。单批失败记 warning 不中断。"""
    rows, _ = client.snapshot_all()
    codes = [r.get("thscode") for r in rows if r.get("thscode")]
    out: list[dict] = []
    for i in range(0, len(codes), _BATCH):
        if i:
            time.sleep(_THROTTLE_S)
        try:
            out.extend(client.valuations_snapshot(codes[i : i + _BATCH]))
        except Exception as e:  # noqa: BLE001 — 单批失败不致命
            logger.warning("扶摇估值批次 offset=%d 失败: %s", i, e)
    return out


def sync_fuyao_valuation(
    data_dir: Path | None = None,
    *,
    client=None,
    snapshot_date: date | None = None,
) -> int:
    """拉扶摇当日估值快照并写入 `valuation_hist` 当日分区，返回写入行数。

    软失败（配置缺失 / 未配 Key / 接口异常 / 空数据）返回 0，不抛异常。
    `client` / `snapshot_date` 可注入以便测试。
    """
    from app.config import settings
    from app.market_time import cn_today
    from app.services.ext_data import ExtConfigStore, write_ext_parquet

    root = Path(data_dir) if data_dir is not None else Path(settings.data_dir)
    cfg = ExtConfigStore(root).get(CONFIG_ID)
    if cfg is None:
        logger.warning("valuation_hist 扩展配置不存在, 跳过每日估值增量")
        return 0

    cli = client if client is not None else _build_client()
    if cli is None:
        logger.info("未配置 fuyao api key, 跳过每日估值增量")
        return 0

    try:
        rows = fetch_valuation_rows(cli)
    except Exception as e:  # noqa: BLE001
        logger.warning("扶摇估值快照拉取失败, 跳过本次增量: %s", e)
        return 0

    recs = []
    for r in rows:
        sym = r.get("thscode")
        if not sym:
            continue
        pb, pe, pcf = (_to_float(r.get(k)) for k in _FIELDS)
        if pb is None and pe is None and pcf is None:
            continue
        recs.append({"symbol": sym, "pb_mrq": pb, "pe_ttm": pe, "pcf_ttm": pcf})
    if not recs:
        logger.warning("扶摇估值快照解析后为空, 跳过本次增量")
        return 0

    df = pl.DataFrame(recs).with_columns(
        [pl.col(name).cast(pl.Float64) for name in _FIELDS]
    )
    day = snapshot_date or cn_today()
    written = write_ext_parquet(df, cfg, root, snapshot_date=day)
    logger.info("估值增量写入 %d 行 → valuation_hist date=%s", written, day)
    return written
