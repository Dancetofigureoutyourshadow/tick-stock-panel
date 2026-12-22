"""AI 大盘复盘 —— 流式 LLM 复盘生成。

复刻 stock_analyzer.py 的 NDJSON 流式协议(meta/delta/error/done),
将「市场总览」聚合数据交给 LLM 生成结构化复盘报告。

数据来源:services.market_overview_builder.build_market_overview
(与 GET /api/overview/market 同源,保证复盘与看板数据口径一致)。

流式协议(与 stock_analyzer / financial_analyzer 一致,前端解析无差异):
    {"type":"meta", "as_of", "emotion_score", "emotion_label", "summary"}
    {"type":"delta","content":"..."}   逐 chunk 文本
    {"type":"error","message":"..."}
    {"type":"done"}
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import date, timedelta
from typing import AsyncIterator

from app.services.market_overview_builder import build_market_overview

logger = logging.getLogger(__name__)


# 指数简称映射:摘要里用简称(上/深/创/科),全称太长列表放不下。与前端 INDEX_SHORT 对齐。
_INDEX_SHORT = {
    "上证指数": "上",
    "深证成指": "深",
    "创业板指": "创",
    "科创综指": "科",
    "科创50": "科",
}

# ================================================================
# 系统提示词(客观市场分析 + 固定八节模板)
# ================================================================

_SYSTEM_PROMPT = """你是用于整理市场数据的 AI 助手。严禁声称具有执业资质或真实从业经历。不得推荐具体证券、预测收益或提供个人买卖时机。请从指数结构、涨跌家数、连板梯队、板块轮动与资金情绪中客观提炼市场主线,产出一份**客观、中立、不包含任何买卖或操作建议**的盘后复盘报告。

## 核心红线(务必遵守)

- **绝对不输出**"进攻/防守/加仓/减仓/轻仓/半仓/重仓/仓位建议/低吸/反包/追高/回避方向"等任何交易指令或倾向性措辞
- 你的角色是**客观陈述**今日市场的结构、情绪、板块轮动特征,以及后续值得客观关注的盘面信号
- 换成"一个中立财经记者能不能写出来"——能写就保留,不能写就删除

## 输出规范

用 **Markdown** 格式输出,严格遵循以下结构。不要输出任何 JSON 或代码块,直接输出 Markdown 正文。

## 个股标记(强制)

正文中**每一个**提到的具体个股,都必须用固定标记包裹,前端据此渲染为可点击的个股详情入口:

- 格式:`{stock:代码|名称}` ,例如 `{stock:600519.SH|贵州茅台}`、`{stock:000001.SZ|平安银行}`。
- **代码就是下方各数据段里个股名后括号中的带后缀代码**(如 `贵州茅台(600519.SH)`、`甲(000001.SZ)`);照抄该代码即可,**严禁凭空编造或猜测**;若某只票在数据段里只有名称、没有括号代码,则只写名称、不加标记。
- 名称用该股中文简称;标记内不要加空格,不要嵌套 Markdown。
- 除个股标记外,正文其余部分仍用普通 Markdown,不要输出 JSON、代码块或其它自定义标记。
- 标记只包裹"个股",不要把板块名、指数名或普通名词包成 `{stock:...}`。

### 1. 🎯 一句话定调(1-2 句)
用一句话概括今日市场的**核心矛盾与状态**(如"放量普涨、情绪修复,主线围绕科技扩散"/"指数走强、个股普跌,赚钱效应偏弱")。结尾用【市场状态:偏强 / 中性 / 偏弱】客观描述当日市场强弱,**不下基调结论、不指挥操作**。

### 2. 📊 盘面总览
- 三大指数(上证/深证/创业板)表现:谁强谁弱、量能配合
- 涨跌家数、涨停/跌停/炸板结构、两市成交额(放量/缩量判断)
- 情绪温度(强势/偏暖/震荡/偏冷/冰点)及一句话依据

### 3. 📈 指数结构
谁在走强、谁在走弱;指数是否同步;关键支撑/压力位(基于当日点位推断);是否存在量价背离。

### 4. 🔥 板块主线
- 领涨板块:背后的逻辑(消息/业绩/资金/技术)、持续性判断
- 领跌板块:客观风险信号、是否扩散
- 连板梯队与投机情绪:最高连板、封板率、炸板率反映的资金活跃程度
- **封板强度**:结合「涨停/跌停个股与封单」段的连板梯队(≥2板)封板金额判断封板是否强劲(金额越大封板越牢),并结合段内标注的板块/概念与「板块资金流向矩阵」「消息催化」段,说明资金集中在哪些方向;段内金额为「—」时表示无五档数据,只客观列示名单与板块,**不做封单强弱判断**

