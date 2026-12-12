"""基于 FastAPI 的本地/服务器 Web 后端组合根：挂载中间件、静态资源、领域路由与 `/mcp` 端点。"""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncIterator, Iterable
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from starlette.routing import Route

from app.adapters.gateway import GatewayError, ModelGateway
from app.adapters.mcp import McpClientManager
from app.adapters.mcp_server import MyAgentMcpBundle, SessionLockManager, build_myagent_mcp_server
from app.adapters.review import ApprovalBroker
from app.adapters.tools import RunnerRegistry
from app.application import AgentService, AuthError, AuthService, CommandExecutor, McpClientLifecycle
from app.bootstrap import build_agent_service, build_auth_service
from app.config import Settings

from .context import MAX_BODY_BYTES, MAX_UPLOAD_BYTES, NEW_SESSION_ID, WebAppContext
from .rate_limit import SlidingWindowRateLimiter
from .routes import (
    build_auth_router,
    build_execution_router,
    build_files_router,
    build_gateway_router,
    build_sessions_router,
)
from .schemas import (
    ApiError,
    memory_item,
    session_detail,
    session_summary,
    side_chat_detail,
    side_chat_summary,
)

logger = logging.getLogger(__name__)

ASSET_DIR = Path(__file__).with_name("static").resolve()
STATIC_ASSETS: dict[str, tuple[str, str]] = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/chat.js": ("chat.js", "text/javascript; charset=utf-8"),
}
DOCS_PATHS = ("/docs", "/docs/oauth2-redirect", "/redoc", "/openapi.json")
MCP_PATHS = ("/mcp", "/mcp/")
PUBLIC_ASSET_PREFIXES = ("/js/", "/css/")
PUBLIC_PATHS: frozenset[str] = frozenset(
    {
        "/",
        "/styles.css",
        "/chat.js",
        "/favicon.ico",
        "/api/health",
        "/health/live",
        "/health/ready",
        "/api/status",
        "/api/auth/config",
        "/api/auth/send-code",
        "/api/auth/register",
        "/api/auth/login",
        "/api/auth/forgot-password",
        "/api/auth/reset-password",
        "/api/runner/script",
        *DOCS_PATHS,
        *MCP_PATHS,
    }
)


def build_local_hosts(host: str, port: int) -> set[str] | None:
    """仅监听本机回环地址时启用 Host/Origin 校验，防止跨站访问本地 Agent。"""
    normalized = host.strip().lower()
    if normalized not in ("127.0.0.1", "localhost"):
        return None
    hosts = {f"localhost:{port}", f"127.0.0.1:{port}"}
    if port == 80:
        hosts.update(("localhost", "127.0.0.1"))
    return hosts


def _resolve_static_subfile(subdir: str, filename: str) -> Path | None:
    """安全解析 static/<subdir>/<filename>，严防目录穿越。"""
    clean = (filename or "").strip()
    if not clean or "/" in clean or "\\" in clean or ".." in clean:
        return None
    base = (ASSET_DIR / subdir).resolve()
    target = (base / clean).resolve()
    try:
        if not target.is_relative_to(base):
            return None
    except ValueError:
        return None
    return target if target.is_file() else None


