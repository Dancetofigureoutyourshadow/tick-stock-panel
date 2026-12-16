"""HTTP client for the Tick Stock Panel Open API (Bearer token + scopes).

Only documented Tier A endpoints are used; no backend module is imported and no
database/parquet file is read here.
"""

from __future__ import annotations

from typing import Any

import httpx


class PanelError(RuntimeError):
    """Panel request failed in a way the caller must surface to the user."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def _detail(payload: Any) -> str:
    if isinstance(payload, dict):
        detail = payload.get("detail") or payload.get("message") or payload.get("error")
        if detail:
            return str(detail)
    return ""


class PanelClient:
    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        timeout: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._token = token.strip()
        headers = {"Accept": "application/json"}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        # trust_env=False：面板在本机/内网直连；且 httpx 0.28 会被 NO_PROXY 里的裸 IPv6 条目击穿。
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            headers=headers,
            timeout=timeout,
            transport=transport,
            trust_env=False,
        )
        self._timeout = timeout

    async def close(self) -> None:
        await self._client.aclose()

    async def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        try:
            resp = await self._client.request(method, path, **kwargs)
        except httpx.TimeoutException as exc:
            raise PanelError(
                f"面板接口超时（{self._timeout:g}s）：{path}。请确认面板后端在线且数据请求不过载。"
            ) from exc
        except httpx.HTTPError as exc:
            raise PanelError(f"无法连接面板 {self.base_url}：{exc}") from exc

        if resp.status_code == 401:
            raise PanelError(
                "面板 Token 缺失或无效（401）。请在 kit-service/.env 配置 PANEL_TOKEN，"
                "并确认 Token 未被吊销。",
                status=401,
            )
        if resp.status_code == 403:
            raise PanelError(
                "面板 Token 缺少所需 scope（403）。请为 Token 勾选 read:market；"
                "如需写回预测，再勾选 write:ext。",
                status=403,
            )
        if resp.status_code == 429:
            raise PanelError("面板接口限流（429），请稍后重试。", status=429)
        if resp.status_code >= 400:
            try:
                payload = resp.json()
            except ValueError:
                payload = {}
            detail = _detail(payload) or resp.text[:300]
            raise PanelError(f"面板接口返回 HTTP {resp.status_code}：{detail}", status=resp.status_code)

        try:
            return resp.json()
        except ValueError as exc:
            raise PanelError(f"面板接口返回了非 JSON 响应：{path}") from exc

    async def search(self, q: str, *, limit: int = 20) -> list[dict[str, Any]]:
        payload = await self._request(
            "GET", "/api/kline/instruments/search", params={"q": q}
        )
        results = payload.get("results") if isinstance(payload, dict) else None
        return list(results or [])[:limit]

    async def market_snapshot(self) -> list[dict[str, Any]]:
        """全市场当日快照（含全部股票 symbol），用于补全 instruments 维表缺失的标的。"""
        payload = await self._request("GET", "/api/screener/market-snapshot")
        rows = payload.get("rows") if isinstance(payload, dict) else None
        return list(rows or [])

    async def daily(
        self, symbol: str, *, start_date: str, end_date: str
    ) -> list[dict[str, Any]]:
        payload = await self._request(
            "GET",
            "/api/kline/daily",
            params={"symbol": symbol, "start_date": start_date, "end_date": end_date},
        )
        rows = payload.get("rows") if isinstance(payload, dict) else None
        return list(rows or [])

    async def minute_range(self, symbol: str, *, days: int) -> dict[str, Any]:
        payload = await self._request(
            "GET", "/api/kline/minute-range", params={"symbol": symbol, "days": days}
        )
        if not isinstance(payload, dict):
            raise PanelError("面板分钟接口返回格式异常。")
        return payload

    async def index_daily(
        self, symbol: str, *, start_date: str, end_date: str
    ) -> list[dict[str, Any]]:
        payload = await self._request(
            "GET",
            "/api/index/daily",
            params={"symbol": symbol, "start_date": start_date, "end_date": end_date},
        )
        rows = payload.get("rows") if isinstance(payload, dict) else None
        return list(rows or [])

    async def ingest(self, table: str, *, date: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
        payload = await self._request(
            "POST",
            f"/api/ext-data/{table}/ingest",
            json={"date": date, "rows": rows},
        )
        return payload if isinstance(payload, dict) else {}