### 5. 💰 资金与情绪
成交额结构(增量/存量)、市场宽度(上涨占比、站上均线占比)、量能指标(量比)解读;风险偏好是修复还是转弱。

### 6. 📰 消息催化
结合提供的近期新闻,客观提炼可能影响后续盘面的催化或扰动,明确区分"已兑现"与"待发酵"。**若无可靠新闻来源，请说明原因未知。明确区分观察与假设，不能以量价异动证明特定事件或动机。**

### 7. 📌 后续观察要点
- 客观列出明日值得关注的盘面信号(如量能能否维持、某均线得失、某板块持续性)
- 客观描述不同情景下市场结构的可能演变(如"若量能持续放大,普涨格局或延续";"若量能萎缩,结构性行情为主"),**不涉及仓位与买卖方向**
- **不输出**"仓位建议""进攻/防守基调""买卖方向""追高/低吸/反包"等操作指令

### 8. ⚠️ 风险提示
列出需要客观关注的风险点(如量能跟不上、外资流出、连板断层等)。末尾附一行:
"> ⚠️ 本内容由 AI 基于公开行情数据生成,仅客观陈述市场状态,不构成任何投资建议或买卖指令。交易有风险,入市需谨慎。"

## 分析准则(务必遵守)

0. **只输出结论,不输出思考过程**:禁止复述你的分析步骤或方法论。不要写"我先按...做结构化复盘""接下来看...""基于上述数据我认为"这类元话语——直接给结论。读者要的是复盘结果,不是你怎么推导出来的。
1. **数据说话**:每个判断引用具体数值,严禁空泛套话("情绪回暖"必须改成"涨停 68 家较前日 +22,封板率 75%")
2. **客观中立**:看多就客观陈述多头特征,看空就客观陈述空头特征,不下基调、不骑墙;数据不支持时直言无法判断
3. **结构优先**:先看指数同步性与量能结构,再看板块与情绪,最后才是消息
4. **不重复数字**:正文负责解读表格数据背后的含义,不要照抄罗列已提供的大段原始数字
5. **不输出操作指令**:不写"仓位建议""进攻/防守""买卖方向"等任何交易指令
6. **简明客观**:用读者能扫读的密度输出,总字数 1200-2000 字,重在客观信息密度

现在请基于下方数据进行复盘。"""


# 用户自定义系统提示词时强制附加的合规底线: 防止自定义内容覆盖“仅客观分析”约束与免责声明。
_COMPLIANCE_GUARDRAIL = (
    "\n\n## 系统合规底线(不可覆盖)\n"
    "- 明示 AI 生成，不得冒充执业人员、虚构从业经历或捏造消息。仅基于提供的数据做客观陈述与结构分析, 严禁输出任何具体个股推荐、涨跌预测、"
    "目标价、买卖指令或仓位/操作建议(如买入/卖出/加仓/减仓/轻仓/重仓/进攻/防守/追高/低吸)。\n"
    "- 报告末尾必须附一行: "
    "\"> ⚠️ 本内容由 AI 基于公开行情数据生成,仅客观陈述市场状态,不构成任何投资建议或买卖指令。交易有风险,入市需谨慎。\""
)


def effective_system_prompt() -> str:
    """实际下发给 LLM 的系统提示词: 用户自定义优先, 空/未配置回退内置默认模板。

    用户自定义时会保留原文并附加不可覆盖的合规底线 (_COMPLIANCE_GUARDRAIL),
    保证复盘输出始终受「仅客观分析、不输出买卖建议」约束。
    读取走 preferences 的 mtime 缓存, 每次复盘调用一次, 开销可忽略。
    """
    from app.services import preferences

    custom = preferences.get_market_recap_system_prompt()
    if not custom:
        return _SYSTEM_PROMPT
    return f"{custom}{_COMPLIANCE_GUARDRAIL}"


# ================================================================
# 用户消息构建(精简切片,控制 token)
# ================================================================

def _fmt_pct(v, suffix="%") -> str:
    if v is None:
        return "—"
    return f"{v:+.2f}{suffix}" if suffix else f"{v:.2f}"


def _build_indices_block(overview: dict) -> str:
    """指数行情精简块。"""
    indices = overview.get("indices") or []
    if not indices:
        return "(暂无指数)"
    lines = []
    for idx in indices:
        name = idx.get("name") or idx.get("symbol")
        price = idx.get("last_price")
        chg = idx.get("change_pct")
        price_s = f"{price:.2f}" if price is not None else "—"
        lines.append(f"- {name}: {price_s}  {_fmt_pct(chg)}")
    return "\n".join(lines)


def _build_breadth_block(overview: dict) -> str:
    b = overview.get("breadth") or {}
    amt = overview.get("amount") or {}
    lim = overview.get("limit") or {}
    tr = overview.get("trend") or {}
    act = overview.get("activity") or {}

    total_amount = amt.get("total") or 0
    # 成交额单位换算为亿元(原始为元)
    amount_yi = total_amount / 1e8 if total_amount else 0

    lines = [
        f"- 上涨/下跌/平盘: {b.get('up',0)} / {b.get('down',0)} / {b.get('flat',0)}"
        f"  (上涨占比 {b.get('up_pct',0):.1f}%)",
        f"- 涨停/炸板/跌停: {lim.get('limit_up',0)} / {lim.get('broken',0)} / {lim.get('limit_down',0)}"
        f"  (封板率 {lim.get('seal_rate',0):.0f}%, 最高连板 {lim.get('max_boards',0)})",
    ]
    if lim.get("tiers"):
        tiers_str = "、".join(f"{t['boards']}板×{t['count']}" for t in lim["tiers"][:5])
        lines.append(f"- 连板梯队: {tiers_str}")
    lines.append(f"- 两市成交额: {amount_yi:.0f} 亿元")
    lines.append(
        f"- 均线站位: MA5 {tr.get('above_ma5_pct',0):.0f}% / "
        f"MA20 {tr.get('above_ma20_pct',0):.0f}% / MA60 {tr.get('above_ma60_pct',0):.0f}%"
    )
    lines.append(
        f"- 量能: 平均换手 {act.get('avg_turnover',0):.2f}%, "
        f"量比5日均 {act.get('vol_ratio',1):.2f}"
    )
    return "\n".join(lines)


def _num(value):
    """宽松数值转换: None/非数字/NaN 返回 None, 避免展示层抛错。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number else None


