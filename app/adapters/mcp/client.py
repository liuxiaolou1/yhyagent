"""通用 MCP（Model Context Protocol）Streamable HTTP 客户端与领域工具适配器。

基于标准 JSON-RPC 2.0 + httpx 实现（零额外重型 SDK 依赖）：
- 兼容同时返回 application/json 与 text/event-stream 的 Streamable HTTP MCP 服务端；
- 自动完成 initialize -> notifications/initialized 握手并维护 Mcp-Session-Id；
- 将远端 MCP tools 动态包装为领域层 Tool（标记 is_mcp=True，自动纳入 Customizations 的 mcp_tools 预算治理）。
"""

from __future__ import annotations

import asyncio
import fnmatch
import json
import logging
import re
from collections.abc import Iterable
from typing import Any
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, Field

from app.domain import Tool, ToolRiskLevel, ToolSpec

logger = logging.getLogger(__name__)

_TOOL_NAME_SAFE_RE = re.compile(r"[^a-zA-Z0-9_-]+")


def _safe_tool_name(server_name: str, remote_name: str) -> str:
    prefix = _TOOL_NAME_SAFE_RE.sub("_", server_name.strip().lower()).strip("_") or "server"
    suffix = _TOOL_NAME_SAFE_RE.sub("_", remote_name.strip()).strip("_") or "tool"
    combined = f"mcp_{prefix}_{suffix}"
    return combined[:64]


def _normalize_input_schema(raw_schema: Any) -> dict[str, Any]:
    if not isinstance(raw_schema, dict):
        return {"type": "object", "properties": {}}
    schema = dict(raw_schema)
    schema.setdefault("type", "object")
    if schema.get("type") == "object" and "properties" not in schema:
        schema["properties"] = {}
    return schema


def _format_mcp_call_result(result: Any) -> str:
    """将 MCP tools/call 返回的 content 块规范化为模型易读的文本/JSON。"""
    if not isinstance(result, dict):
        return json.dumps(result, ensure_ascii=False)

    is_error = bool(result.get("isError"))
    content_blocks = result.get("content")
    texts: list[str] = []
    if isinstance(content_blocks, list):
        for block in content_blocks:
            if not isinstance(block, dict):
                texts.append(str(block))
                continue
            btype = block.get("type")
            if btype == "text" and isinstance(block.get("text"), str):
                texts.append(block["text"])
            elif btype == "resource" and isinstance(block.get("resource"), dict):
                res = block["resource"]
                texts.append(str(res.get("text") or json.dumps(res, ensure_ascii=False)))
            else:
                texts.append(json.dumps(block, ensure_ascii=False))

    structured = result.get("structuredContent")
    if not texts and structured is not None:
        texts.append(json.dumps(structured, ensure_ascii=False))

    combined = "\n".join(part for part in texts if part).strip() or json.dumps(result, ensure_ascii=False)
    if is_error:
        raise RuntimeError(combined)
    return combined


class McpToolDefinition(BaseModel):
    """从 MCP 服务端 tools/list 拉取到的单条工具定义。"""

    name: str
    description: str = ""
    input_schema: dict[str, Any] = Field(default_factory=lambda: {"type": "object", "properties": {}})


