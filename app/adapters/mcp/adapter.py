"""基于官方 Python MCP SDK Session 的领域层 Tool 适配器：`McpToolAdapter`。

职责：
1. 继承领域层 `Tool`，固定声明 `is_mcp = True`，工具名统一为 `mcp_<server_name>__<tool_name>`，
   天然满足 `AgentService` 的 `CustomizationCategory.MCP_TOOLS` 识别且避免与内置工具或其他 MCP 冲突；
2. 将 MCP `list_tools()` 返回的 `inputSchema` 转换为 `ToolSpec`，并注入配置化的 `ToolRiskLevel`；
3. `execute()` 调用 MCP `session.call_tool()`，将文本 / JSON / 图片占位统一转为字符串，
   超出 `max_output_chars` 时安全截断，发生异常时返回可读错误而不崩溃主循环。
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from app.domain import Tool, ToolRiskLevel, ToolSpec

logger = logging.getLogger(__name__)

_SAFE_NAME_RE = re.compile(r"[^a-zA-Z0-9_-]+")


def make_mcp_tool_name(server_name: str, remote_tool_name: str) -> str:
    """生成标准 MCP 命名空间工具名：`mcp_<server_name>__<tool_name>`。"""
    clean_server = _SAFE_NAME_RE.sub("_", server_name.strip().lower()).strip("_") or "server"
    clean_tool = _SAFE_NAME_RE.sub("_", remote_tool_name.strip()).strip("_") or "tool"
    return f"mcp_{clean_server}__{clean_tool}"


def normalize_mcp_input_schema(raw_schema: Any) -> dict[str, Any]:
    """将 MCP 工具的 inputSchema 规范化为合法的 JSON Schema object。"""
    if not isinstance(raw_schema, dict):
        return {"type": "object", "properties": {}, "required": []}
    schema = dict(raw_schema)
    schema.setdefault("type", "object")
    if schema.get("type") == "object":
        if not isinstance(schema.get("properties"), dict):
            schema["properties"] = {}
        if "required" in schema and not isinstance(schema["required"], list):
            schema["required"] = []
    return schema


def _read_attr_or_key(obj: Any, *names: str, default: Any = None) -> Any:
    for name in names:
        if isinstance(obj, dict) and name in obj:
            return obj[name]
        if hasattr(obj, name):
            return getattr(obj, name)
    return default


def _format_content_block(block: Any) -> str:
    """将单条 MCP ContentBlock（文本 / 图片 / 音频 / 资源 / JSON）规范化为紧凑字符串。"""
    if block is None:
        return ""
    if isinstance(block, str):
        return block

    btype = str(_read_attr_or_key(block, "type", default="") or "").lower()
    if btype == "text":
        text = _read_attr_or_key(block, "text", default="")
        return str(text) if text is not None else ""

    if btype == "image":
        mime = str(_read_attr_or_key(block, "mimeType", "mime_type", default="image/png") or "image/png")
        data = _read_attr_or_key(block, "data", default="")
        size_hint = f", {len(data)} chars base64" if isinstance(data, str) and data else ""
        return f"[image: {mime}{size_hint}]"

    if btype == "audio":
        mime = str(_read_attr_or_key(block, "mimeType", "mime_type", default="audio/unknown") or "audio/unknown")
        data = _read_attr_or_key(block, "data", default="")
        size_hint = f", {len(data)} chars base64" if isinstance(data, str) and data else ""
        return f"[audio: {mime}{size_hint}]"

    if btype == "resource":
        resource = _read_attr_or_key(block, "resource", default=None)
        if resource is not None:
            res_text = _read_attr_or_key(resource, "text", default=None)
            if isinstance(res_text, str) and res_text:
                return res_text
            uri = _read_attr_or_key(resource, "uri", default="unknown")
            mime = _read_attr_or_key(resource, "mimeType", "mime_type", default="")
            mime_part = f" ({mime})" if mime else ""
            return f"[resource: {uri}{mime_part}]"

    if btype == "resource_link":
        uri = _read_attr_or_key(block, "uri", default="unknown")
        name = _read_attr_or_key(block, "name", default="")
        return f"[resource_link: {name or uri} -> {uri}]"

    # 兜底：Pydantic 模型或普通 dict 转为 JSON
    if hasattr(block, "model_dump"):
        return json.dumps(block.model_dump(mode="json"), ensure_ascii=False)
    if isinstance(block, dict):
        return json.dumps(block, ensure_ascii=False)
    return str(block)


def format_call_tool_result(result: Any) -> tuple[str, bool]:
    """将 MCP `call_tool()` 返回值格式化为 `(text, is_error)`。"""
    if result is None:
        return "", False
    if isinstance(result, str):
        return result, False

    is_error = bool(_read_attr_or_key(result, "isError", "is_error", default=False))
    content_blocks = _read_attr_or_key(result, "content", default=None)

    parts: list[str] = []
    if isinstance(content_blocks, (list, tuple)):
        for block in content_blocks:
            rendered = _format_content_block(block).strip()
            if rendered:
                parts.append(rendered)

    structured = _read_attr_or_key(result, "structuredContent", "structured_content", default=None)
    if not parts and structured is not None:
        parts.append(json.dumps(structured, ensure_ascii=False))

    if parts:
        return "\n".join(parts), is_error

    if hasattr(result, "model_dump"):
        return json.dumps(result.model_dump(mode="json"), ensure_ascii=False), is_error
    if isinstance(result, dict):
        return json.dumps(result, ensure_ascii=False), is_error
    return str(result), is_error


def truncate_output(text: str, max_output_chars: int) -> str:
    """超出字符上限时截断并附上清晰截断提示，防止网页 DOM 快照撑爆上下文。"""
    if max_output_chars <= 0 or len(text) <= max_output_chars:
        return text
    original_len = len(text)
    head = text[:max_output_chars]
    return f"{head}\n\n...[输出已截断：原始长度 {original_len} 字符，上限 {max_output_chars} 字符]"


class McpToolAdapter(Tool):
    """将单个标准 MCP Server 工具适配为 MyAgent 领域层 `Tool`。"""

    is_mcp: bool = True

    def __init__(
        self,
        *,
        session: Any,
        server_name: str,
        remote_tool: Any,
        risk_level: ToolRiskLevel = ToolRiskLevel.MODERATE,
        max_output_chars: int = 8000,
        lazy: bool = False,
        admin_only: bool = False,
    ) -> None:
        self._session = session
        self.server_name = server_name
        self.is_mcp = True
        self.lazy = bool(lazy)
        self.admin_only = bool(admin_only)
        self.max_output_chars = max(100, int(max_output_chars))

        remote_name = str(_read_attr_or_key(remote_tool, "name", default="") or "").strip()
        if not remote_name:
            raise ValueError(f"MCP Server `{server_name}` 返回的工具缺少 name 字段")
        self.remote_name = remote_name

        description = str(_read_attr_or_key(remote_tool, "description", default="") or "").strip()
        raw_schema = _read_attr_or_key(remote_tool, "inputSchema", "input_schema", default=None)

        self._spec = ToolSpec(
            name=make_mcp_tool_name(server_name, remote_name),
            description=description or f"MCP 工具 ({server_name}/{remote_name})",
            parameters=normalize_mcp_input_schema(raw_schema),
            risk_level=risk_level,
        )

    @property
    def spec(self) -> ToolSpec:
        return self._spec

    async def execute(self, arguments: dict[str, Any]) -> str:
        """执行远端 MCP 工具：格式化输出、按上限截断，并将异常转为可读错误防止主循环崩溃。"""
        safe_args = arguments if isinstance(arguments, dict) else {}
        try:
            raw_result = await self._session.call_tool(self.remote_name, safe_args)
            rendered, is_error = format_call_tool_result(raw_result)
            if is_error:
                rendered = f"[MCP 工具错误 ({self.server_name}/{self.remote_name})]: {rendered or '远端返回错误状态'}"
            return truncate_output(rendered, self.max_output_chars)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "[MCP:%s] 调用工具 `%s` 失败: %s",
                self.server_name,
                self.remote_name,
                exc,
            )
            return f"[MCP 工具调用失败 ({self.server_name}/{self.remote_name})]: {exc}"