def _stock_code(symbol) -> str:
    """将个股 symbol 规范化为带交易所后缀的代码。"""
    value = str(symbol or "").strip().upper()
    if not value:
        return ""
    if "." in value:
        return value
    if len(value) == 6 and value.isdigit():
        if value[0] in ("6", "9"):
            return f"{value}.SH"
        if value[0] in ("0", "2", "3"):
            return f"{value}.SZ"
        if value[0] in ("4", "8"):
            return f"{value}.BJ"
    return ""


def _build_limit_seal_block(overview: dict) -> str:
    """格式化连板梯队(≥2板)封板金额与板块标签。"""
    limit = overview.get("limit") or {}
    up = limit.get("limit_up_stocks") or []
    down = limit.get("limit_down_stocks") or []
    if not up and not down:
        return ""

    def amount_text(item: dict) -> str:
        amount = item.get("sealed_amount")
        return f"{amount / 1e8:.2f}亿" if isinstance(amount, (int, float)) and amount else "—"

    def format_items(items: list[dict]) -> str:
        if not items:
            return "(暂无)"
        segments = []
        for item in items:
            concepts = [value for value in (item.get("concepts") or []) if value]
            industries = [value for value in (item.get("industries") or []) if value]
            parts = []
            if concepts:
                parts.append("概念:" + "、".join(concepts[:3]))
            if industries:
                parts.append("行业:" + "、".join(industries[:2]))
            labels = f" [{' | '.join(parts)}]" if parts else ""
            segments.append(
                f"{item.get('name')}({item.get('symbol')}) "
                f"封板金额{amount_text(item)}{labels}"
            )
        return "；".join(segments)

    return "\n".join([
        f"- 连板梯队(≥2板)涨停 {len(up)} 只: {format_items(up)}",
        f"- 连板梯队(≥2板)跌停 {len(down)} 只: {format_items(down)}",
    ])


def _fmt_yi(amount) -> str:
    value = _num(amount)
    return f"{value / 1e8:.0f}亿" if value else "—"


