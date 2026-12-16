"""baostock 插件契约测试：可用性、代码转换、估值字段、失败隔离。"""
from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path


def load_plugin():
    root = Path(__file__).resolve().parents[1]
    namespace = "_baostock_source_tests"
    package = types.ModuleType(namespace)
    package.__path__ = [str(root)]
    sys.modules[namespace] = package
    for name in ("client", "provider"):
        spec = importlib.util.spec_from_file_location(f"{namespace}.{name}", root / f"{name}.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
    return sys.modules[f"{namespace}.provider"], sys.modules[f"{namespace}.client"]


def test_availability():
    provider, _ = load_plugin()
    ok, msg = provider.availability()
    assert isinstance(ok, bool)
    assert isinstance(msg, str) and msg


def test_symbol_conversion():
    provider, _ = load_plugin()
    assert provider._to_bs("600519.SH") == "sh.600519"
    assert provider._to_bs("000001.SZ") == "sz.000001"
    assert provider._to_internal("sh.600519") == "600519.SH"


def test_float_normalization():
    provider, _ = load_plugin()
    assert provider._f("8.49") == 8.49
    assert provider._f("") is None
    assert provider._f(None) is None
    assert provider._f("abc") is None


def test_fetch_valuations_shape():
    """真实试拉一只股票 2005 年估值（依赖网络，失败时跳过而非伪造）。"""
    provider, _ = load_plugin()
    ok, _msg = provider.availability()
    if not ok:
        return
    try:
        df = provider.Provider().fetch_valuations(["000001.SZ"], "2005-01-01", "2005-01-10")
    except Exception:
        return
    if df.is_empty():
        return
    assert {"symbol", "date", "pe_ttm", "pb_mrq", "pcf_ncf_ttm"} <= set(df.columns)
    assert df["symbol"][0] == "000001.SZ"
    assert df["date"][0].startswith("2005-01")


def test_unsupported_table():
    provider, _ = load_plugin()
    try:
        provider.Provider().get_financials("unknown", ["000001.SZ"])
    except ValueError:
        return
    raise AssertionError("should reject unknown table")


def test_test_dataset_bad_symbols():
    provider, _ = load_plugin()
    r = provider.Provider().test_dataset("financial", ["a", "b", "c", "d", "e"])
    assert "error" in r
