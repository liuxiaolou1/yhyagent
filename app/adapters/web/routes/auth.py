"""用户认证路由：邮箱验证码注册、登录、找回密码、修改密码与退出登录。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Query, Request

from app.domain import AuthTokenPair, PublicUser, UserAccount, VerificationPurpose

from ..context import WebAppContext
from ..schemas import (
    AuthConfigResponse,
    ChangePasswordRequest,
    CreateInviteCodeRequest,
    ForgotPasswordRequest,
    InviteCodeItemResponse,
    InviteCodeListResponse,
    LoginRequest,
    RegisterRequest,
    ResetPasswordRequest,
    SendCodeRequest,
    invite_code_item,
)


def build_auth_router(ctx: WebAppContext) -> APIRouter:
    router = APIRouter()

    @router.get("/api/auth/config", response_model=AuthConfigResponse)
    async def get_auth_config() -> AuthConfigResponse:
        return AuthConfigResponse(
            auth_enabled=ctx.auth_service is not None,
            auth_required=ctx.enforce_auth,
            invite_code_required=bool(ctx.auth_service and ctx.auth_service.invite_code_required),
        )

    @router.post("/api/auth/send-code")
    async def auth_send_code(request: Request, payload: SendCodeRequest) -> dict[str, Any]:
        ctx.enforce_auth_rate_limit(request, bucket="code")
        svc = ctx.require_auth_service()
        purpose = (
            VerificationPurpose.RESET_PASSWORD
            if payload.purpose == "reset_password"
            else VerificationPurpose.REGISTER
        )
        return await svc.send_verification_code(
            email=payload.email,
            purpose=purpose,
            invite_code=payload.invite_code,
        )

    @router.post("/api/auth/register", response_model=AuthTokenPair, status_code=201)
    async def auth_register(request: Request, payload: RegisterRequest) -> AuthTokenPair:
        ctx.enforce_auth_rate_limit(request, bucket="submit")
        svc = ctx.require_auth_service()
        pair = await svc.register(
            username=payload.username,
            email=payload.email,
            password=payload.password,
            code=payload.code,
            invite_code=payload.invite_code,
        )
        return ctx.enrich_token_pair(pair)

    @router.post("/api/auth/login", response_model=AuthTokenPair)
    async def auth_login(request: Request, payload: LoginRequest) -> AuthTokenPair:
        ctx.enforce_auth_rate_limit(request, bucket="submit")
        svc = ctx.require_auth_service()
        pair = await svc.login(username=payload.username, password=payload.password)
        return ctx.enrich_token_pair(pair)

    @router.post("/api/auth/forgot-password")
    async def auth_forgot_password(request: Request, payload: ForgotPasswordRequest) -> dict[str, Any]:
        ctx.enforce_auth_rate_limit(request, bucket="code")
        svc = ctx.require_auth_service()
        return await svc.send_verification_code(
            email=payload.email,
            purpose=VerificationPurpose.RESET_PASSWORD,
        )

    @router.post("/api/auth/reset-password")
    async def auth_reset_password(request: Request, payload: ResetPasswordRequest) -> dict[str, Any]:
        ctx.enforce_auth_rate_limit(request, bucket="submit")
        svc = ctx.require_auth_service()
        return await svc.reset_password(
            email=payload.email,
            code=payload.code,
            new_password=payload.new_password,
        )

    @router.get("/api/auth/me", response_model=PublicUser)
    async def auth_me(request: Request) -> PublicUser:
        user = await ctx.require_current_user(request)
        return PublicUser.from_account(user, is_admin=ctx.is_admin_account(user))

    @router.post("/api/auth/change-password", response_model=AuthTokenPair)
    async def auth_change_password(request: Request, payload: ChangePasswordRequest) -> AuthTokenPair:
        svc = ctx.require_auth_service()
        user = await ctx.require_current_user(request)
        pair = await svc.change_password(
            user_id=user.id,
            old_password=payload.old_password,
            new_password=payload.new_password,
        )
        return ctx.enrich_token_pair(pair)

    @router.post("/api/auth/logout")
    async def auth_logout(request: Request) -> dict[str, Any]:
        svc = ctx.require_auth_service()
        user = await ctx.require_current_user(request)
        return await svc.logout(user_id=user.id)

    @router.get("/api/auth/invite-codes", response_model=InviteCodeListResponse)
    async def list_invite_codes(
        request: Request,
        limit: int = Query(default=100, ge=1, le=500),
    ) -> InviteCodeListResponse:
        svc = ctx.require_auth_service()
        if ctx.enforce_auth:
            await ctx.require_current_user(request)
        ctx.require_admin(request)
        items = await svc.list_invite_codes(limit=limit)
        return InviteCodeListResponse(items=[invite_code_item(item) for item in items])

    @router.post("/api/auth/invite-codes", response_model=InviteCodeItemResponse, status_code=201)
    async def create_invite_code(
        request: Request,
        payload: CreateInviteCodeRequest,
    ) -> InviteCodeItemResponse:
        svc = ctx.require_auth_service()
        user = getattr(request.state, "user", None)
        if ctx.enforce_auth:
            user = await ctx.require_current_user(request)
        ctx.require_admin(request)
        actor = user.username if isinstance(user, UserAccount) else "admin"
        created = await svc.generate_invite_code(
            created_by=actor,
            max_uses=payload.max_uses,
            expires_in_days=payload.expires_in_days,
            note=payload.note,
            custom_code=payload.code,
        )
        return invite_code_item(created)

    @router.post("/api/auth/invite-codes/{invite_id}/revoke", response_model=InviteCodeItemResponse)
    async def revoke_invite_code(request: Request, invite_id: str) -> InviteCodeItemResponse:
        svc = ctx.require_auth_service()
        if ctx.enforce_auth:
            await ctx.require_current_user(request)
        ctx.require_admin(request)
        revoked = await svc.revoke_invite_code(invite_id)
        return invite_code_item(revoked)

    return router