class StreamableHttpMcpClient:
    """MCP Streamable HTTP 客户端（支持 application/json 与 text/event-stream 响应）。"""

    PROTOCOL_VERSION = "2025-03-26"

    def __init__(
        self,
        *,
        server_name: str,
        endpoint_url: str,
        headers: dict[str, str] | None = None,
        timeout: float = 20.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.server_name = server_name
        self.endpoint_url = endpoint_url.strip()
        self.extra_headers = dict(headers or {})
        self.timeout = timeout
        self._injected_http_client = http_client
        self._session_id: str | None = None
        self._initialized = False
        self._req_seq = 0
        self._init_lock = asyncio.Lock()

    @property
    def masked_endpoint(self) -> str:
        """返回脱敏后的端点（隐藏 query 中的 key 等敏感参数）。"""
        if not self.endpoint_url:
            return ""
        parsed = urlsplit(self.endpoint_url)
        if not parsed.scheme or not parsed.netloc:
            return "configured"
        return f"{parsed.scheme}://{parsed.netloc}{parsed.path}"

    def _next_id(self) -> int:
        self._req_seq += 1
        return self._req_seq

    def _build_headers(self) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            **self.extra_headers,
        }
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        return headers

    async def _post(self, payload: dict[str, Any]) -> httpx.Response:
        if self._injected_http_client is not None:
            return await self._injected_http_client.post(
                self.endpoint_url,
                json=payload,
                headers=self._build_headers(),
            )
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            return await client.post(
                self.endpoint_url,
                json=payload,
                headers=self._build_headers(),
            )

    @staticmethod
    def _parse_jsonrpc_response(resp: httpx.Response, expected_id: int) -> dict[str, Any]:
        ctype = (resp.headers.get("content-type") or "").lower()
        if "text/event-stream" in ctype:
            matched: dict[str, Any] | None = None
            last_obj: dict[str, Any] | None = None
            for raw_line in resp.text.splitlines():
                line = raw_line.strip()
                if not line.startswith("data:"):
                    continue
                data_str = line[5:].strip()
                if not data_str or data_str == "[DONE]":
                    continue
                try:
                    parsed = json.loads(data_str)
                except json.JSONDecodeError:
                    continue
                if isinstance(parsed, dict):
                    last_obj = parsed
                    if parsed.get("id") == expected_id:
                        matched = parsed
                        break
            body = matched or last_obj
            if body is None:
                raise RuntimeError("MCP SSE 响应中未解析到有效的 JSON-RPC 消息")
            return body

        data = resp.json()
        if isinstance(data, list):
            for item in data:
                if isinstance(item, dict) and item.get("id") == expected_id:
                    return item
            if data and isinstance(data[0], dict):
                return data[0]
        if not isinstance(data, dict):
            raise RuntimeError("MCP 响应格式无效（非 JSON 对象）")
        return data

    async def ensure_initialized(self, *, force: bool = False) -> None:
        async with self._init_lock:
            if self._initialized and not force:
                return
            self._session_id = None
            req_id = self._next_id()
            init_payload = {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "initialize",
                "params": {
                    "protocolVersion": self.PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "myagent", "version": "0.1.0"},
                },
            }
            resp = await self._post(init_payload)
            if resp.status_code >= 400:
                raise RuntimeError(f"MCP initialize 失败 (HTTP {resp.status_code})")

            session_header = resp.headers.get("mcp-session-id") or resp.headers.get("Mcp-Session-Id")
            if session_header:
                self._session_id = session_header.strip()

            if resp.text.strip():
                rpc = self._parse_jsonrpc_response(resp, req_id)
                if "error" in rpc:
                    raise RuntimeError(f"MCP initialize 错误: {rpc['error']}")

            # 发送 notifications/initialized（规范允许 200/202/204）
            try:
                await self._post({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
            except Exception as exc:  # noqa: BLE001
                logger.debug("[MCP:%s] notifications/initialized 忽略异常: %s", self.server_name, exc)

            self._initialized = True

    async def _rpc_call(self, method: str, params: dict[str, Any] | None = None) -> Any:
        await self.ensure_initialized()

        for attempt in range(2):
            req_id = self._next_id()
            payload: dict[str, Any] = {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": method,
            }
            if params is not None:
                payload["params"] = params

            resp = await self._post(payload)
            # 若服务端提示 session 过期（常见于 404/400），自动重连握手重试 1 次
            if resp.status_code in (400, 404) and self._session_id and attempt == 0:
                self._initialized = False
                await self.ensure_initialized(force=True)
                continue

            if resp.status_code >= 400:
                raise RuntimeError(f"MCP `{method}` 调用失败 (HTTP {resp.status_code})")

            rpc = self._parse_jsonrpc_response(resp, req_id)
            if "error" in rpc:
                err = rpc["error"]
                msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
                raise RuntimeError(f"MCP `{method}` 返回错误: {msg}")
            return rpc.get("result")

        raise RuntimeError(f"MCP `{method}` 重试后仍失败")

    async def list_tool_definitions(self) -> list[McpToolDefinition]:
        result = await self._rpc_call("tools/list", {})
        raw_tools = result.get("tools", []) if isinstance(result, dict) else []
        defs: list[McpToolDefinition] = []
        for item in raw_tools:
            if not isinstance(item, dict) or not item.get("name"):
                continue
            defs.append(
                McpToolDefinition(
                    name=str(item["name"]),
                    description=str(item.get("description") or ""),
                    input_schema=_normalize_input_schema(item.get("inputSchema") or item.get("input_schema")),
                )
            )
        return defs

    async def call_tool(self, remote_name: str, arguments: dict[str, Any]) -> str:
        result = await self._rpc_call("tools/call", {"name": remote_name, "arguments": arguments})
        return _format_mcp_call_result(result)


class McpRemoteTool(Tool):
    """将单个远端 MCP 工具包装为 MyAgent 领域层 Tool（自动归类到 mcp_tools，支持 lazy 按需加载标记）。"""

    is_mcp: bool = True

    def __init__(
        self,
        *,
        client: StreamableHttpMcpClient,
        server_name: str,
        definition: McpToolDefinition,
        risk_level: ToolRiskLevel = ToolRiskLevel.SAFE,
        lazy: bool = False,
    ) -> None:
        self._client = client
        self.server_name = server_name
        self.remote_name = definition.name
        self.lazy = bool(lazy)
        self._spec = ToolSpec(
            name=_safe_tool_name(server_name, definition.name),
            description=definition.description or f"MCP 工具 ({server_name}/{definition.name})",
            parameters=definition.input_schema,
            risk_level=risk_level,
        )

    @property
    def spec(self) -> ToolSpec:
        return self._spec

    async def execute(self, arguments: dict[str, Any]) -> str:
        return await self._client.call_tool(self.remote_name, arguments)


class StreamableHttpMcpProvider:
    """实现 application.ports.McpToolProvider：按需发现并缓存某个 MCP Server 的全部工具。"""

    def __init__(
        self,
        *,
        server_name: str,
        display_name: str,
        endpoint_url: str,
        headers: dict[str, str] | None = None,
        timeout: float = 20.0,
        default_risk_level: ToolRiskLevel = ToolRiskLevel.SAFE,
        eager_tools: Iterable[str] | None = None,
        enabled: bool = True,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.server_name = server_name
        self.display_name = display_name
        self.default_risk_level = default_risk_level
        self.eager_tools: list[str] | None = (
            [p.strip() for p in eager_tools if p.strip()] if eager_tools is not None else None
        )
        self.enabled = enabled
        self._client = StreamableHttpMcpClient(
            server_name=server_name,
            endpoint_url=endpoint_url,
            headers=headers,
            timeout=timeout,
            http_client=http_client,
        )
        self._cached_tools: list[Tool] | None = None
        self._last_error: str = ""
        self._load_lock = asyncio.Lock()

    def _is_tool_lazy(self, remote_name: str) -> bool:
        """若配置了 eager_tools（且不含 *），仅匹配项常驻，其余工具标记为 lazy=True。"""
        if self.eager_tools is None or "*" in self.eager_tools:
            return False
        full_name = _safe_tool_name(self.server_name, remote_name)
        for pattern in self.eager_tools:
            if (
                remote_name == pattern
                or full_name == pattern
                or fnmatch.fnmatchcase(remote_name, pattern)
                or fnmatch.fnmatchcase(full_name, pattern)
            ):
                return False
        return True

    @property
    def configured(self) -> bool:
        return bool(self.enabled and self._client.endpoint_url)

    async def list_tools(self, *, force_refresh: bool = False) -> list[Tool]:
        if not self.configured:
            return []
        if self._cached_tools is not None and not force_refresh:
            return list(self._cached_tools)

        async with self._load_lock:
            if self._cached_tools is not None and not force_refresh:
                return list(self._cached_tools)
            try:
                defs = await self._client.list_tool_definitions()
                tools: list[Tool] = [
                    McpRemoteTool(
                        client=self._client,
                        server_name=self.server_name,
                        definition=item,
                        risk_level=self.default_risk_level,
                        lazy=self._is_tool_lazy(item.name),
                    )
                    for item in defs
                ]
                self._cached_tools = tools
                self._last_error = ""
                eager_cnt = sum(1 for t in tools if not getattr(t, "lazy", False))
                logger.info(
                    "[MCP:%s] 已加载 %d 个 MCP 工具（常驻 %d / 懒加载 %d）",
                    self.server_name,
                    len(tools),
                    eager_cnt,
                    len(tools) - eager_cnt,
                )
                return list(tools)
            except Exception as exc:  # noqa: BLE001
                self._last_error = str(exc)
                logger.warning("[MCP:%s] 加载远端工具列表失败（已降级忽略）: %s", self.server_name, exc)
                return list(self._cached_tools or [])

    def status_snapshot(self) -> dict[str, Any]:
        if not self.configured:
            status = "unconfigured"
        elif self._last_error:
            status = "error"
        elif self._cached_tools is not None:
            status = "ready"
        else:
            status = "configured"
        tools = self._cached_tools or []
        return {
            "name": self.server_name,
            "display_name": self.display_name,
            "enabled": self.enabled,
            "transport": "streamable_http",
            "configured": self.configured,
            "status": status,
            "endpoint": self._client.masked_endpoint,
            "tool_count": len(tools),
            "tools": [t.spec.name for t in tools],
            "tool_details": [
                {
                    "name": t.spec.name,
                    "remote_name": getattr(t, "remote_name", t.spec.name),
                    "risk_level": t.spec.risk_level.value,
                    "lazy": bool(getattr(t, "lazy", False)),
                }
                for t in tools
            ],
            "error": self._last_error,
        }
