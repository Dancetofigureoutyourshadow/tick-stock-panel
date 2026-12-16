"""本地行业/板块词表：供 AI 把自然语言翻译成真实存在的行业或概念。

行业来自 data/ext_data/ext_hy_ths，概念来自 ext_gn_ths 的分号分隔字段。
词表只提供可用名称和代表股；AI 输出必须经过白名单校验。
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

import polars as pl

from app.services.news_rank import normalize_text, split_terms

logger = logging.getLogger(__name__)

_CACHE_TTL = 6 * 3600
_CACHE: dict[str, tuple[float, tuple, list[SectorEntry]]] = {}
_LOCK = threading.Lock()


@dataclass(frozen=True)
class SectorEntry:
    name: str
    kind: str
    parent: str | None = None
    sample_symbols: tuple[str, ...] = ()
    aliases: tuple[str, ...] = field(default_factory=tuple)

    @property
    def normalized(self) -> str:
        return normalize_text(self.name)

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "kind": self.kind,
            "parent": self.parent,
            "sample_symbols": list(self.sample_symbols),
            "aliases": list(self.aliases),
        }


def _read(path: Path) -> pl.DataFrame:
    if not path.exists():
        return pl.DataFrame()
    try:
        return pl.read_parquet(path, glob=False)
    except Exception as exc:  # noqa: BLE001
        logger.warning("新闻行业词表读取失败 %s: %s", path, exc)
        return pl.DataFrame()


def _group_samples(df: pl.DataFrame, column: str, *, split_concepts: bool) -> dict[str, list[str]]:
    if df.is_empty() or column not in df.columns:
        return {}
    result: dict[str, list[str]] = {}
    symbol_column = "symbol" if "symbol" in df.columns else "股票代码" if "股票代码" in df.columns else None
    if symbol_column is None:
        return result
    for row in df.select([symbol_column, column]).iter_rows(named=True):
        symbol = str(row.get(symbol_column) or "").strip().upper()
        raw = str(row.get(column) or "").strip()
        if not symbol or not raw:
            continue
        names = raw.split(";") if split_concepts else [raw]
        for name in names:
            name = name.strip()
            if not name or name in {"ST板块", "融资融券", "沪股通", "深股通"}:
                continue
            bucket = result.setdefault(name, [])
            if symbol not in bucket and len(bucket) < 3:
                bucket.append(symbol)
    return result


def _signature(data_dir: Path) -> tuple:
    out = []
    for name in ("ext_hy_ths", "ext_gn_ths"):
        path = data_dir / "ext_data" / name / "part.parquet"
        try:
            stat = path.stat()
            out.append((name, stat.st_mtime_ns, stat.st_size))
        except OSError:
            out.append((name, 0, 0))
    return tuple(out)


def build_sector_vocabulary(data_dir: Path, *, refresh: bool = False) -> list[SectorEntry]:
    """读取本地扩展表，构建可校验的行业/概念词表。"""
    root = Path(data_dir)
    key = str(root.resolve())
    signature = _signature(root)
    now = time.monotonic()
    with _LOCK:
        cached = _CACHE.get(key)
        if cached and not refresh and now - cached[0] < _CACHE_TTL and cached[1] == signature:
            return list(cached[2])
    industries = _group_samples(
        _read(root / "ext_data" / "ext_hy_ths" / "part.parquet"),
        "所属同花顺行业",
        split_concepts=False,
    )
    concepts = _group_samples(
        _read(root / "ext_data" / "ext_gn_ths" / "part.parquet"),
        "所属概念",
        split_concepts=True,
    )
    entries: dict[tuple[str, str], SectorEntry] = {}
    for name, symbols in industries.items():
        parent = name.split("-", 1)[0] if "-" in name else None
        aliases = tuple(dict.fromkeys([name, parent] if parent else [name]))
        entries[(normalize_text(name), "industry")] = SectorEntry(
            name=name, kind="industry", parent=parent,
            sample_symbols=tuple(symbols), aliases=aliases,
        )
    for name, symbols in concepts.items():
        key_entry = (normalize_text(name), "concept")
        if key_entry in entries:
            continue
        entries[key_entry] = SectorEntry(name=name, kind="concept", sample_symbols=tuple(symbols))
    result = sorted(entries.values(), key=lambda item: (item.kind, item.name))
    with _LOCK:
        _CACHE[key] = (now, signature, result)
    return list(result)


def prefilter_sectors(query: str, vocabulary: list[SectorEntry], *, limit: int = 40) -> list[SectorEntry]:
    """在调用 AI 前用本地匹配缩小提示词，不把全量词表塞进模型。"""
    query_terms = split_terms([query])
    if not query_terms:
        return vocabulary[:limit]
    scored: list[tuple[float, SectorEntry]] = []
    for entry in vocabulary:
        names = [entry.name, *(entry.aliases or ())]
        if entry.parent:
            names.append(entry.parent)
        score = 0.0
        for term in query_terms:
            for name in names:
                normalized = normalize_text(name)
                if not normalized:
                    continue
                if term == normalized:
                    score = max(score, 100.0)
                elif term in normalized or normalized in term:
                    score = max(score, 75.0)
                elif any(part and part in normalized for part in split_terms([entry.name.replace("-", " ")])):
                    score = max(score, 40.0)
        if score:
            scored.append((score, entry))
    scored.sort(key=lambda pair: (-pair[0], pair[1].kind, pair[1].name))
    # 没有直接匹配时仍保留少量行业/概念让 AI 做语义翻译。
    if not scored:
        industries = [entry for entry in vocabulary if entry.kind == "industry"]
        concepts = [entry for entry in vocabulary if entry.kind == "concept"]
        return (industries[: limit // 2] + concepts[: limit - limit // 2])[:limit]
    return [entry for _score, entry in scored[:limit]]


def validate_sector_names(names: list[str], vocabulary: list[SectorEntry]) -> list[SectorEntry]:
    """AI 输出只接受词表真实名称；返回合法条目，不猜测不存在的行业。"""
    lookup = {entry.normalized: entry for entry in vocabulary}
    result: list[SectorEntry] = []
    for name in names:
        entry = lookup.get(normalize_text(name))
        if entry is not None and entry not in result:
            result.append(entry)
    return result


def clear_sector_cache() -> None:
    with _LOCK:
        _CACHE.clear()


__all__ = [
    "SectorEntry", "build_sector_vocabulary", "clear_sector_cache",
    "prefilter_sectors", "validate_sector_names",
]