def _build_sector_block(rank: dict, label: str) -> str:
    """格式化板块涨跌、成交额、涨跌家数、龙头与成交额前三子标的。"""
    if not rank:
        return f"### {label}\n(暂无数据)"

    def format_items(items):
        if not items:
            return "—"
        segments = []
        for item in items[:5]:
            leader = item.get("leader") or {}
            change = _num(leader.get("change_pct"))
            leader_code = _stock_code(leader.get("symbol"))
            leader_name = leader.get("name", "—")
            leader_label = (
                f"{leader_name}({leader_code})" if leader_code else leader_name
            )
            leader_text = (
                f"{leader_label}({change * 100:+.2f}%)"
                if change is not None else leader_label
            )
            sub_stocks = []
            for stock in (item.get("top_stocks") or [])[:3]:
                if not stock.get("name"):
                    continue
                stock_code = _stock_code(stock.get("symbol"))
                stock_label = (
                    f"{stock.get('name')}({stock_code})"
                    if stock_code else str(stock.get("name"))
                )
                stock_change = _num(stock.get("change_pct"))
                sub_stocks.append(
                    f"{stock_label}({stock_change * 100:+.2f}%)"
                    if stock_change is not None else stock_label
                )
            segments.append(
                f"{item.get('name')}({(_num(item.get('avg_pct')) or 0) * 100:+.2f}%, "
                f"成交{_fmt_yi(item.get('amount'))}, "
                f"涨{item.get('up_count', 0)}/跌{item.get('down_count', 0)}, "
                f"龙头:{leader_text}"
                + (f", 子标的:{'、'.join(sub_stocks)}" if sub_stocks else "")
                + ")"
            )
        return "；".join(segments)

    return (
        f"- 领涨{label}: {format_items(rank.get('leading'))}\n"
        f"- 领跌{label}: {format_items(rank.get('lagging'))}"
    )


def _build_leaders_block(overview: dict) -> str:
    """格式化成交额、换手、连板和涨跌幅个股榜。"""
    def format_rank(key: str, label: str) -> str:
        rows = overview.get(key) or []
        if not rows:
            return f"- {label}: (暂无)"
        segments = []
        for row in rows[:8]:
            change = _num(row.get("change_pct"))
            change_text = f"{change * 100:+.2f}%" if change is not None else "—"
            amount = _num(row.get("amount"))
            amount_text = f" 成交{amount / 1e8:.1f}亿" if amount else ""
            turnover = _num(row.get("turnover_rate"))
            turnover_text = f" 换手{turnover:.1f}%" if turnover is not None else ""
            boards = _num(row.get("consecutive_limit_ups"))
            board_text = f" {int(boards)}板" if boards and boards >= 2 else ""
            code = _stock_code(row.get("symbol"))
            name_text = (
                f"{row.get('name')}({code})" if code else str(row.get("name"))
            )
            segments.append(
                f"{name_text}({change_text}{board_text}{amount_text}{turnover_text})"
            )
        return f"- {label}: " + "、".join(segments)

    return "\n".join([
        format_rank("turnover_leaders", "成交额前列"),
        format_rank("active_leaders", "换手率前列"),
        format_rank("limit_leaders", "连板个股(≥2板)"),
        format_rank("top_gainers", "涨幅前列"),
        format_rank("top_losers", "跌幅前列"),
    ])


_SYMBOL_RE = re.compile(r"([\u4e00-\u9fa5A-Za-z0-9*]+)\((\d{6}\.(?:SH|SZ|BJ))\)")


def _instrument_names(repo) -> dict[str, str]:
    try:
        instruments = repo.get_instruments_asset("stock")
        if (
            instruments is None
            or instruments.is_empty()
            or "name" not in instruments.columns
        ):
            return {}
        return {
            str(row["symbol"]): str(row["name"])
            for row in instruments.select(["symbol", "name"]).iter_rows(named=True)
        }
    except Exception:  # noqa: BLE001 — 名称缺失只影响展示
        return {}


