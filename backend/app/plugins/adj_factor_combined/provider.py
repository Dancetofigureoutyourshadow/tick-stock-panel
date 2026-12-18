"""Combined stock and ETF adjustment-factor provider."""
from __future__ import annotations

from types import SimpleNamespace

from app.plugins.eltdx_etf import provider as eltdx_provider
from app.plugins.fuyao import provider as fuyao_provider

NAME = "adj_factor_combined"
DISPLAY_NAME = "扶摇 + 通达信 ETF 权息"


def availability() -> tuple[bool, str]:
    checks = (
        ("扶摇", fuyao_provider.availability),
        ("通达信 ETF 权息", eltdx_provider.availability),
    )
    unavailable: list[str] = []
    for label, check in checks:
        try:
            ok, reason = check()
        except Exception as exc:  # noqa: BLE001
            unavailable.append(f"{label}不可用：可用性检测失败（{exc}）")
            continue
        if not ok:
            unavailable.append(f"{label}不可用：{reason or '原因未知'}")
    if unavailable:
        return False, "；".join(unavailable)
    return True, "ok"


class Provider:
    name = NAME
    builtin = True
    confirmed_empty_assets = frozenset({"etf"})
    config = SimpleNamespace(
        name=NAME,
        display_name=DISPLAY_NAME,
        datasets={"adj_factor": None},
        path=None,
        builtin=True,
    )

    def __init__(self) -> None:
        self._stock_provider = fuyao_provider.FuyaoProvider()
        self._etf_provider = eltdx_provider.Provider()

    @staticmethod
    def availability() -> tuple[bool, str]:
        return availability()

    def get_adj_factors(
        self,
        symbols,
        start_time,
        end_time,
        asset_type="stock",
        on_chunk_done=None,
    ):
        delegate = self._etf_provider if asset_type == "etf" else self._stock_provider
        return delegate.get_adj_factors(
            symbols,
            start_time,
            end_time,
            asset_type=asset_type,
            on_chunk_done=on_chunk_done,
        )

    def close(self) -> None:
        try:
            self._stock_provider.close()
        finally:
            self._etf_provider.close()
