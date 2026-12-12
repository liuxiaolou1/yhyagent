"""Web 路由共享运行时上下文与通用鉴权/校验辅助方法。"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

from fastapi import Request

from app.adapters.gateway import ModelGateway
from app.adapters.mcp_server import SessionLockManager
from app.adapters.review import ApprovalBroker
from app.adapters.tools import RunnerRegistry
from app.application import AgentService, AuthService, CommandExecutor, McpClientLifecycle
from app.domain import AuthTokenPair, Session, UserAccount

from .rate_limit import SlidingWindowRateLimiter, extract_client_ip
from .schemas import ApiError

NEW_SESSION_ID = re.compile(r"[\w-]+")
MAX_BODY_BYTES = 256 * 1024
MAX_UPLOAD_BYTES = 20 * 1024 * 1024


@dataclass
class WebAppContext:
    """挂载到各领域 APIRouter 的依赖容器，避免在 create_app 内堆叠千行嵌套闭包。"""

    service: AgentService
    model_label: str
    gateway: ModelGateway | None
    mcp_manager: McpClientLifecycle | None
    auth_service: AuthService | None
    enforce_auth: bool
    admin_email_set: frozenset[str]
    session_locks: SessionLockManager
    command_executor: CommandExecutor | None
    approval_broker: ApprovalBroker | None
    runner_registry: RunnerRegistry | None
    auth_rate_limiter: SlidingWindowRateLimiter | None = None
    registered_mcp_names: list[str] = field(default_factory=list)

    def enforce_auth_rate_limit(self, request: Request, *, bucket: str) -> None:
        """按真实客户端 IP 限流认证与验证码接口，超限时抛出 429 并附带 Retry-After。"""
        if self.auth_rate_limiter is None:
            return
        client_ip = extract_client_ip(request)
        allowed, retry_after = self.auth_rate_limiter.check(bucket=bucket, client_ip=client_ip)
        if not allowed:
            raise ApiError(
                429,
                f"请求过于频繁，请在 {retry_after} 秒后再试。",
                code="RATE_LIMITED",
                headers={"Retry-After": str(retry_after)},
            )

    def is_admin_account(self, user: UserAccount | None) -> bool:
        if not self.enforce_auth:
            return True
        if isinstance(user, UserAccount):
            return user.email.strip().lower() in self.admin_email_set
        return False

    def active_user_id(self, request: Request) -> str:
        """解析当前请求的不可变租户 ID：已登录返回 user.id；本地单人模式回退 service.user_id。"""
        current = getattr(request.state, "user", None)
        if isinstance(current, UserAccount):
            return current.id
        return self.service.user_id

    def is_admin(self, request: Request) -> bool:
        """本地未开启鉴权默认视为管理员；开启鉴权后仅邮箱命中 ADMIN_EMAILS 为管理员。"""
        return self.is_admin_account(getattr(request.state, "user", None))

    def require_admin(self, request: Request) -> None:
        if not self.is_admin(request):
            raise ApiError(403, "仅管理员可执行该操作。", code="ADMIN_REQUIRED")

    def require_auth_service(self) -> AuthService:
        if self.auth_service is None:
            raise ApiError(
                503,
                "当前服务尚未启用用户认证模块（请配置 POSTGRES_URL 与 AUTH_ENABLED=true）。",
                code="AUTH_DISABLED",
            )
        return self.auth_service

    async def require_current_user(self, request: Request) -> UserAccount:
        svc = self.require_auth_service()
        existing = getattr(request.state, "user", None)
        if isinstance(existing, UserAccount):
            return existing
        auth_header = request.headers.get("authorization", "").strip()
        parts = auth_header.split(" ", 1)
        token = parts[1].strip() if len(parts) == 2 and parts[0].lower() == "bearer" else ""
        return await svc.verify_token(token)

    def enrich_token_pair(self, pair: AuthTokenPair) -> AuthTokenPair:
        is_admin = (not self.enforce_auth) or (pair.user.email.strip().lower() in self.admin_email_set)
        return pair.model_copy(
            update={"user": pair.user.model_copy(update={"is_admin": is_admin})}
        )

    async def get_session_safe(self, session_id: str, *, user_id: str) -> Session | None:
        try:
            session = await self.service.get_session(session_id, user_id=user_id)
        except ValueError:
            if not NEW_SESSION_ID.fullmatch(session_id):
                return None
            raise
        return session if session is not None and session.id == session_id else None

    async def validate_user_file_ids(self, file_ids: list[str], *, user_id: str) -> list[str]:
        clean_ids: list[str] = []
        seen: set[str] = set()
        for raw in file_ids:
            fid = str(raw or "").strip()
            if fid and fid not in seen:
                seen.add(fid)
                clean_ids.append(fid)
        if not clean_ids:
            return []
        if self.service.file_storage is None:
            raise ApiError(503, "当前服务未启用文件存储。")
        for fid in clean_ids:
            meta = await self.service.file_storage.get_meta(fid, user_id=user_id)
            if meta is None:
                raise ApiError(404, "文件不存在。")
        return clean_ids

    @staticmethod
    def format_sse(event_name: str, data: dict[str, Any]) -> bytes:
        return f"event: {event_name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode("utf-8")

    @staticmethod
    def resolve_public_base_url(request: Request) -> str:
        """结合反代转发头（X-Forwarded-Proto / CF-Visitor）解析对外可访问的基准 URL。"""
        base = str(request.base_url).rstrip("/")
        fwd_proto = (request.headers.get("x-forwarded-proto") or "").split(",", 1)[0].strip().lower()
        if not fwd_proto:
            cf_visitor = (request.headers.get("cf-visitor") or "").strip()
            if '"https"' in cf_visitor.lower():
                fwd_proto = "https"
        if fwd_proto == "https" and base.startswith("http://"):
            return "https://" + base[len("http://") :]
        return base

    @staticmethod
    async def iter_with_sse_keepalive(
        source: AsyncIterator[dict[str, Any]],
        *,
        interval_seconds: float = 20.0,
    ) -> AsyncIterator[dict[str, Any] | None]:
        """在单一协程上下文内消费底层异步生成器，空闲超过 interval_seconds 时产出 None 发送 `: keepalive`。"""
        queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue(maxsize=1)

        async def _producer() -> None:
            try:
                async for item in source:
                    await queue.put(("item", item))
            except asyncio.CancelledError:
                raise
            except BaseException as exc:  # noqa: BLE001
                await queue.put(("error", exc))
            else:
                await queue.put(("done", None))
            finally:
                aclose = getattr(source, "aclose", None)
                if callable(aclose):
                    try:
                        await aclose()
                    except Exception:  # noqa: BLE001
                        pass

        producer_task = asyncio.create_task(_producer())
        try:
            while True:
                try:
                    kind, payload = await asyncio.wait_for(queue.get(), timeout=interval_seconds)
                except asyncio.TimeoutError:
                    yield None
                    continue
                if kind == "item":
                    yield payload
                elif kind == "done":
                    break
                elif kind == "error":
                    raise payload
        finally:
            if not producer_task.done():
                producer_task.cancel()
            try:
                await producer_task
            except asyncio.CancelledError:
                pass
