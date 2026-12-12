"""MCP Server 配置模型、本地配置加载与 Google Chrome DevTools MCP 最佳实践预设。

默认配置文件路径：`.data/<user_id>/mcp_servers.json`（文件不存在时静默返回空列表）。
支持：
- 多 MCP Server 配置（stdio / streamable_http）
- 工具白名单（allowed_tools）与黑名单（blocked_tools），支持精确名称和通配符
- 默认风险等级与按工具名/通配符细粒度覆盖（safe / moderate / dangerous）
- 单次工具返回字符上限（max_output_chars，默认 8000）防止网页快照撑爆上下文
"""

from __future__ import annotations

import fnmatch
import json
import logging
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, field_validator

from app.domain import ToolRiskLevel

logger = logging.getLogger(__name__)

# Google 官方 chrome-devtools-mcp 最佳实践白名单（从 33 个远端工具收敛至核心 11 个，显著降低 Token 占用）
CHROME_DEVTOOLS_ALLOWED_TOOLS: tuple[str, ...] = (
    "list_pages",
    "select_page",
    "new_page",
    "navigate_page",
    "take_snapshot",
    "take_screenshot",
    "click",
    "fill",
    "list_console_messages",
    "list_network_requests",
    "close_page",
)

# Google 官方 chrome-devtools-mcp 三档风险分级映射
CHROME_DEVTOOLS_RISK_OVERRIDES: dict[str, ToolRiskLevel] = {
    # 只读观测类 -> SAFE
    "list_pages": ToolRiskLevel.SAFE,
    "select_page": ToolRiskLevel.SAFE,
    "navigate_page": ToolRiskLevel.SAFE,
    "take_snapshot": ToolRiskLevel.SAFE,
    "take_screenshot": ToolRiskLevel.SAFE,
    "list_console_messages": ToolRiskLevel.SAFE,
    "list_network_requests": ToolRiskLevel.SAFE,
    "get_network_request": ToolRiskLevel.SAFE,
    "get_console_message": ToolRiskLevel.SAFE,
    # 交互操作类 -> MODERATE
    "new_page": ToolRiskLevel.MODERATE,
    "close_page": ToolRiskLevel.MODERATE,
    "click": ToolRiskLevel.MODERATE,
    "fill": ToolRiskLevel.MODERATE,
    "press_key": ToolRiskLevel.MODERATE,
    "hover": ToolRiskLevel.MODERATE,
    "wait_for": ToolRiskLevel.MODERATE,
    # 高危执行/上传/弹窗类 -> DANGEROUS（进入 PolicyToolReviewer 拦截/人工审批，且 /btw 侧边追问物理禁用）
    "evaluate_script": ToolRiskLevel.DANGEROUS,
    "upload_file": ToolRiskLevel.DANGEROUS,
    "handle_dialog": ToolRiskLevel.DANGEROUS,
}


def _coerce_risk_level(value: Any) -> ToolRiskLevel:
    if isinstance(value, ToolRiskLevel):
        return value
    if isinstance(value, str):
        return ToolRiskLevel(value.strip().lower())
    raise ValueError(f"无效的 ToolRiskLevel: {value!r}")


