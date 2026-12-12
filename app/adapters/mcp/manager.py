"""MCP 客户端异步生命周期管理器：`McpClientManager`。

职责：
1. 使用 `contextlib.AsyncExitStack` 统一管理所有已启用 MCP Server 的连接建立与关闭（`startup()` / `shutdown()`），
   为每个 Server 维护独立子栈，确保单个 Server 连接失败立即清理局部资源、退出时不残留孤立子进程；
2. 支持标准官方 Python `mcp` SDK 的 `stdio`（本地子进程，如 `chrome-devtools-mcp`）与 `streamable_http` 传输；
3. 优雅降级：未安装 `mcp` SDK、配置文件不存在或某个 Server 启动失败时仅记 warning 并跳过，不阻断主服务启动；
4. 提供脱敏观测快照 `status_snapshots()`，展示 Server 状态、暴露工具名与风险等级，绝不泄露环境变量或请求头密钥。
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import sys
from collections.abc import Awaitable, Callable, Iterable
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from app.domain import Tool

from .adapter import McpToolAdapter
from .config import McpServerConfig, load_mcp_server_configs

logger = logging.getLogger(__name__)

SessionFactory = Callable[[McpServerConfig, AsyncExitStack], Awaitable[Any]]


class McpToolSummary(BaseModel):
    """对外观测接口使用的单条工具摘要（名称、风险等级、是否懒加载与是否仅管理员可用）。"""

    name: str
    remote_name: str
    risk_level: str
    lazy: bool = False
    admin_only: bool = False


class McpServerStatus(BaseModel):
    """单个 MCP Server 的脱敏运行状态快照。"""

    name: str
    enabled: bool = True
    transport: str = "stdio"
    status: str = "disconnected"  # connected | disabled | degraded | error | disconnected
    endpoint: str = ""
    tool_count: int = 0
    tools: list[str] = Field(default_factory=list)
    tool_details: list[McpToolSummary] = Field(default_factory=list)
    error: str = ""


def _sanitize_error_message(message: str, secrets: list[str]) -> str:
    """移除错误文本中可能出现的环境变量、请求头或查询参数敏感值。"""
    sanitized = message
    for secret in secrets:
        if secret:
            sanitized = sanitized.replace(secret, "***")
    return sanitized


def _extract_remote_tools(list_result: Any) -> list[Any]:
    if list_result is None:
        return []
    if isinstance(list_result, list):
        return list_result
    if isinstance(list_result, dict):
        tools = list_result.get("tools", [])
        return list(tools) if isinstance(tools, list) else []
    tools = getattr(list_result, "tools", None)
    if isinstance(tools, (list, tuple)):
        return list(tools)
    return []


def _resolve_stdio_command(command: str) -> str:
    """在 Windows 下优先解析 .exe/.cmd/.bat，避免 `npx` 命中无后缀 POSIX 脚本导致 WinError 193。"""
    cleaned = command.strip()
    if not cleaned or sys.platform != "win32":
        return cleaned
    lower = cleaned.lower()
    if lower.endswith((".exe", ".cmd", ".bat", ".com")):
        return cleaned
    for ext in (".exe", ".cmd", ".bat"):
        found = shutil.which(f"{cleaned}{ext}")
        if found:
            return found
    return cleaned


async def _default_sdk_session_factory(
    cfg: McpServerConfig,
    stack: AsyncExitStack,
) -> Any:
    """基于官方 Python `mcp` SDK 建立并初始化 ClientSession（支持 stdio / streamable_http）。"""
    if cfg.transport == "stdio":
        if not cfg.command.strip():
            raise ValueError(f"stdio MCP Server `{cfg.name}` 缺少 command 配置")
        from mcp import ClientSession, StdioServerParameters  # type: ignore[import-not-found]
        from mcp.client.stdio import stdio_client  # type: ignore[import-not-found]

        merged_env = dict(os.environ)
        merged_env.update(cfg.env)
        server_params = StdioServerParameters(
            command=_resolve_stdio_command(cfg.command),
            args=list(cfg.args),
            env=merged_env,
        )
        read_stream, write_stream = await stack.enter_async_context(stdio_client(server_params))
        session = await stack.enter_async_context(ClientSession(read_stream, write_stream))
        await session.initialize()
        return session

    if cfg.transport == "streamable_http":
        if not cfg.url.strip():
            raise ValueError(f"streamable_http MCP Server `{cfg.name}` 缺少 url 配置")
        from mcp import ClientSession  # type: ignore[import-not-found]
        from mcp.client import streamable_http as sh_mod  # type: ignore[import-not-found]

        if hasattr(sh_mod, "streamable_http_client"):
            # mcp >= 2.x API: streamable_http_client(url, http_client=...)
            http_client = None
            if cfg.headers and hasattr(sh_mod, "create_mcp_http_client"):
                http_client = await stack.enter_async_context(
                    sh_mod.create_mcp_http_client(headers=dict(cfg.headers))
                )
            streams = await stack.enter_async_context(
                sh_mod.streamable_http_client(cfg.url, http_client=http_client)
            )
        else:
            # mcp 1.x API: streamablehttp_client(url=..., headers=...)
            streams = await stack.enter_async_context(
                sh_mod.streamablehttp_client(
                    url=cfg.url,
                    headers=dict(cfg.headers) if cfg.headers else None,
                )
            )
        read_stream, write_stream = streams[0], streams[1]
        session = await stack.enter_async_context(ClientSession(read_stream, write_stream))
        await session.initialize()
        return session

    raise ValueError(f"不支持的 MCP 传输协议: {cfg.transport}")


class McpClientManager:
    """统一管理多个 MCP Server 的异步连接、工具过滤封装与优雅关闭。"""

    def __init__(
        self,
        configs: Iterable[McpServerConfig] | None = None,
        *,
        base_dir: Path | str = Path(".data"),
        user_id: str = "default",
        config_path: Path | str | None = None,
        session_factory: SessionFactory | None = None,
    ) -> None:
        self._explicit_configs = list(configs) if configs is not None else None
        self._base_dir = Path(base_dir)
        self._user_id = user_id
        self._config_path = Path(config_path) if config_path is not None else None
        self._session_factory: SessionFactory = session_factory or _default_sdk_session_factory

        self._configs: list[McpServerConfig] = (
            list(self._explicit_configs)
            if self._explicit_configs is not None
            else load_mcp_server_configs(
                base_dir=self._base_dir,
                user_id=self._user_id,
                config_path=self._config_path,
            )
        )
        self._exit_stack: AsyncExitStack | None = None
        self._tools: list[McpToolAdapter] = []
        self._statuses: dict[str, McpServerStatus] = {
            cfg.name: McpServerStatus(
                name=cfg.name,
                enabled=cfg.enabled,
                transport=cfg.transport,
                status="disabled" if not cfg.enabled else "disconnected",
                endpoint=cfg.masked_endpoint(),
            )
            for cfg in self._configs
        }
        self._started = False
        self._lock = asyncio.Lock()

    @property
    def configs(self) -> list[McpServerConfig]:
        return list(self._configs)

    @property
    def started(self) -> bool:
        return self._started

    def get_tools(self) -> list[Tool]:
        return list(self._tools)

    def get_tool_names(self) -> list[str]:
        return [tool.spec.name for tool in self._tools]

    def status_snapshots(self) -> list[dict[str, Any]]:
        """返回所有已配置 MCP Server 的脱敏状态列表（绝不包含 env/headers/query 密钥）。"""
        return [self._statuses[cfg.name].model_dump(mode="json") for cfg in self._configs if cfg.name in self._statuses]

    async def startup(self, *, reload_config: bool = False) -> list[Tool]:
        """连接所有已启用的 MCP Server，发现并封装通过白名单/黑名单过滤的工具。"""
        async with self._lock:
            if self._started:
                return list(self._tools)

            if reload_config and self._explicit_configs is None:
                self._configs = load_mcp_server_configs(
                    base_dir=self._base_dir,
                    user_id=self._user_id,
                    config_path=self._config_path,
                )

            master_stack = AsyncExitStack()
            discovered_tools: list[McpToolAdapter] = []
            statuses: dict[str, McpServerStatus] = {}

            for cfg in self._configs:
                if not cfg.enabled:
                    statuses[cfg.name] = McpServerStatus(
                        name=cfg.name,
                        enabled=False,
                        transport=cfg.transport,
                        status="disabled",
                        endpoint=cfg.masked_endpoint(),
                    )
                    continue

                server_stack = AsyncExitStack()
                secrets = cfg.secret_values()
                try:
                    session = await asyncio.wait_for(
                        self._session_factory(cfg, server_stack),
                        timeout=cfg.startup_timeout,
                    )
                    list_result = await asyncio.wait_for(
                        session.list_tools(),
                        timeout=cfg.startup_timeout,
                    )
                    remote_tools = _extract_remote_tools(list_result)

                    server_tools: list[McpToolAdapter] = []
                    for remote_tool in remote_tools:
                        remote_name = (
                            str(remote_tool.get("name", "")).strip()
                            if isinstance(remote_tool, dict)
                            else str(getattr(remote_tool, "name", "")).strip()
                        )
                        if not remote_name or not cfg.is_tool_allowed(remote_name):
                            continue
                        risk_level = cfg.resolve_risk_level(remote_name)
                        adapter = McpToolAdapter(
                            session=session,
                            server_name=cfg.name,
                            remote_tool=remote_tool,
                            risk_level=risk_level,
                            max_output_chars=cfg.max_output_chars,
                            lazy=cfg.is_tool_lazy(remote_name),
                            admin_only=cfg.admin_only,
                        )
                        server_tools.append(adapter)

                    # 仅在当前 Server 成功初始化后才将资源栈移交给主栈统一管理
                    master_stack.push_async_callback(server_stack.aclose)
                    discovered_tools.extend(server_tools)
                    statuses[cfg.name] = McpServerStatus(
                        name=cfg.name,
                        enabled=True,
                        transport=cfg.transport,
                        status="connected",
                        endpoint=cfg.masked_endpoint(),
                        tool_count=len(server_tools),
                        tools=[t.spec.name for t in server_tools],
                        tool_details=[
                            McpToolSummary(
                                name=t.spec.name,
                                remote_name=t.remote_name,
                                risk_level=t.spec.risk_level.value,
                                lazy=t.lazy,
                                admin_only=t.admin_only,
                            )
                            for t in server_tools
                        ],
                    )
                    logger.info(
                        "[MCP:%s] 已连接 (%s)，注册 %d/%d 个工具",
                        cfg.name,
                        cfg.transport,
                        len(server_tools),
                        len(remote_tools),
                    )
                except ImportError as exc:
                    await self._safe_close_stack(server_stack, cfg.name)
                    safe_err = _sanitize_error_message(
                        f"未安装官方 Python mcp 依赖，已跳过加载: {exc}",
                        secrets,
                    )
                    logger.warning("[MCP:%s] %s", cfg.name, safe_err)
                    statuses[cfg.name] = McpServerStatus(
                        name=cfg.name,
                        enabled=True,
                        transport=cfg.transport,
                        status="degraded",
                        endpoint=cfg.masked_endpoint(),
                        error=safe_err,
                    )
                except Exception as exc:  # noqa: BLE001
                    await self._safe_close_stack(server_stack, cfg.name)
                    safe_err = _sanitize_error_message(str(exc) or exc.__class__.__name__, secrets)
                    logger.warning("[MCP:%s] 启动/连接失败（已优雅降级跳过）: %s", cfg.name, safe_err)
                    statuses[cfg.name] = McpServerStatus(
                        name=cfg.name,
                        enabled=True,
                        transport=cfg.transport,
                        status="error",
                        endpoint=cfg.masked_endpoint(),
                        error=safe_err,
                    )

            self._exit_stack = master_stack
            self._tools = discovered_tools
            self._statuses = statuses
            self._started = True
            return list(self._tools)

    async def shutdown(self) -> None:
        """关闭所有已连接的 MCP Server，安全释放子进程与网络连接（可幂等重复调用）。"""
        async with self._lock:
            stack = self._exit_stack
            self._exit_stack = None
            self._tools = []
            self._started = False

            if stack is not None:
                try:
                    await stack.aclose()
                except Exception as exc:  # noqa: BLE001
                    logger.warning("[MCP] 关闭连接栈时出现异常（已忽略）: %s", exc)

            for name, st in list(self._statuses.items()):
                if st.status == "connected":
                    self._statuses[name] = st.model_copy(
                        update={
                            "status": "disconnected",
                            "tool_count": 0,
                            "tools": [],
                            "tool_details": [],
                        }
                    )

    async def reload(self) -> list[Tool]:
        """关闭现有连接并重新读取配置文件与工具列表。"""
        await self.shutdown()
        return await self.startup(reload_config=True)

    @staticmethod
    async def _safe_close_stack(stack: AsyncExitStack, server_name: str) -> None:
        try:
            await stack.aclose()
        except Exception as exc:  # noqa: BLE001
            logger.debug("[MCP:%s] 清理失败连接栈时忽略异常: %s", server_name, exc)
