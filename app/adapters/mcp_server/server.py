"""MyAgent MCP Server（Streamable HTTP）适配层。

与 `app/adapters/cli/`、`app/adapters/web/` 平级，不修改领域层核心规则，直接复用现有 `AgentService`：
- 基于官方 Python `mcp` SDK（`mcp.server.mcpserver.MCPServer`）提供纯 Streamable HTTP 端点 `/mcp`；
- 通过细粒度 per-`session_id` 异步锁避免外部 MCP 客户端（如 Muse）与 Web 前端并发写入同一会话冲突；
- 暴露精简工具（`chat_with_agent`、`side_question`、`search_memory`、`remember`、`list_sessions`、`get_session`）
  与资源（`myagent://memory/profile`）；
- 支持可选 `MYAGENT_MCP_TOKEN` Bearer 鉴权（未配置时本机开箱直连，配置时强校验 401），
  并强制附带 `X-Accel-Buffering: no` 响应头防止反向代理缓冲 SSE 流。
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Literal

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.application import (
    AgentService,
    current_is_admin,
    current_user_id,
    is_current_user_admin,
    resolve_active_user_id,
)
from app.domain import MemoryScope, Session

logger = logging.getLogger(__name__)


class SessionLockManager:
    """按 `session_id` 维护细粒度异步锁，供 MCP Server 与 Web 路由共享，防止并发写同一会话冲突。"""

    def __init__(self) -> None:
        self._locks: dict[str, asyncio.Lock] = {}

    def lock_for(self, session_id: str) -> asyncio.Lock:
        key = session_id.strip() or "__default__"
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock


def _extract_bearer_token(scope: Scope) -> str:
    for raw_name, raw_value in scope.get("headers") or ():
        if raw_name.lower() == b"authorization":
            value = raw_value.decode("latin-1").strip()
            parts = value.split(" ", 1)
            if len(parts) == 2 and parts[0].lower() == "bearer":
                return parts[1].strip()
    return ""


async def _send_unauthorized(send: Send) -> None:
    body = json.dumps(
        {"error": "Unauthorized: missing or invalid Bearer token", "code": "MCP_UNAUTHORIZED"},
        ensure_ascii=False,
    ).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": 401,
            "headers": [
                (b"content-type", b"application/json; charset=utf-8"),
                (b"content-length", str(len(body)).encode("ascii")),
                (b"www-authenticate", b'Bearer realm="myagent-mcp"'),
                (b"cache-control", b"no-cache, no-store"),
                (b"x-accel-buffering", b"no"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body, "more_body": False})


class MyAgentMcpHttpEndpoint:
    """纯 ASGI 端点包装器：支持静态 Bearer Token 或用户 JWT 双轨鉴权 + 多租户身份透传 + `X-Accel-Buffering: no` + 零 307 重定向。"""

    def __init__(
        self,
        inner_app: ASGIApp,
        *,
        auth_token: str = "",
        jwt_verifier: Callable[[str], Awaitable[Any]] | None = None,
        admin_checker: Callable[[Any], bool] | None = None,
        require_auth: bool = False,
    ) -> None:
        self._inner_app = inner_app
        self._auth_token = auth_token.strip()
        self._jwt_verifier = jwt_verifier
        self._admin_checker = admin_checker
        self._require_auth = bool(require_auth or self._auth_token)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._inner_app(scope, receive, send)
            return

        authenticated_user: Any = None
        resolved_is_admin: bool | None = None

        if scope.get("method", "").upper() != "OPTIONS":
            provided = _extract_bearer_token(scope)
            if self._require_auth:
                authorized = False
                if provided and self._auth_token and hmac.compare_digest(provided, self._auth_token):
                    authorized = True
                    resolved_is_admin = True
                elif provided and self._jwt_verifier is not None:
                    try:
                        authenticated_user = await self._jwt_verifier(provided)
                        authorized = authenticated_user is not None
                        if authorized:
                            resolved_is_admin = (
                                bool(self._admin_checker(authenticated_user))
                                if self._admin_checker is not None
                                else True
                            )
                    except Exception:  # noqa: BLE001
                        authorized = False
                if not authorized:
                    await _send_unauthorized(send)
                    return
            elif provided and self._jwt_verifier is not None:
                # 未开启强制鉴权但客户端主动携带了 JWT 时，尽量解析以支持按用户隔离
                try:
                    authenticated_user = await self._jwt_verifier(provided)
                    if authenticated_user is not None:
                        resolved_is_admin = (
                            bool(self._admin_checker(authenticated_user))
                            if self._admin_checker is not None
                            else True
                        )
                except Exception:  # noqa: BLE001
                    authenticated_user = None

        # 将租户身份写入 ASGI scope["state"]，经 Starlette Request 透传到 MCP Server 工具/资源执行协程
        scope_state = scope.setdefault("state", {})
        if authenticated_user is not None and getattr(authenticated_user, "id", None):
            scope_state["mcp_user_id"] = str(authenticated_user.id)
        if resolved_is_admin is not None:
            scope_state["mcp_is_admin"] = resolved_is_admin

        async def _send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers") or [])
                lower_keys = {k.lower() for k, _ in headers}
                if b"x-accel-buffering" not in lower_keys:
                    headers.append((b"x-accel-buffering", b"no"))
                if b"cache-control" not in lower_keys:
                    headers.append((b"cache-control", b"no-cache, no-store"))
                message = {**message, "headers": headers}
            await send(message)

        uid_token = (
            current_user_id.set(str(authenticated_user.id))
            if authenticated_user is not None and getattr(authenticated_user, "id", None)
            else None
        )
        admin_token = current_is_admin.set(resolved_is_admin) if resolved_is_admin is not None else None
        try:
            await self._inner_app(scope, receive, _send_with_headers)
        finally:
            if admin_token is not None:
                current_is_admin.reset(admin_token)
            if uid_token is not None:
                current_user_id.reset(uid_token)


@dataclass
class MyAgentMcpBundle:
    """MyAgent MCP Server 运行时组装包：提供 ASGI 端点、会话锁与 FastAPI lifespan 托管句柄。"""

    mcp_server: Any
    session_manager: Any
    asgi_app: ASGIApp
    session_locks: SessionLockManager
    auth_enabled: bool = False

    @asynccontextmanager
    async def lifespan(self) -> AsyncIterator[None]:
        async with self.session_manager.run():
            yield


def _serialize_tool_events(tool_events: list[Any]) -> list[dict[str, Any]]:
    return [
        {
            "cycle": ev.cycle,
            "tool_name": ev.tool_name,
            "approved": ev.approved,
            "success": ev.success,
            "summary": ev.summary[:500],
        }
        for ev in tool_events
    ]


def build_myagent_mcp_server(
    service: AgentService,
    *,
    auth_token: str = "",
    jwt_verifier: Callable[[str], Awaitable[Any]] | None = None,
    admin_checker: Callable[[Any], bool] | None = None,
    require_auth: bool = False,
    session_locks: SessionLockManager | None = None,
    json_response: bool = False,
) -> MyAgentMcpBundle:
    """构建共享同一 `AgentService` 的 MyAgent Streamable HTTP MCP Server。"""
    from mcp.server.mcpserver import MCPServer
    from mcp.server.transport_security import TransportSecuritySettings

    class _TenantAwareMCPServer(MCPServer):
        """在每个工具调用与资源读取前，将 `request.state` 中的多租户身份同步绑定到 ContextVar。"""

        @asynccontextmanager
        async def _bind_request_identity(self, context: Any) -> AsyncIterator[None]:
            req = getattr(getattr(context, "request_context", None), "request", None) if context is not None else None
            req_state = getattr(req, "state", None)
            uid = getattr(req_state, "mcp_user_id", None) if req_state is not None else None
            is_admin = getattr(req_state, "mcp_is_admin", None) if req_state is not None else None
            uid_token = current_user_id.set(str(uid)) if uid else None
            admin_token = current_is_admin.set(bool(is_admin)) if is_admin is not None else None
            try:
                yield
            finally:
                if admin_token is not None:
                    current_is_admin.reset(admin_token)
                if uid_token is not None:
                    current_user_id.reset(uid_token)

        async def call_tool(self, name: str, arguments: dict[str, Any], context: Any = None) -> Any:
            async with self._bind_request_identity(context):
                return await super().call_tool(name, arguments, context)

        async def read_resource(self, uri: Any, context: Any = None) -> Any:
            async with self._bind_request_identity(context):
                return await super().read_resource(uri, context)

    locks = session_locks or SessionLockManager()
    mcp = _TenantAwareMCPServer(
        name="myagent",
        title="MyAgent MCP Server",
        description=(
            "MyAgent 本地三层架构 Agent 服务：支持多轮会话、只读侧边追问、长期记忆读写检索，"
            "并复用 MyAgent 内部 ModelGateway 与已接入的下游工具。"
        ),
        instructions=(
            "调用 chat_with_agent 进行主对话并保留 session_id 续聊；"
            "需要临时讨论而不污染主会话或长期记忆时使用 side_question；"
            "长期记忆读写请使用 remember 与 search_memory，或直接读取 myagent://memory/profile 资源。"
        ),
        version="0.1.0",
    )

    @mcp.tool(
        name="chat_with_agent",
        title="与 MyAgent 对话",
        description=(
            "向 MyAgent 发送一轮主对话消息（支持传入 session_id 续聊、指定 provider/model），"
            "自动落盘并返回结构化 JSON（reply、session_id、model_name、tool_events 摘要）。"
        ),
    )
    async def chat_with_agent(
        prompt: str,
        session_id: str = "",
        provider: str = "",
        model: str = "",
    ) -> str:
        clean_prompt = prompt.strip()
        if not clean_prompt:
            return json.dumps({"error": "prompt 不能为空"}, ensure_ascii=False)

        active_uid = resolve_active_user_id(service.user_id)
        admin_flag = is_current_user_admin()
        requested_sid = session_id.strip()
        if requested_sid and await service.session_owned_by_other(requested_sid, user_id=active_uid):
            return json.dumps({"error": "会话不存在"}, ensure_ascii=False)

        effective_session_id = requested_sid or Session(user_id=active_uid).id
        lock_key = f"main:{active_uid}:{effective_session_id}"
        async with locks.lock_for(lock_key):
            result = await service.run_turn(
                clean_prompt,
                session_id=effective_session_id,
                provider=provider.strip() or None,
                model=model.strip() or None,
                user_id=active_uid,
                is_admin=admin_flag,
            )

        payload = {
            "reply": result.reply,
            "session_id": result.session_id,
            "model_name": result.model_name,
            "cycles": result.cycles,
            "stopped_reason": result.stopped_reason,
            "snapshot_id": result.snapshot_id,
            "tool_events": _serialize_tool_events(result.tool_events),
        }
        return json.dumps(payload, ensure_ascii=False)

    @mcp.tool(
        name="side_question",
        title="只读侧边追问 (/btw)",
        description=(
            "基于可选 parent_session_id 与 quote 发起独立只读侧边追问："
            "绝不修改主会话历史，且物理禁用 remember 与高危工具。"
        ),
    )
    async def side_question(
        question: str,
        parent_session_id: str = "",
        quote: str = "",
        side_id: str = "",
    ) -> str:
        clean_question = question.strip()
        if not clean_question:
            return json.dumps({"error": "question 不能为空"}, ensure_ascii=False)

        active_uid = resolve_active_user_id(service.user_id)
        admin_flag = is_current_user_admin()
        clean_parent = parent_session_id.strip() or None
        clean_side = side_id.strip() or None
        if clean_parent and await service.session_owned_by_other(clean_parent, user_id=active_uid):
            return json.dumps({"error": "会话不存在"}, ensure_ascii=False)
        if clean_side and await service.side_chat_owned_by_other(clean_side, user_id=active_uid):
            return json.dumps({"error": "侧边分支不存在"}, ensure_ascii=False)

        lock_key = f"side:{active_uid}:{clean_side or clean_parent or 'new'}"
        async with locks.lock_for(lock_key):
            result = await service.run_side_turn(
                clean_question,
                parent_session_id=clean_parent,
                side_id=clean_side,
                quote=quote,
                user_id=active_uid,
                is_admin=admin_flag,
            )

        payload = {
            "reply": result.reply,
            "side_id": result.side_id,
            "parent_session_id": result.parent_session_id,
            "model_name": result.model_name,
            "cycles": result.cycles,
            "stopped_reason": result.stopped_reason,
            "tool_events": _serialize_tool_events(result.tool_events),
        }
        return json.dumps(payload, ensure_ascii=False)

    @mcp.tool(
        name="search_memory",
        title="检索长期记忆",
        description="检索当前用户在 MyAgent 中的长期记忆（留空 query 返回最近记录）。",
    )
    async def search_memory(query: str = "", limit: int = 10) -> str:
        active_uid = resolve_active_user_id(service.user_id)
        clamped_limit = max(1, min(int(limit), 50))
        if service.memory_store is None:
            return json.dumps(
                {"user_id": active_uid, "query": query, "count": 0, "items": []},
                ensure_ascii=False,
            )
        entries = await service.memory_store.search(
            query,
            user_id=active_uid,
            limit=clamped_limit,
        )
        return json.dumps(
            {
                "user_id": active_uid,
                "query": query,
                "count": len(entries),
                "items": [
                    {
                        "scope": entry.scope.value,
                        "source": entry.source,
                        "content": entry.content,
                        "created_at": entry.created_at.isoformat(),
                    }
                    for entry in entries
                ],
            },
            ensure_ascii=False,
        )

    @mcp.tool(
        name="remember",
        title="写入长期记忆",
        description="向当前用户的 MyAgent 长期记忆写入一条记录（scope 支持 daily 或 profile）。",
    )
    async def remember(
        content: str,
        scope: Literal["daily", "profile"] = "daily",
    ) -> str:
        active_uid = resolve_active_user_id(service.user_id)
        clean_content = content.strip()
        if not clean_content:
            return json.dumps({"saved": False, "error": "content 不能为空"}, ensure_ascii=False)
        if service.memory_store is None:
            return json.dumps({"saved": False, "error": "当前服务未启用长期记忆存储"}, ensure_ascii=False)

        target_scope = MemoryScope.PROFILE if scope == "profile" else MemoryScope.DAILY
        entry = await service.memory_store.remember(
            clean_content,
            user_id=active_uid,
            scope=target_scope,
        )
        return json.dumps(
            {
                "saved": True,
                "user_id": entry.user_id,
                "scope": entry.scope.value,
                "source": entry.source,
                "content": entry.content,
                "created_at": entry.created_at.isoformat(),
            },
            ensure_ascii=False,
        )

    @mcp.tool(
        name="list_sessions",
        title="列出历史会话",
        description="列出当前用户在 MyAgent 中已保存的历史会话摘要（按最近更新时间倒序）。",
    )
    async def list_sessions(limit: int = 20) -> str:
        active_uid = resolve_active_user_id(service.user_id)
        clamped_limit = max(1, min(int(limit), 100))
        sessions = await service.list_sessions(user_id=active_uid)
        selected = sessions[:clamped_limit]
        return json.dumps(
            {
                "user_id": active_uid,
                "count": len(selected),
                "total": len(sessions),
                "sessions": [
                    {
                        "id": s.id,
                        "title": s.title or s.id,
                        "user_id": s.user_id,
                        "message_count": len(s.messages),
                        "summary_count": len(s.summaries),
                        "last_model": str(s.metadata.get("last_model") or ""),
                        "updated_at": s.updated_at.isoformat(),
                    }
                    for s in selected
                ],
            },
            ensure_ascii=False,
        )

    @mcp.tool(
        name="get_session",
        title="查看会话详情",
        description="按 session_id 读取单个历史会话的摘要、快照与消息列表。",
    )
    async def get_session(session_id: str) -> str:
        active_uid = resolve_active_user_id(service.user_id)
        clean_id = session_id.strip()
        if not clean_id:
            return json.dumps({"found": False, "error": "session_id 不能为空"}, ensure_ascii=False)
        session = await service.get_session(clean_id, user_id=active_uid)
        if session is None:
            return json.dumps({"found": False, "session_id": clean_id, "error": "会话不存在"}, ensure_ascii=False)
        return json.dumps(
            {
                "found": True,
                "id": session.id,
                "title": session.title or session.id,
                "user_id": session.user_id,
                "last_model": str(session.metadata.get("last_model") or ""),
                "summary": session.latest_summary.content if session.latest_summary else "",
                "snapshots": [
                    {
                        "id": snap.id,
                        "label": snap.label,
                        "message_count": snap.message_count,
                        "created_at": snap.created_at.isoformat(),
                    }
                    for snap in session.snapshots
                ],
                "messages": [
                    {
                        "role": msg.role.value,
                        "content": msg.content,
                        "tool_name": msg.tool_name,
                        "model_name": msg.model_name,
                        "intermediate": bool(msg.tool_calls),
                    }
                    for msg in session.messages
                    if msg.role.value != "system"
                ],
            },
            ensure_ascii=False,
        )

    @mcp.resource(
        "myagent://memory/profile",
        name="memory_profile",
        title="长期记忆档案 (MEMORY.md)",
        description="读取当前用户在 MyAgent 中的 MEMORY.md 长期偏好与固定事实。",
        mime_type="text/markdown",
    )
    async def read_memory_profile() -> str:
        active_uid = resolve_active_user_id(service.user_id)
        store = service.memory_store
        if store is None:
            return "# MEMORY.md\n\n（当前服务未启用长期记忆存储）"

        # 若为本地 Markdown 文件存储，优先直接返回原汁原味的 MEMORY.md 正文
        profile_path_fn = getattr(store, "_profile_path", None)
        if callable(profile_path_fn):
            try:
                profile_path = profile_path_fn(active_uid)
                if profile_path.exists():
                    text = profile_path.read_text(encoding="utf-8").strip()
                    if text:
                        return text
            except Exception as exc:  # noqa: BLE001
                logger.warning("[MCP Server] 读取 MEMORY.md 文件失败，回退至 load_context: %s", exc)

        profile_text = await store.load_context(
            user_id=active_uid,
            recent_days=0,
            max_chars=20000,
        )
        return profile_text.strip() or "# MEMORY.md\n\n（暂无长期偏好记录）"

    # 禁用 SDK 内置 DNS Rebinding 的严格 Origin 限制（外层 FastAPI 中间件保留本机 Host 回环保护，
    # 且 /mcp 跳过面向浏览器的 Origin 校验，方便 Muse 等桌面 MCP 客户端开箱直连）
    mcp.streamable_http_app(
        streamable_http_path="/mcp",
        json_response=json_response,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    session_manager = mcp.session_manager
    asgi_app = MyAgentMcpHttpEndpoint(
        session_manager.asgi_app,
        auth_token=auth_token,
        jwt_verifier=jwt_verifier,
        admin_checker=admin_checker,
        require_auth=require_auth,
    )
    return MyAgentMcpBundle(
        mcp_server=mcp,
        session_manager=session_manager,
        asgi_app=asgi_app,
        session_locks=locks,
        auth_enabled=bool(auth_token.strip() or require_auth),
    )
