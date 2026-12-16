"""ELTDX 1-minute K-line client wrapper.

The vendor package is imported lazily so this plugin can be imported and its
availability checked without the optional native dependency installed.
"""
from __future__ import annotations

import re

_SYMBOL_RE = re.compile(r"^(?P<code>\d{6})\.(?P<exchange>SH|SZ|BJ)$")
_PREFIX = {"SH": "sh", "SZ": "sz", "BJ": "bj"}


def normalize_symbol(symbol: str) -> str:
    """Convert internal ``000001.SZ`` to the vendor's ``sz000001`` form."""
    if not isinstance(symbol, str):
        raise TypeError("symbol must be a string")
    match = _SYMBOL_RE.fullmatch(symbol.strip().upper())
    if match is None:
        raise ValueError(f"unsupported symbol: {symbol!r}")
    return _PREFIX[match.group("exchange")] + match.group("code")


class EltdxMinuteClient:
    """Small adapter around eltdx.TdxClient for one-minute bars."""

    def __init__(self, *, timeout: float = 10.0, pool_size: int = 8) -> None:
        from eltdx import TdxClient

        self._client = TdxClient(
            timeout=timeout,
            pool_size=pool_size,
            connections_per_server=pool_size,
        )

    def minute_page(self, symbol: str, *, start: int = 0, count: int = 800):
        """Return one raw KlineSeries page (oldest-first inside the page)."""
        return self._client.bars.get(
            normalize_symbol(symbol),
            period="1m",
            start=start,
            count=count,
        )

    def close(self) -> None:
        client, self._client = getattr(self, "_client", None), None
        if client is not None:
            client.close()


__all__ = ["EltdxMinuteClient", "normalize_symbol"]
