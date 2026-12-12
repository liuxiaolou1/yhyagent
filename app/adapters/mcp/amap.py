"""高德地图（Amap）MCP 适配封装。

官方 Streamable HTTP 接入地址：
    https://mcp.amap.com/mcp?key=<高德开放平台 Web 服务 Key>

支持两种 .env 配置方式（二选一即可）：
1. AMAP_API_KEY=你的高德Web服务Key（推荐，自动拼接官方 Streamable HTTP 端点）
2. AMAP_MCP_URL=https://mcp.amap.com/mcp?key=...（支持自定义中转地址）
"""

from __future__ import annotations

from urllib.parse import urlencode

import httpx

from app.config import Settings
from app.domain import ToolRiskLevel

from .client import StreamableHttpMcpProvider

AMAP_OFFICIAL_MCP_BASE = "https://mcp.amap.com/mcp"


def resolve_amap_mcp_url(settings: Settings) -> str:
    """根据 Settings 解析高德地图 MCP Streamable HTTP 端点。"""
    explicit = settings.tools.amap_mcp_url.strip()
    if explicit:
        return explicit
    api_key = settings.tools.amap_api_key.strip()
    if api_key and api_key != "your_amap_api_key_here":
        return f"{AMAP_OFFICIAL_MCP_BASE}?{urlencode({'key': api_key})}"
    return ""


def resolve_amap_eager_tools(settings: Settings) -> list[str] | None:
    """解析高德地图 MCP 常驻工具列表：默认仅 `maps_weather` 常驻，设为 `*` 时全部常驻。"""
    raw = settings.tools.amap_eager_tools.strip()
    if not raw:
        return []
    parts = [item.strip() for item in raw.split(",") if item.strip()]
    if "*" in parts:
        return None
    return parts


def build_amap_mcp_provider(
    settings: Settings,
    *,
    enabled: bool = True,
    http_client: httpx.AsyncClient | None = None,
) -> StreamableHttpMcpProvider:
    """构建高德地图 MCP 提供器（默认仅 maps_weather 常驻，其余工具按需懒加载；全部为只读 SAFE 级）。"""
    endpoint_url = resolve_amap_mcp_url(settings)
    return StreamableHttpMcpProvider(
        server_name="amap",
        display_name="高德地图 MCP",
        endpoint_url=endpoint_url,
        timeout=settings.tools.mcp_timeout,
        default_risk_level=ToolRiskLevel.SAFE,
        eager_tools=resolve_amap_eager_tools(settings),
        enabled=enabled,
        http_client=http_client,
    )


def build_default_mcp_providers(
    settings: Settings,
    *,
    offline: bool = False,
) -> list[StreamableHttpMcpProvider]:
    """按配置组装全部默认 MCP 提供器（离线模式下不发起外部 MCP 请求）。"""
    return [build_amap_mcp_provider(settings, enabled=not offline)]