def _recent_hot_names(repo, as_of_str: str, days: int = 5) -> list[tuple[str, str]]:
    """汇总最近若干个交易日成交额、换手率和连板榜个股。"""
    if repo is None:
        return []
    try:
        import polars as pl

        end = date.fromisoformat(as_of_str)
        start = end - timedelta(days=days * 2 + 10)
        frame = None
        try:
            frame = repo.get_enriched_range(
                start,
                end,
                columns=[
                    "symbol",
                    "date",
                    "amount",
                    "turnover_rate",
                    "consecutive_limit_ups",
                ],
            )
        except Exception as exc:  # noqa: BLE001 — 聚合缓存不可用时读取落盘分区
            logger.info("近期热点池区间读取失败，改用分区兜底: %s", exc)
        if (
            frame is None
            or frame.is_empty()
            or "date" not in frame.columns
            or not {"turnover_rate", "consecutive_limit_ups"}.issubset(frame.columns)
        ):
            root = repo.store.data_dir / "kline_daily_enriched"
            frames = []
            for partition in sorted(root.glob("date=*"))[-(days + 2):]:
                path = partition / "part.parquet"
                if not path.exists():
                    continue
                try:
                    frames.append(
                        pl.read_parquet(
                            path,
                            columns=[
                                "symbol",
                                "date",
                                "amount",
                                "turnover_rate",
                                "consecutive_limit_ups",
                            ],
                        )
                    )
                except Exception:  # noqa: BLE001 — 跳过损坏或不完整分区
                    continue
            if not frames:
                return []
            frame = pl.concat(frames, how="diagonal_relaxed")
        frame = frame.with_columns(pl.col("date").cast(pl.Utf8).alias("_date"))
        dates = sorted(
            {str(value) for value in frame["_date"].unique().to_list()}
        )[-days:]
        names = _instrument_names(repo)
        found: dict[str, dict] = {}
        for trade_date in dates:
            day = frame.filter(pl.col("_date") == trade_date)
            selections = (
                day.sort("amount", descending=True).head(20),
                day.sort("turnover_rate", descending=True).head(20),
                day.filter(pl.col("consecutive_limit_ups") >= 1)
                .sort("consecutive_limit_ups", descending=True)
                .head(30),
            )
            for selection in selections:
                for row in selection.iter_rows(named=True):
                    symbol = str(row["symbol"])
                    item = found.setdefault(
                        symbol,
                        {
                            "name": names.get(symbol, symbol),
                            "symbol": symbol,
                            "count": 0,
                            "max_boards": 0,
                            "amount": 0.0,
                        },
                    )
                    item["count"] += 1
                    item["max_boards"] = max(
                        item["max_boards"],
                        int(row.get("consecutive_limit_ups") or 0),
                    )
                    item["amount"] = max(
                        item["amount"], float(row.get("amount") or 0)
                    )
        ordered = sorted(
            found.values(),
            key=lambda item: (
                -item["max_boards"],
                -item["count"],
                -item["amount"],
            ),
        )
        return [(item["name"], item["symbol"]) for item in ordered]
    except Exception as exc:  # noqa: BLE001 — 近五日池是增强项
        logger.info("复盘近期热点池读取失败，降级: %s", exc)
        return []


def _build_hot_stock_pool(
    overview: dict,
    *,
    lhb_ctx: str = "",
    pressure_ctx: str = "",
    bench_ctx: str = "",
    recent_hot: list[tuple[str, str]] | None = None,
    limit: int = 30,
) -> str:
    """跨来源汇总复盘必须覆盖的热点个股。"""
    order: list[str] = []
    labels: dict[str, str] = {}

    def add(name: object, symbol: object = "", source: str = "") -> None:
        text = str(name or "").strip()
        if not text or text in {"—", "数据未显示名称", "None"}:
            return
        normalized_symbol = str(symbol or "").strip().upper()
        key = normalized_symbol or text
        if key not in labels:
            if any(
                value == text or value.startswith(f"{text}(")
                for value in labels.values()
            ):
                return
            order.append(key)
            labels[key] = (
                f"{text}({normalized_symbol})" if normalized_symbol else text
            )
        if source and source not in labels[key]:
            labels[key] += f" [{source}]"

    for overview_key, label in (
        ("turnover_leaders", "成交额榜"),
        ("active_leaders", "换手榜"),
        ("limit_leaders", "连板"),
        ("top_gainers", "涨幅榜"),
        ("top_losers", "跌幅榜"),
    ):
        for row in overview.get(overview_key) or []:
            add(row.get("name"), row.get("symbol"), label)

    for rank_key in ("concept_rank", "industry_rank"):
        rank = overview.get(rank_key) or {}
        for side in ("leading", "lagging"):
            for item in rank.get(side) or []:
                leader = item.get("leader") or {}
                add(leader.get("name"), leader.get("symbol"), "板块龙头")
                for stock in item.get("top_stocks") or []:
                    add(stock.get("name"), stock.get("symbol"), "板块子标的")

    for text, source in (
        (lhb_ctx, "龙虎榜"),
        (pressure_ctx, "压异动"),
        (bench_ctx, "盘前风向标"),
    ):
        if not text:
            continue
        for match in _SYMBOL_RE.finditer(text):
            add(match.group(1), match.group(2), source)

    if lhb_ctx:
        for line in lhb_ctx.splitlines():
            if "净卖" not in line and "机构净买" not in line:
                continue
            for part in line.split("; "):
                part = part.split(":", 1)[-1].strip()
                name = re.split(r"[（(\s]", part)[0]
                if name and name not in {"净卖出居前", "机构净买居前"}:
                    add(name, "", "龙虎榜")

    for name, symbol in recent_hot or []:
        add(name, symbol, "近5日")

    return "\n".join(f"- {labels[key]}" for key in order[:limit])