class McpServerConfig(BaseModel):
    """单个标准 MCP Server 的连接、过滤、风控与输出截断配置。"""

    name: str = Field(..., min_length=1, description="MCP Server 唯一标识（如 chrome_devtools）")
    enabled: bool = Field(default=True, description="是否启用该 MCP Server")
    transport: Literal["stdio", "streamable_http"] = Field(
        default="stdio",
        description="传输协议：stdio（本地子进程）或 streamable_http（远端 HTTP/SSE）",
    )

    # stdio 连接参数
    command: str = Field(default="", description="stdio 启动命令（如 npx / uvx / python）")
    args: list[str] = Field(default_factory=list, description="stdio 命令参数列表")
    env: dict[str, str] = Field(default_factory=dict, description="stdio 附加环境变量（不对外暴露）")

    # streamable_http 连接参数
    url: str = Field(default="", description="streamable_http 端点 URL")
    headers: dict[str, str] = Field(default_factory=dict, description="附加 HTTP 请求头（不对外暴露）")

    # 工具白名单/黑名单、常驻/懒加载分层、风险分级与返回截断上限
    allowed_tools: list[str] = Field(
        default_factory=list,
        description="工具白名单（非空时仅注册匹配的工具，支持精确名称与通配符）",
    )
    blocked_tools: list[str] = Field(
        default_factory=list,
        description="工具黑名单（优先级高于白名单，支持精确名称与通配符）",
    )
    eager_tools: list[str] = Field(
        default_factory=list,
        description="常驻工具列表（支持精确名称与通配符）；为空时全部常驻，非空时仅匹配项常驻，其余自动标记 lazy=True",
    )
    default_risk_level: ToolRiskLevel = Field(
        default=ToolRiskLevel.MODERATE,
        description="未在 tool_risk_overrides 中显式指定时的默认风险等级",
    )
    tool_risk_overrides: dict[str, ToolRiskLevel] = Field(
        default_factory=dict,
        description="按工具名或通配符覆盖风险等级（safe / moderate / dangerous）",
    )
    max_output_chars: int = Field(
        default=8000,
        ge=100,
        description="单次工具调用返回文本的最大字符数，防止网页快照撑爆上下文",
    )
    startup_timeout: float = Field(
        default=30.0,
        gt=0,
        description="连接与初始化超时秒数",
    )
    admin_only: bool = Field(
        default=False,
        description="是否仅管理员可用（如共享本机浏览器进程的有状态 MCP Server）",
    )

    @field_validator("name")
    @classmethod
    def _strip_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("MCP Server name 不能为空")
        return cleaned

    @field_validator("default_risk_level", mode="before")
    @classmethod
    def _validate_default_risk(cls, value: Any) -> ToolRiskLevel:
        return _coerce_risk_level(value)

    @field_validator("tool_risk_overrides", mode="before")
    @classmethod
    def _validate_risk_overrides(cls, value: Any) -> dict[str, ToolRiskLevel]:
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise ValueError("tool_risk_overrides 必须是对象映射")
        return {str(k).strip(): _coerce_risk_level(v) for k, v in value.items() if str(k).strip()}

    @staticmethod
    def _matches_any(tool_name: str, patterns: list[str]) -> bool:
        for pattern in patterns:
            pat = pattern.strip()
            if not pat:
                continue
            if tool_name == pat or fnmatch.fnmatchcase(tool_name, pat):
                return True
        return False

    def is_tool_allowed(self, remote_tool_name: str) -> bool:
        """按黑名单优先、白名单限定的规则判断工具是否允许注册。"""
        if self.blocked_tools and self._matches_any(remote_tool_name, self.blocked_tools):
            return False
        if self.allowed_tools:
            return self._matches_any(remote_tool_name, self.allowed_tools)
        return True

    def is_tool_lazy(self, remote_tool_name: str) -> bool:
        """判断通过白名单的工具是否应标记为按需懒加载：eager_tools 为空或含 * 时全部常驻。"""
        if not self.eager_tools or "*" in self.eager_tools:
            return False
        return not self._matches_any(remote_tool_name, self.eager_tools)

    def resolve_risk_level(self, remote_tool_name: str) -> ToolRiskLevel:
        """解析指定远端工具的风险等级：精确匹配 > 通配符匹配 > 默认风险等级。"""
        if remote_tool_name in self.tool_risk_overrides:
            return self.tool_risk_overrides[remote_tool_name]
        for pattern, risk in self.tool_risk_overrides.items():
            if any(ch in pattern for ch in ("*", "?", "[")) and fnmatch.fnmatchcase(remote_tool_name, pattern):
                return risk
        return self.default_risk_level

    def masked_endpoint(self) -> str:
        """返回完全脱敏的连接端点描述（绝不暴露 env、headers 或 URL query 密钥）。"""
        if self.transport == "stdio":
            cmd = Path(self.command).name if self.command.strip() else ""
            return f"stdio://{cmd}" if cmd else "stdio://"
        raw_url = self.url.strip()
        if not raw_url:
            return ""
        parsed = urlsplit(raw_url)
        if not parsed.scheme or not parsed.netloc:
            return "streamable_http://configured"
        return f"{parsed.scheme}://{parsed.netloc}{parsed.path}"

    def secret_values(self) -> list[str]:
        """收集当前配置中的敏感字符串，用于脱敏错误日志。"""
        secrets: list[str] = []
        for value in self.env.values():
            if value and len(value) >= 4:
                secrets.append(value)
        for value in self.headers.values():
            if value and len(value) >= 4:
                secrets.append(value)
        parsed = urlsplit(self.url.strip())
        if parsed.query:
            secrets.append(parsed.query)
        return secrets