def create_app(
    service: AgentService,
    model_label: str,
    *,
    gateway: ModelGateway | None = None,
    allowed_hosts: set[str] | None = None,
    mcp_manager: McpClientLifecycle | None = None,
    mcp_auth_token: str = "",
    enable_mcp_server: bool = True,
    auth_service: AuthService | None = None,
    auth_required: bool = False,
    admin_emails: Iterable[str] = (),
    offline: bool = False,
    command_executor: CommandExecutor | None = None,
    approval_broker: ApprovalBroker | None = None,
    runner_registry: RunnerRegistry | None = None,
    docs_enabled: bool = True,
    auth_rate_limiter: SlidingWindowRateLimiter | None = None,
) -> FastAPI:
    """创建 FastAPI 应用实例，装配上下文、中间件、生命周期与各领域路由。"""
    active_gateway = gateway or (
        service.model_client if isinstance(service.model_client, ModelGateway) else None
    )
    active_mcp_manager = None if offline else mcp_manager
    active_command_executor = command_executor or getattr(service, "command_executor", None)
    active_approval_broker = approval_broker or getattr(service.tool_reviewer, "broker", None)
    active_runner_registry = runner_registry or getattr(active_command_executor, "runner_registry", None)
    enforce_auth = bool(auth_required and auth_service is not None)
    admin_email_set: frozenset[str] = frozenset(
        str(email).strip().lower() for email in admin_emails if str(email).strip()
    )
    active_rate_limiter = auth_rate_limiter if auth_rate_limiter is not None else SlidingWindowRateLimiter()

    ctx = WebAppContext(
        service=service,
        model_label=model_label,
        gateway=active_gateway,
        mcp_manager=active_mcp_manager,
        auth_service=auth_service,
        enforce_auth=enforce_auth,
        admin_email_set=admin_email_set,
        session_locks=SessionLockManager(),
        command_executor=active_command_executor,
        approval_broker=active_approval_broker,
        runner_registry=active_runner_registry,
        auth_rate_limiter=active_rate_limiter,
    )

    mcp_bundle: MyAgentMcpBundle | None = None
    if enable_mcp_server:
        try:
            mcp_bundle = build_myagent_mcp_server(
                service,
                auth_token=mcp_auth_token,
                jwt_verifier=auth_service.verify_token if auth_service is not None else None,
                admin_checker=ctx.is_admin_account,
                require_auth=enforce_auth,
                session_locks=ctx.session_locks,
            )
        except ImportError as exc:
            logger.warning("[MCP Server] 未安装官方 Python mcp 依赖，已跳过挂载 /mcp: %s", exc)

    @asynccontextmanager
    async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
        async with AsyncExitStack() as stack:
            if auth_service is not None:
                try:
                    await auth_service.startup()
                except Exception as exc:  # noqa: BLE001
                    if enforce_auth:
                        raise
                    logger.warning("[Auth] 初始化认证存储失败（当前未强制鉴权，已跳过）: %s", exc)
            if mcp_bundle is not None:
                await stack.enter_async_context(mcp_bundle.lifespan())
            if active_mcp_manager is not None:
                mcp_tools = await active_mcp_manager.startup()
                ctx.registered_mcp_names[:] = service.register_tools(mcp_tools)
            if active_command_executor is not None:
                try:
                    await active_command_executor.startup()
                except Exception as exc:  # noqa: BLE001
                    logger.warning("[Shell] 命令执行器初始化异常（已自动降级）: %s", exc)
            try:
                yield
            finally:
                if active_command_executor is not None:
                    try:
                        await active_command_executor.shutdown()
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("[Shell] 命令执行器关闭清理异常: %s", exc)
                if ctx.registered_mcp_names:
                    service.unregister_tools(ctx.registered_mcp_names)
                    ctx.registered_mcp_names.clear()
                if active_mcp_manager is not None:
                    await active_mcp_manager.shutdown()

    app = FastAPI(
        title="MyAgent API & Model Gateway",
        version="0.1.0",
        description=(
            "MyAgent 本地工作台后端：会话管理、工具审核、按用户/日期长期记忆与上下文压缩、"
            "命令沙箱与本地反向隧道、以及统一多模型网关、JWT 用户认证与标准 Streamable HTTP MCP Server (/mcp)。"
        ),
        docs_url="/docs" if docs_enabled else None,
        redoc_url="/redoc" if docs_enabled else None,
        openapi_url="/openapi.json" if docs_enabled else None,
        lifespan=_lifespan,
    )
    app.state.ctx = ctx
    app.state.service = service
    app.state.model_label = model_label
    app.state.gateway = active_gateway
    app.state.mcp_manager = active_mcp_manager
    app.state.mcp_bundle = mcp_bundle
    app.state.auth_service = auth_service
    app.state.auth_required = enforce_auth
    app.state.admin_emails = admin_email_set
    app.state.session_locks = ctx.session_locks
    app.state.command_executor = active_command_executor
    app.state.approval_broker = active_approval_broker
    app.state.runner_registry = active_runner_registry

    if mcp_bundle is not None:
        for mcp_path in MCP_PATHS:
            app.router.routes.append(
                Route(
                    mcp_path,
                    endpoint=mcp_bundle.asgi_app,
                    methods=["GET", "POST", "DELETE", "OPTIONS"],
                    include_in_schema=False,
                )
            )

    @app.exception_handler(GatewayError)
    async def _handle_gateway_error(request: Request, exc: GatewayError) -> JSONResponse:
        return JSONResponse(
            {
                "error": exc.message,
                "code": exc.code,
                "provider": exc.provider,
                "model": exc.model,
                "upstream_status": exc.upstream_status,
                "request_id": getattr(request.state, "request_id", ""),
            },
            status_code=exc.status,
        )

    @app.exception_handler(AuthError)
    async def _handle_auth_error(request: Request, exc: AuthError) -> JSONResponse:
        headers = {"WWW-Authenticate": "Bearer"} if exc.status_code == 401 else None
        return JSONResponse(
            {
                "error": exc.message,
                "code": exc.code,
                "request_id": getattr(request.state, "request_id", ""),
            },
            status_code=exc.status_code,
            headers=headers,
        )

    @app.exception_handler(ApiError)
    async def _handle_api_error(request: Request, exc: ApiError) -> JSONResponse:
        return JSONResponse(
            {
                "error": exc.message,
                "code": exc.code,
                "request_id": getattr(request.state, "request_id", ""),
            },
            status_code=exc.status_code,
            headers=exc.headers,
        )

    @app.exception_handler(HTTPException)
    async def _handle_http_exception(_request: Request, exc: HTTPException) -> JSONResponse:
        return JSONResponse({"error": str(exc.detail)}, status_code=exc.status_code)

    @app.exception_handler(RequestValidationError)
    async def _handle_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        logger.warning(
            "请求参数校验失败 (%s %s, content-type=%s): %s",
            request.method,
            request.url.path,
            request.headers.get("content-type"),
            exc.errors(),
        )
        return JSONResponse({"error": "请输入有效的消息内容。"}, status_code=400)

    @app.exception_handler(Exception)
    async def _handle_unexpected_error(_request: Request, exc: Exception) -> JSONResponse:
        logger.exception("Web 请求处理异常: %s", exc)
        return JSONResponse({"error": "读取失败，请稍后再试。"}, status_code=500)

    @app.middleware("http")
    async def _security_and_limits_middleware(request: Request, call_next) -> Response:
        req_id = request.headers.get("X-Request-ID") or uuid.uuid4().hex
        request.state.request_id = req_id
        path = request.url.path
        is_mcp_path = path in MCP_PATHS
        if not docs_enabled and path in DOCS_PATHS:
            return JSONResponse({"error": "Not Found", "request_id": req_id}, status_code=404)

        if allowed_hosts is not None:
            host = request.headers.get("host", "").lower()
            origin = request.headers.get("origin")
            valid_host = host in allowed_hosts
            valid_origin = True if is_mcp_path else (origin is None or origin in (f"http://{host}", f"https://{host}"))
            if not (valid_host and valid_origin):
                return JSONResponse({"error": "请从 MyAgent 的本地地址访问。"}, status_code=403)

        if request.method in ("POST", "PUT", "PATCH"):
            raw_len = request.headers.get("content-length")
            if raw_len is not None:
                try:
                    length = int(raw_len)
                except ValueError:
                    return JSONResponse({"error": "请求头 Content-Length 无效。"}, status_code=400)
                is_file_upload = request.method == "POST" and path == "/api/files"
                limit_bytes = MAX_UPLOAD_BYTES if is_file_upload else MAX_BODY_BYTES
                if length > limit_bytes:
                    msg = "上传文件大小超过 20 MB 上限。" if is_file_upload else "请求内容过长，请精简后再发送。"
                    return JSONResponse({"error": msg}, status_code=413)

        request.state.user = None
        if auth_service is not None and not is_mcp_path and request.method != "OPTIONS":
            auth_header = request.headers.get("authorization", "").strip()
            bearer_token = ""
            if auth_header:
                parts = auth_header.split(" ", 1)
                if len(parts) == 2 and parts[0].lower() == "bearer":
                    bearer_token = parts[1].strip()

            is_public = (path in PUBLIC_PATHS) or (
                request.method == "GET" and path.startswith(PUBLIC_ASSET_PREFIXES)
            )
            if enforce_auth and not is_public:
                if not bearer_token:
                    return JSONResponse(
                        {"error": "请先登录后再访问该功能。", "code": "TOKEN_MISSING", "request_id": req_id},
                        status_code=401,
                        headers={"WWW-Authenticate": "Bearer"},
                    )
                try:
                    request.state.user = await auth_service.verify_token(bearer_token)
                except AuthError as exc:
                    return JSONResponse(
                        {"error": exc.message, "code": exc.code, "request_id": req_id},
                        status_code=exc.status_code,
                        headers={"WWW-Authenticate": "Bearer"} if exc.status_code == 401 else None,
                    )
            elif bearer_token:
                try:
                    request.state.user = await auth_service.verify_token(bearer_token)
                except AuthError:
                    request.state.user = None

        response: Response = await call_next(request)
        response.headers.setdefault("X-Request-ID", req_id)
        response.headers.setdefault("Cache-Control", "no-store")
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        if is_mcp_path:
            response.headers.setdefault("X-Accel-Buffering", "no")
        if path not in DOCS_PATHS and not is_mcp_path:
            response.headers.setdefault(
                "Content-Security-Policy",
                "default-src 'self'; img-src 'self' blob: data:; frame-ancestors 'none'",
            )
        return response

    # ---- 前端静态资源与模块化 JS/CSS ----
    for route_path, (filename, media_type) in STATIC_ASSETS.items():

        def _make_static_handler(file_path: Path, content_type: str):
            async def _serve() -> FileResponse:
                if not file_path.exists():
                    raise ApiError(404, "找不到请求的页面。")
                return FileResponse(file_path, media_type=content_type)

            return _serve

        app.add_api_route(
            route_path,
            _make_static_handler(ASSET_DIR / filename, media_type),
            methods=["GET"],
            include_in_schema=False,
        )

    @app.get("/js/{filename}", include_in_schema=False)
    async def serve_js_module(filename: str) -> FileResponse:
        if not filename.endswith(".js"):
            raise ApiError(404, "找不到请求的脚本。")
        target = _resolve_static_subfile("js", filename)
        if target is None:
            raise ApiError(404, "找不到请求的脚本。")
        return FileResponse(target, media_type="text/javascript; charset=utf-8")

    @app.get("/css/{filename}", include_in_schema=False)
    async def serve_css_module(filename: str) -> FileResponse:
        if not filename.endswith(".css"):
            raise ApiError(404, "找不到请求的样式。")
        target = _resolve_static_subfile("css", filename)
        if target is None:
            raise ApiError(404, "找不到请求的样式。")
        return FileResponse(target, media_type="text/css; charset=utf-8")

    # ---- 挂载领域 APIRouter ----
    app.include_router(build_auth_router(ctx))
    app.include_router(build_gateway_router(ctx))
    app.include_router(build_sessions_router(ctx))
    app.include_router(build_files_router(ctx))
    app.include_router(build_execution_router(ctx))

    return app