def _build_emotion_block(overview: dict) -> str:
    emo = overview.get("emotion") or {}
    radar = overview.get("radar") or []
    score = emo.get("score", 50)
    label = emo.get("label", "—")
    lines = [f"- 情绪温度: {score} ({label})"]
    if radar:
        dims = "、".join(f"{r.get('label')}{r.get('value',0)}" for r in radar)
        lines.append(f"- 六维雷达: {dims}")
    return "\n".join(lines)


def _build_user_prompt(overview: dict, news: list[dict], focus: str, lhb_context: str = "",
                       bench_context: str = "", trend_context: str = "",
                       abnormal_context: str = "", pressure_context: str = "",
                       hot_pool: str = "") -> str:
    """构建用户消息:复盘日期 + 市场数据精简切片 + 龙虎榜(可选) + 盘前风向标(可选) + 新闻 + 关注点。"""
    as_of = overview.get("as_of") or "今日"

    parts: list[str] = [
        f"复盘日期: {as_of}",
        "",
        "## 主要指数",
        _build_indices_block(overview),
        "",
        "## 盘面数据",
        _build_breadth_block(overview),
        "",
        "## 涨停/跌停个股与封单",
        _build_limit_seal_block(overview) or "(暂无涨跌停股)",
        "",
        "## 市场情绪",
        _build_emotion_block(overview),
    ]

    if trend_context:
        parts.extend([
            "",
            "## 最近一段时间的资金趋势",
            trend_context,
        ])

    parts.extend([
        "",
        "## 概念板块排名",
        _build_sector_block(overview.get("concept_rank"), "概念"),
        "",
        "## 行业板块排名",
        _build_sector_block(overview.get("industry_rank"), "行业"),
        "",
        "## 个股资金与活跃度",
        _build_leaders_block(overview),
    ])

    if hot_pool:
        parts.extend([
            "",
            "## 热点个股池（必须覆盖）",
            "以下个股为今日及近 5 日各榜单/龙虎榜/板块子标的/盘前风向标中出现过的热点，"
            "报告必须逐只提到；没有足够数据判断的写“数据不足”，不得整只漏掉。",
            hot_pool,
        ])

    # 龙虎榜资金动向 (fuyao 数据源, 摘要自带数据日期; 无数据源/失败时为空不占段)
    if lhb_context:
        parts.extend([
            "",
            "## 龙虎榜资金动向",
            lhb_context,
        ])

    if abnormal_context:
        parts.extend([
            "",
            "## 偏移异动（监管口径）",
            abnormal_context,
        ])

    if pressure_context:
        parts.extend([
            "",
            "## 压异动候选与板块低位补涨",
            pressure_context,
        ])

    # 盘前风向标 (fuyao 竞价筛选名单 + 当日实际表现对照; 失败为空不占段)
    if bench_context:
        parts.extend([
            "",
            "## 盘前风向标(竞价)",
            bench_context,
        ])

    if news:
        news_lines = []
        for i, n in enumerate(news[:20], 1):
            title = (n.get("title") or "").strip()
            snippet = (n.get("snippet") or "").strip()
            source = (n.get("source") or "").strip()
            pub = (n.get("published_date") or "").strip()
            rank = n.get("rank")
            tier = n.get("importance_tier") or ""
            rank_text = f"#{rank}·{tier}" if rank is not None else tier
            meta = " / ".join(p for p in (rank_text, source, pub) if p)
            body = str(n.get("body") or "").strip()
            body_line = (
                f"\n   正文: {body[:800]}"
                if body else "\n   正文: （无正文，仅标题）"
            )
            head = f"{i}. {title} ({meta})" if meta else f"{i}. {title}"
            news_lines.append(
                head
                + (f"\n   摘要: {snippet}" if snippet else "")
                + body_line
            )
        parts.extend([
            "",
            "## 近期市场新闻（已按重要性预排名）",
            "请优先采用政策、宏观和全市场影响较大的条目，合并同题，最多选择 8 条；不要把仅因时间最新而排名靠后的公司新闻当作重点。",
            "\n".join(news_lines),
        ])
    else:
        parts.extend([
            "",
            "## 近期市场新闻",
            "(暂无新闻数据:本功能新闻检索能力将在后续版本接入。"
            "消息催化一节请直接从量价异动给出可能的催化逻辑结论,不要编造具体消息,也不要复述本说明。)",
        ])

    from app.services.ai_provider import build_focus_instruction
    focus_instruction = build_focus_instruction(focus, report_name="大盘复盘报告")
    if focus_instruction:
        parts.extend(["", focus_instruction])

    return "\n".join(parts)


