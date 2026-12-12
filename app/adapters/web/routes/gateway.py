"""健康探针、系统状态与统一模型网关路由（/api/health、/api/status、/api/v1/*、/v1/chat/completions）。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

from app.adapters.gateway import GatewayError, ModelDescriptor
from app.domain import PublicUser, UserAccount

from ..context import WebAppContext
from ..schemas import (
    AddModelRequest,
    ApiError,
    DeleteModelResponse,
    GatewayModelsResponse,
    GatewayUsageResponse,
    StatusResponse,
)


def build_gateway_router(ctx: WebAppContext) -> APIRouter:
    router = APIRouter()

    @router.get("/api/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @router.get("/health/live")
    async def health_live() -> dict[str, str]:
        return {"service_id": "myagent-gateway", "status": "ok", "version": "0.1.0"}

    @router.get("/health/ready")
    async def health_ready() -> JSONResponse:
        provider_ready = ctx.gateway.is_ready if ctx.gateway is not None else True
        return JSONResponse(
            status_code=200 if provider_ready else 503,
            content={
                "status": "ready" if provider_ready else "not_ready",
                "provider_configured": provider_ready,
                "provider_called": False,
            },
        )

    @router.get("/api/status", response_model=StatusResponse)
    async def get_status(request: Request) -> StatusResponse:
        models = ctx.gateway.list_models() if ctx.gateway is not None else []
        default_provider = ctx.gateway.default_provider if ctx.gateway is not None else "default"
        current = getattr(request.state, "user", None)
        admin_flag = ctx.is_admin(request)
        uid = ctx.active_user_id(request)
        shell_caps: dict[str, Any] = {}
        if ctx.command_executor is not None:
            shell_caps = await ctx.command_executor.probe_capabilities(user_id=uid, is_admin=admin_flag)
        return StatusResponse(
            model=ctx.model_label,
            offline=ctx.model_label.startswith("mock/offline"),
            user_id=current.username if isinstance(current, UserAccount) else ctx.service.user_id,
            default_provider=default_provider,
            models=models,
            auth_enabled=ctx.auth_service is not None,
            auth_required=ctx.enforce_auth,
            invite_code_required=bool(ctx.auth_service and ctx.auth_service.invite_code_required),
            is_admin=admin_flag,
            current_user=(
                PublicUser.from_account(current, is_admin=admin_flag)
                if isinstance(current, UserAccount)
                else None
            ),
            shell_capabilities=shell_caps,
        )

    @router.get("/api/v1/models", response_model=GatewayModelsResponse)
    async def gateway_models() -> GatewayModelsResponse:
        models = ctx.gateway.list_models() if ctx.gateway is not None else []
        return GatewayModelsResponse(models=models)

    @router.post("/api/v1/models", response_model=ModelDescriptor, status_code=201)
    async def gateway_add_model(request: Request, payload: AddModelRequest) -> ModelDescriptor:
        ctx.require_admin(request)
        if ctx.gateway is None:
            raise GatewayError(503, "MODEL_UNAVAILABLE", "当前服务未挂载 ModelGateway。")
        return ctx.gateway.add_model(
            provider=payload.provider,
            model=payload.model,
            name=payload.name,
            vendor_label=payload.vendor_label,
            base_url=payload.base_url,
            api_key=payload.api_key,
        )

    @router.delete("/api/v1/models/{model_id:path}", response_model=DeleteModelResponse)
    async def gateway_delete_model(request: Request, model_id: str) -> DeleteModelResponse:
        ctx.require_admin(request)
        if ctx.gateway is None:
            raise GatewayError(503, "MODEL_UNAVAILABLE", "当前服务未挂载 ModelGateway。")
        removed = ctx.gateway.delete_model(model_id)
        if not removed:
            raise ApiError(404, "未找到对应的自定义模型（内置 .env 模型不可删除）。")
        return DeleteModelResponse(deleted=True, id=model_id)

    @router.get("/api/v1/usage", response_model=GatewayUsageResponse)
    async def gateway_usage(
        request: Request,
        after: int = Query(default=0, ge=0, description="增量游标，只返回 cursor > after 的记录"),
        limit: int = Query(default=100, ge=1, le=500),
    ) -> GatewayUsageResponse:
        ctx.require_admin(request)
        if ctx.gateway is None:
            return GatewayUsageResponse(items=[], next_cursor=after)
        items = await ctx.gateway.usage_store.rows(after=after, limit=limit)
        next_cursor = items[-1].cursor if items else after
        return GatewayUsageResponse(items=items, next_cursor=next_cursor)

    @router.post("/v1/chat/completions")
    async def gateway_chat_completions(request: Request) -> JSONResponse:
        if ctx.gateway is None:
            raise GatewayError(503, "MODEL_UNAVAILABLE", "当前服务未挂载 ModelGateway。")
        try:
            body: Any = await request.json()
        except ValueError as exc:
            raise GatewayError(422, "INVALID_REQUEST", "请求体必须是合法 JSON。") from exc
        if not isinstance(body, dict):
            raise GatewayError(422, "INVALID_REQUEST", "请求体必须是 JSON 对象。")

        data, resp_headers = await ctx.gateway.invoke_chat_passthrough(
            body,
            user_id=ctx.active_user_id(request),
            session_id=request.headers.get("X-MyAgent-Session-ID", ""),
            request_id=request.state.request_id,
        )
        return JSONResponse(content=data, headers=resp_headers)

    return router
