from __future__ import annotations

import polars as pl

from app.services import news_sectors


def _fixture(tmp_path):
    root = tmp_path / "data"
    hy = root / "ext_data" / "ext_hy_ths"
    gn = root / "ext_data" / "ext_gn_ths"
    hy.mkdir(parents=True)
    gn.mkdir(parents=True)
    pl.DataFrame({
        "symbol": ["688981.SH", "002371.SZ", "600519.SH"],
        "所属同花顺行业": ["半导体-集成电路制造", "半导体-半导体设备", "白酒"],
    }).write_parquet(hy / "part.parquet")
    pl.DataFrame({
        "symbol": ["688981.SH", "002371.SZ", "600519.SH"],
        "所属概念": ["芯片概念;中芯国际概念", "半导体设备;国产替代", "白酒;融资融券"],
    }).write_parquet(gn / "part.parquet")
    news_sectors.clear_sector_cache()
    return root


def test_vocabulary_reads_industry_hierarchy_and_split_concepts(tmp_path):
    vocab = news_sectors.build_sector_vocabulary(_fixture(tmp_path))
    names = {entry.name for entry in vocab}
    assert "半导体-集成电路制造" in names
    assert "半导体-半导体设备" in names
    assert "芯片概念" in names
    assert "半导体设备" in names
    entry = next(item for item in vocab if item.name == "半导体-半导体设备")
    assert entry.parent == "半导体"
    assert entry.sample_symbols == ("002371.SZ",)


def test_prefilter_and_whitelist_reject_hallucinated_names(tmp_path):
    vocab = news_sectors.build_sector_vocabulary(_fixture(tmp_path))
    candidates = news_sectors.prefilter_sectors("半导体设备", vocab)
    assert any(item.name == "半导体-半导体设备" for item in candidates)
    valid = news_sectors.validate_sector_names(["半导体-半导体设备", "AI编造行业"], candidates)
    assert [item.name for item in valid] == ["半导体-半导体设备"]


def test_vocabulary_cache_is_refreshed_for_new_data_dir(tmp_path):
    root = _fixture(tmp_path)
    first = news_sectors.build_sector_vocabulary(root)
    assert first
    other = tmp_path / "other"
    other.mkdir()
    assert news_sectors.build_sector_vocabulary(other) == []