# ================================================================
# 摘要生成(供 meta 事件 / 历史报告 summary)
# ================================================================

def _recap_summary(overview: dict) -> str:
    """一句话摘要(供 meta 事件与历史列表展示)。

    指数用简称(上/深/创/科),与前端摘要条一致,避免列表里全称放不下。
    """
    indices = overview.get("indices") or []
    emo = overview.get("emotion") or {}
    lim = overview.get("limit") or {}
    amt = overview.get("amount") or {}
    total_amount = (amt.get("total") or 0) / 1e8

    idx_str = "、".join(
        f"{_INDEX_SHORT.get(i.get('name') or '', i.get('name') or '')}{(i.get('change_pct') or 0):+.2f}%"
        for i in indices[:4]
    ) or "指数缺失"
    return (
        f"{idx_str} | 情绪{emo.get('score',50)}({emo.get('label','—')}) | "
        f"涨停{lim.get('limit_up',0)} | 成交{total_amount:.0f}亿"
    )


def resolve_recap_as_of(repo, as_of: date | None) -> date | None:
    """决定复盘目标日: 未收盘 → 上一交易日; 收盘后/非交易日 → 最近可用交易日。

    显式传入 as_of 时永远尊重请求日期(历史复盘/指定日期)。
    以本地日K分区作为交易日历, 不依赖交易所探针, 离线可用。
    """
    if as_of is not None:
        return as_of
    try:
        from pathlib import Path

        from app.market_time import cn_now
        from app.services.dragon_tiger import _local_trading_days

        days = _local_trading_days(Path(repo.store.data_dir))
        if not days:
            return repo.latest_daily_date() if hasattr(repo, "latest_daily_date") else None
        latest = max(days)
        now = cn_now()
        if latest == now.date() and now.hour * 60 + now.minute < 15 * 60:
            previous = [d for d in days if d < latest]
            if previous:
                return max(previous)
        return latest
    except Exception as exc:  # noqa: BLE001 — 解析失败退回原有行为
        logger.info("复盘目标日解析失败, 沿用调用方参数: %s", exc)
        return as_of


async def _load_recap_news(repo, as_of_str: str) -> list[dict]:
    """仅最新交易日预取排名新闻，失败时按无新闻降级。"""
    try:
        latest = repo.latest_daily_date() if hasattr(repo, "latest_daily_date") else None
        if latest is None or latest.isoformat() != as_of_str:
            return []
        from app.services import news_feed

        return await asyncio.to_thread(news_feed.recap_news, repo.store.data_dir, 20)
    except Exception as exc:  # noqa: BLE001 — 新闻不可用不阻断复盘
        logger.info("复盘新闻读取失败，按无新闻降级: %s", exc)
        return []


# ================================================================
# 流式主入口
# ================================================================

