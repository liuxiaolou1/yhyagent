"""MCP 适配层：官方 SDK 标准 MCP 客户端（stdio / streamable_http）与高德地图 MCP 接入。"""

from .adapter import (
    McpToolAdapter,
    format_call_tool_result,
    make_mcp_tool_name,
    normalize_mcp_input_schema,
    truncate_output,
)
from .amap import (
    AMAP_OFFICIAL_MCP_BASE,
    build_amap_mcp_provider,
    build_default_mcp_providers,
    resolve_amap_eager_tools,
    resolve_amap_mcp_url,
)
from .client import McpRemoteTool, McpToolDefinition, StreamableHttpMcpClient, StreamableHttpMcpProvider
from .config import (
    CHROME_DEVTOOLS_ALLOWED_TOOLS,
    CHROME_DEVTOOLS_RISK_OVERRIDES,
    McpServerConfig,
    build_chrome_devtools_mcp_config,
    build_chrome_devtools_mcp_example_payload,
    default_mcp_config_path,
    load_mcp_server_configs,
)
from .manager import McpClientManager, McpServerStatus, McpToolSummary

__all__ = [
    # 标准 MCP SDK 适配器与生命周期管理
    "McpServerConfig",
    "McpToolAdapter",
    "McpClientManager",
    "McpServerStatus",
    "McpToolSummary",
    "CHROME_DEVTOOLS_ALLOWED_TOOLS",
    "CHROME_DEVTOOLS_RISK_OVERRIDES",
    "build_chrome_devtools_mcp_config",
    "build_chrome_devtools_mcp_example_payload",
    "default_mcp_config_path",
    "load_mcp_server_configs",
    "make_mcp_tool_name",
    "normalize_mcp_input_schema",
    "format_call_tool_result",
    "truncate_output",
    # 轻量级 Streamable HTTP 客户端与高德地图预设
    "AMAP_OFFICIAL_MCP_BASE",
    "McpToolDefinition",
    "StreamableHttpMcpClient",
    "McpRemoteTool",
    "StreamableHttpMcpProvider",
    "resolve_amap_mcp_url",
    "resolve_amap_eager_tools",
    "build_amap_mcp_provider",
    "build_default_mcp_providers",
]