def create_default_app() -> FastAPI:
    """供 `uvicorn app.adapters.web.server:create_default_app --factory` 直接启动的默认应用工厂。"""
    settings = Settings.from_env()
    service, model_label = build_agent_service(settings)
    auth_service = build_auth_service(settings)
    mcp_manager = McpClientManager(base_dir=Path(".data"), user_id=service.user_id)
    auth_rate_limiter = SlidingWindowRateLimiter(
        window_seconds=settings.web.auth_rate_limit_window_seconds,
        bucket_limits={
            "code": settings.web.auth_code_ip_limit,
            "submit": settings.web.auth_submit_ip_limit,
        },
    )
    return create_app(
        service,
        model_label,
        mcp_manager=mcp_manager,
        mcp_auth_token=settings.tools.myagent_mcp_token,
        auth_service=auth_service,
        auth_required=settings.auth.enabled,
        admin_emails=settings.auth.admin_emails,
        docs_enabled=settings.web.docs_enabled,
        auth_rate_limiter=auth_rate_limiter,
    )


__all__ = [
    "ApiError",
    "NEW_SESSION_ID",
    "build_local_hosts",
    "create_app",
    "create_default_app",
    "session_summary",
    "session_detail",
    "memory_item",
    "side_chat_summary",
    "side_chat_detail",
]