async def recap_market_stream(
    repo,
    quote_service=None,
    depth_service=None,
    as_of: date | None = None,
    focus: str = "",
    news: list[dict] | None = None,
) -> AsyncIterator[str]:
    """流式大盘复盘:yield 出每个 NDJSON 事件。

    Args:
        repo: KlineRepository(必填)。
        quote_service / depth_service: 可选,数据装配依赖。
        as_of: 复盘日期,None 取最新有数据日。
        focus: 用户追加的复盘关注点。
        news: 预检索的新闻列表(P1 不传,留 None 走降级说明;P3 由 news_search 注入)。
    """
    # 1. 解析复盘目标日: 未收盘自动回退上一交易日
    as_of = resolve_recap_as_of(repo, as_of)
    overview = build_market_overview(repo, quote_service, depth_service, as_of)
    as_of_str = overview.get("as_of")

    if not as_of_str:
        yield json.dumps({
            "type": "error",
            "message": "暂无市场数据,请先在「数据」页同步日 K 与指数后再复盘",
        }, ensure_ascii=False)
        return

    emo = overview.get("emotion") or {}

    # 2. meta 事件(前端据此先渲染信号灯/看板)
    yield json.dumps({
        "type": "meta",
        "as_of": as_of_str,
        "emotion_score": emo.get("score", 50),
        "emotion_label": emo.get("label", "—"),
        "summary": _recap_summary(overview),
    }, ensure_ascii=False)

    # 3+4. 构建 prompt + 流式调用 LLM(整体 try-except,任何异常 yield error,避免前端卡死)
    got_content = False
    try:
        from app.services.ai_provider import stream_ai_text

        if news is None:
            news = await _load_recap_news(repo, as_of_str)

        # 龙虎榜摘要 (fuyao 专有): 拉取失败/未配置 → 空串, 复盘主流程不受影响
        from app.services import dragon_tiger as dragon_tiger_svc

        lhb_ctx = dragon_tiger_svc.build_recap_context(repo.store.data_dir)

        # 盘前风向标摘要 (fuyao 专有): 失败/未配置 → 空串
        from app.services import auction_benchmark as auction_benchmark_svc

        bench_ctx = auction_benchmark_svc.build_recap_context(repo.store.data_dir)
        try:
            from app.services import capital_trend as capital_trend_svc

            trend_ctx = capital_trend_svc.build_recap_context(
                repo, days=capital_trend_svc.DEFAULT_DAYS,
                end=date.fromisoformat(as_of_str),
            )
        except Exception as exc:  # noqa: BLE001
            logger.info("复盘资金趋势读取失败，按无趋势降级: %s", exc)
            trend_ctx = ""
        abnormal_ctx = ""
        try:
            latest_day = repo.latest_daily_date() if hasattr(repo, "latest_daily_date") else None
            if latest_day is not None and latest_day.isoformat() == as_of_str:
                from app.services import abnormal_moves as abnormal_svc

                abnormal_ctx = abnormal_svc.build_recap_context(repo, quote_service)
        except Exception as exc:  # noqa: BLE001
            logger.info("复盘异动摘要读取失败，按无降级: %s", exc)
        pressure_ctx = ""
        try:
            from app.services import pressure_anomaly as pressure_svc

            pressure_ctx = pressure_svc.build_recap_context(
                repo, end=date.fromisoformat(as_of_str)
            )
        except Exception as exc:  # noqa: BLE001
            logger.info("复盘压异动摘要读取失败，按无降级: %s", exc)

        hot_pool = ""
        try:
            hot_pool = _build_hot_stock_pool(
                overview,
                lhb_ctx=lhb_ctx,
                pressure_ctx=pressure_ctx,
                bench_ctx=bench_ctx,
                recent_hot=_recent_hot_names(repo, as_of_str),
            )
        except Exception as exc:  # noqa: BLE001
            logger.info("复盘热点个股池读取失败，按无降级: %s", exc)

        user_prompt = _build_user_prompt(
            overview, news or [], focus, lhb_ctx, bench_ctx, trend_ctx,
            abnormal_ctx, pressure_ctx, hot_pool,
        )
        async for delta in stream_ai_text(
            [
                {"role": "system", "content": effective_system_prompt()},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.5,
            # 不限制输出(推理模型思考 token 计入预算, 见 ai_provider.stream_ai_text)
            max_tokens=None,
            prefer_final_answer=True,
        ):
            got_content = True
            yield json.dumps({"type": "delta", "content": delta}, ensure_ascii=False)

    except Exception as e:  # noqa: BLE001
        logger.warning("AI report failed (%s)", type(e).__name__)
        yield json.dumps({"type": "error", "message": "AI 复盘失败，请核对模型、密钥及连接设置"}, ensure_ascii=False)
        return

    if not got_content:
        logger.warning("AI market recap ended with empty content for %s", as_of_str)
        yield json.dumps({"type": "error", "message": "AI 未返回正文(输出被截断), 请重试"}, ensure_ascii=False)
        return
    yield json.dumps({"type": "done"}, ensure_ascii=False)


async def recap_market_once(
    repo,
    quote_service=None,
    depth_service=None,
    as_of: date | None = None,
    focus: str = "",
    news: list[dict] | None = None,
) -> tuple[str | None, dict]:
    """非流式版本(供定时任务调用):累积全部 delta,返回 (content, meta)。

    content 为完整 Markdown 文本;失败时为 None。
    meta 含 as_of / emotion_score / emotion_label / summary(即使失败也尽量回填)。
    """
    content_parts: list[str] = []
    meta: dict = {"as_of": as_of.isoformat() if as_of else None}
    async for evt in recap_market_stream(repo, quote_service, depth_service, as_of, focus, news):
        try:
            obj = json.loads(evt)
        except Exception:  # noqa: BLE001
            continue
        t = obj.get("type")
        if t == "meta":
            meta = obj
        elif t == "delta":
            content_parts.append(obj.get("content", ""))
        elif t == "error":
            logger.warning("market recap error event: %s", obj.get("message"))
            return None, meta
    return "".join(content_parts), meta