def default_mcp_config_path(
    base_dir: Path | str = Path(".data"),
    user_id: str = "default",
) -> Path:
    """返回指定用户的本地 MCP 配置文件路径：`.data/<user_id>/mcp_servers.json`。"""
    safe_user = (user_id or "default").strip() or "default"
    return Path(base_dir) / safe_user / "mcp_servers.json"


def load_mcp_server_configs(
    *,
    base_dir: Path | str = Path(".data"),
    user_id: str = "default",
    config_path: Path | str | None = None,
) -> list[McpServerConfig]:
    """从本地 JSON 加载 MCP Server 配置；文件不存在时静默返回空列表，单条错误时降级跳过。"""
    target = Path(config_path) if config_path is not None else default_mcp_config_path(base_dir, user_id)
    if not target.exists():
        return []

    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        logger.warning("[MCP] 读取配置文件失败（已跳过）%s: %s", target, exc)
        return []

    raw_items: list[dict[str, Any]] = []
    if isinstance(raw, list):
        raw_items = [item for item in raw if isinstance(item, dict)]
    elif isinstance(raw, dict):
        if isinstance(raw.get("servers"), list):
            raw_items = [item for item in raw["servers"] if isinstance(item, dict)]
        elif isinstance(raw.get("mcpServers"), dict):
            for name, entry in raw["mcpServers"].items():
                if isinstance(entry, dict):
                    merged = dict(entry)
                    merged.setdefault("name", str(name))
                    raw_items.append(merged)
    else:
        logger.warning("[MCP] 配置文件根节点格式不支持（期望对象或数组）: %s", target)
        return []

    configs: list[McpServerConfig] = []
    seen_names: set[str] = set()
    for idx, item in enumerate(raw_items):
        try:
            cfg = McpServerConfig.model_validate(item)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[MCP] 跳过无效配置项 #%d (%s): %s", idx + 1, target, exc)
            continue
        if cfg.name in seen_names:
            logger.warning("[MCP] 存在重复的 MCP Server 名称 `%s`，已保留首个配置", cfg.name)
            continue
        seen_names.add(cfg.name)
        configs.append(cfg)
    return configs


def build_chrome_devtools_mcp_config(
    *,
    enabled: bool = True,
    headless: bool = False,
    auto_connect: bool = False,
    allowed_tools: list[str] | None = None,
    blocked_tools: list[str] | None = None,
    max_output_chars: int = 8000,
    admin_only: bool = True,
) -> McpServerConfig:
    """构建 Google 官方 `chrome-devtools-mcp` 的最佳实践预设配置（默认有头且标记 admin_only 防止多用户共享浏览器串 Cookie）。"""
    args = ["-y", "chrome-devtools-mcp@latest"]
    if auto_connect:
        args.append("--autoConnect")
    elif headless:
        args.append("--headless")
    return McpServerConfig(
        name="chrome_devtools",
        enabled=enabled,
        transport="stdio",
        command="npx",
        args=args,
        allowed_tools=list(CHROME_DEVTOOLS_ALLOWED_TOOLS) if allowed_tools is None else list(allowed_tools),
        blocked_tools=list(blocked_tools or []),
        default_risk_level=ToolRiskLevel.MODERATE,
        tool_risk_overrides=dict(CHROME_DEVTOOLS_RISK_OVERRIDES),
        max_output_chars=max_output_chars,
        admin_only=admin_only,
    )


def build_chrome_devtools_mcp_example_payload(
    *,
    headless: bool = False,
    auto_connect: bool = False,
) -> dict[str, Any]:
    """生成可直接写入 `.data/<user_id>/mcp_servers.json` 的 Chrome DevTools MCP 示例配置字典。"""
    cfg = build_chrome_devtools_mcp_config(
        enabled=True,
        headless=headless,
        auto_connect=auto_connect,
    )
    return {
        "servers": [
            {
                "name": cfg.name,
                "enabled": cfg.enabled,
                "transport": cfg.transport,
                "command": cfg.command,
                "args": cfg.args,
                "allowed_tools": cfg.allowed_tools,
                "blocked_tools": cfg.blocked_tools,
                "default_risk_level": cfg.default_risk_level.value,
                "tool_risk_overrides": {k: v.value for k, v in cfg.tool_risk_overrides.items()},
                "max_output_chars": cfg.max_output_chars,
                "admin_only": cfg.admin_only,
            }
        ]
    }
