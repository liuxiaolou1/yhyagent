"""会话对话（含 SSE 流式）、侧边追问分支、快照回滚、扩展预算与长期记忆路由。"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, Query, Request
from fastapi.responses import StreamingResponse

from app.adapters.gateway import GatewayError
from app.domain import (
    CommandPermissionMode,
    ContextUsageReport,
    CustomizationBudgetReport,
    ExecutionTarget,
    MemoryScope,
)

from ..context import NEW_SESSION_ID, WebAppContext
from ..schemas import (
    ApiError,
    CancelSteerResponse,
    DeleteSideChatResponse,
    MemoryItemResponse,
    MemoryListResponse,
    RememberRequest,
    RollbackRequest,
    SendMessageRequest,
    SessionArtifactsResponse,
    SessionDetailResponse,
    SessionSummaryResponse,
    SideChatDetailResponse,
    SideChatRequest,
    SideChatSummaryResponse,
    SteerMessageRequest,
    SteerMessageResponse,
    collect_session_artifacts,
    memory_item,
    session_detail,
    session_summary,
    side_chat_detail,
    side_chat_summary,
)

logger = logging.getLogger(__name__)


def build_sessions_router(ctx: WebAppContext) -> APIRouter:
    router = APIRouter()

    @router.get("/api/sessions", response_model=list[SessionSummaryResponse])
    async def list_sessions(request: Request) -> list[SessionSummaryResponse]:
        uid = ctx.active_user_id(request)
        sessions = await ctx.service.list_sessions(user_id=uid)
        return [session_summary(s) for s in sessions]

    @router.get("/api/sessions/{session_id}", response_model=SessionDetailResponse)
    async def get_session(request: Request, session_id: str) -> SessionDetailResponse:
        uid = ctx.active_user_id(request)
        session = await ctx.get_session_safe(session_id, user_id=uid)
        if session is None:
            raise ApiError(404, "会话不存在。")
        return session_detail(session)

    @router.get("/api/sessions/{session_id}/artifacts", response_model=SessionArtifactsResponse)
    async def get_session_artifacts(request: Request, session_id: str) -> SessionArtifactsResponse:
        uid = ctx.active_user_id(request)
        session = await ctx.get_session_safe(session_id, user_id=uid)
        if session is None:
            raise ApiError(404, "会话不存在。")
        artifacts = collect_session_artifacts(session)
        changes = list(session.file_changes)
        return SessionArtifactsResponse(
            session_id=session.id,
            artifacts=artifacts,
            artifact_count=len(artifacts),
            total_added=sum(c.added_lines for c in changes),
            total_removed=sum(c.removed_lines for c in changes),
            change_count=len(changes),
            changes=changes,
        )

    @router.get("/api/sessions/{session_id}/context-usage", response_model=ContextUsageReport)
    async def get_session_context_usage(
        request: Request,
        session_id: str,
        model: str | None = Query(default=None, description="可选指定模型名以计算参考上下文窗口占比"),
    ) -> ContextUsageReport:
        uid = ctx.active_user_id(request)
        admin = ctx.is_admin(request)
        session = await ctx.get_session_safe(session_id, user_id=uid)
        if session is None:
            raise ApiError(404, "会话不存在。")
        try:
            return await ctx.service.get_context_usage(session.id, model=model, user_id=uid, is_admin=admin)
        except KeyError as exc:
            raise ApiError(404, "会话不存在。") from exc

    @router.post("/api/sessions/{session_id}/messages", response_model=SessionDetailResponse)
    async def post_message(request: Request, session_id: str, payload: SendMessageRequest) -> SessionDetailResponse:
        uid = ctx.active_user_id(request)
        admin = ctx.is_admin(request)
        prompt = payload.content.strip()
        file_ids = await ctx.validate_user_file_ids(payload.file_ids, user_id=uid)
        if not prompt and not file_ids:
            raise ApiError(400, "请输入有效的消息内容。")
        if not prompt and file_ids:
            prompt = "请查看并分析我上传的附件。"

        if not NEW_SESSION_ID.fullmatch(session_id) and await ctx.get_session_safe(session_id, user_id=uid) is None:
            raise ApiError(400, "会话标识无效。")

        if await ctx.service.session_owned_by_other(session_id, user_id=uid):
            raise ApiError(404, "会话不存在。")

        if ctx.gateway is not None:
            ctx.gateway.resolve_target(payload.provider, payload.model)

        lock = ctx.session_locks.lock_for(f"main:{uid}:{session_id or 'new'}")
        if lock.locked():
            raise ApiError(409, "当前会话正在处理上一条消息，请稍后发送。")

        async with lock:
            existing_before = await ctx.get_session_safe(session_id, user_id=uid)
            prev_msg_count = len(existing_before.messages) if existing_before else 0
            try:
                result = await ctx.service.run_turn(
                    prompt,
                    session_id=session_id,
                    provider=payload.provider,
                    model=payload.model,
                    user_id=uid,
                    is_admin=admin,
                    file_ids=file_ids,
                    enable_thinking=payload.enable_thinking,
                    execution_target=ExecutionTarget(payload.execution_target) if payload.execution_target else None,
                    command_mode=CommandPermissionMode(payload.command_mode) if payload.command_mode else None,
                )
                session = await ctx.service.get_session(result.session_id, user_id=uid)
            except GatewayError:
                current = await ctx.get_session_safe(session_id, user_id=uid)
                if (
                    current is not None
                    and len(current.messages) == prev_msg_count + 1
                    and current.snapshots
                ):
                    await ctx.service.rollback_session(session_id, current.snapshots[-1].id, user_id=uid)
                raise
            except Exception as exc:
                logger.exception("处理会话消息失败: %s", exc)
                raise ApiError(502, "本轮处理未完成，请检查模型连接后重试。") from exc

        if session is None:
            raise ApiError(500, "处理完成后未找到会话。")
        return session_detail(session)

    @router.post("/api/sessions/{session_id}/messages/stream")
    async def post_message_stream(request: Request, session_id: str, payload: SendMessageRequest) -> StreamingResponse:
        uid = ctx.active_user_id(request)
        admin = ctx.is_admin(request)
        prompt = payload.content.strip()
        file_ids = await ctx.validate_user_file_ids(payload.file_ids, user_id=uid)
        if not prompt and not file_ids:
            raise ApiError(400, "请输入有效的消息内容。")
        if not prompt and file_ids:
            prompt = "请查看并分析我上传的附件。"

        if not NEW_SESSION_ID.fullmatch(session_id) and await ctx.get_session_safe(session_id, user_id=uid) is None:
            raise ApiError(400, "会话标识无效。")

        if await ctx.service.session_owned_by_other(session_id, user_id=uid):
            raise ApiError(404, "会话不存在。")

        if ctx.gateway is not None:
            ctx.gateway.resolve_target(payload.provider, payload.model)

        lock = ctx.session_locks.lock_for(f"main:{uid}:{session_id or 'new'}")
        if lock.locked():
            raise ApiError(409, "当前会话正在处理上一条消息，请稍后发送。")
        await lock.acquire()
        ctx.service.steer_broker.register_active(uid, session_id)

        async def _event_generator() -> AsyncIterator[bytes]:
            try:
                existing_before = await ctx.get_session_safe(session_id, user_id=uid)
                prev_msg_count = len(existing_before.messages) if existing_before else 0
                try:
                    async for item in ctx.iter_with_sse_keepalive(
                        ctx.service.run_turn_stream(
                            prompt,
                            session_id=session_id,
                            provider=payload.provider,
                            model=payload.model,
                            user_id=uid,
                            is_admin=admin,
                            file_ids=file_ids,
                            enable_thinking=payload.enable_thinking,
                            execution_target=ExecutionTarget(payload.execution_target) if payload.execution_target else None,
                            command_mode=CommandPermissionMode(payload.command_mode) if payload.command_mode else None,
                        )
                    ):
                        if await request.is_disconnected():
                            break
                        if item is None:
                            yield b": keepalive\n\n"
                            continue
                        ev_name = item["event"]
                        ev_data = item["data"]
                        if ev_name == "done":
                            final_session = await ctx.service.get_session(ev_data["session_id"], user_id=uid)
                            if final_session is None:
                                yield ctx.format_sse(
                                    "error",
                                    {"error": "处理完成后未找到会话。", "code": "SESSION_MISSING", "status": 500},
                                )
                                return
                            yield ctx.format_sse("done", session_detail(final_session).model_dump(mode="json"))
                        else:
                            yield ctx.format_sse(ev_name, ev_data)
                except GatewayError as exc:
                    current = await ctx.get_session_safe(session_id, user_id=uid)
                    if (
                        current is not None
                        and len(current.messages) == prev_msg_count + 1
                        and current.snapshots
                    ):
                        await ctx.service.rollback_session(session_id, current.snapshots[-1].id, user_id=uid)
                    yield ctx.format_sse(
                        "error",
                        {
                            "error": exc.message,
                            "code": exc.code,
                            "provider": exc.provider,
                            "model": exc.model,
                            "status": exc.status,
                        },
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    logger.exception("流式处理会话消息失败: %s", exc)
                    yield ctx.format_sse(
                        "error",
                        {
                            "error": "本轮处理未完成，请检查模型连接后重试。",
                            "code": "STREAM_ERROR",
                            "status": 502,
                        },
                    )
            finally:
                ctx.service.steer_broker.unregister_active(uid, session_id)
                if ctx.approval_broker is not None:
                    ctx.approval_broker.cancel_session(session_id)
                if lock.locked():
                    lock.release()

        return StreamingResponse(
            _event_generator(),
            media_type="text/event-stream; charset=utf-8",
            headers={
                "Cache-Control": "no-cache, no-store",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @router.post("/api/sessions/{session_id}/steer", response_model=SteerMessageResponse)
    async def steer_session(
        request: Request,
        session_id: str,
    ) -> SteerMessageResponse:
        """向正在运行中的流式会话投递实时插话引导消息（不获取 per-session 执行锁）。"""
        raw_body = await request.body()
        try:
            parsed = json.loads(raw_body.decode("utf-8")) if raw_body else {}
            if not isinstance(parsed, dict):
                raise ValueError("JSON body must be an object")
            payload = SteerMessageRequest.model_validate(parsed)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "[Steer] 解析引导消息体失败 (session=%s, content-type=%s): %s",
                session_id,
                request.headers.get("content-type"),
                exc,
            )
            raise ApiError(400, "请输入有效的引导内容。") from exc

        uid = ctx.active_user_id(request)
        if not NEW_SESSION_ID.fullmatch(session_id):
            raise ApiError(404, "会话不存在。")
        if await ctx.service.session_owned_by_other(session_id, user_id=uid):
            raise ApiError(404, "会话不存在。")

        is_active = ctx.service.steer_broker.is_active(uid, session_id)
        if not is_active and await ctx.get_session_safe(session_id, user_id=uid) is None:
            raise ApiError(404, "会话不存在。")

        message = payload.message.strip()
        file_ids = await ctx.validate_user_file_ids(payload.file_ids, user_id=uid)
        if not message and not file_ids:
            raise ApiError(400, "请输入有效的引导内容。")
        if not message and file_ids:
            message = "请查看并分析我补充上传的附件。"

        attachments = await ctx.service.resolve_user_attachments(file_ids, user_id=uid) if file_ids else []
        steer = ctx.service.steer_broker.enqueue(uid, session_id, message, file_ids=file_ids)
        if steer is None:
            return SteerMessageResponse(queued=False, reason="idle")

        pending = ctx.service.steer_broker.list_pending(uid, session_id)
        position = next((idx + 1 for idx, item in enumerate(pending) if item.id == steer.id), max(1, len(pending)))
        return SteerMessageResponse(
            queued=True,
            steer_id=steer.id,
            position=position,
            message=steer.message,
            attachments=attachments,
        )

    @router.delete("/api/sessions/{session_id}/steer/{steer_id}", response_model=CancelSteerResponse)
    async def cancel_steer_message(
        request: Request,
        session_id: str,
        steer_id: str,
    ) -> CancelSteerResponse:
        """撤回尚未被消费的排队引导消息（不获取 per-session 执行锁）。"""
        uid = ctx.active_user_id(request)
        if not NEW_SESSION_ID.fullmatch(session_id):
            raise ApiError(404, "会话不存在。")
        if await ctx.service.session_owned_by_other(session_id, user_id=uid):
            raise ApiError(404, "会话不存在。")

        is_active = ctx.service.steer_broker.is_active(uid, session_id)
        if not is_active and await ctx.get_session_safe(session_id, user_id=uid) is None:
            raise ApiError(404, "会话不存在。")

        cancelled = ctx.service.steer_broker.cancel(uid, session_id, steer_id)
        return CancelSteerResponse(cancelled=cancelled, steer_id=steer_id)

    @router.get("/api/sessions/{session_id}/side-chats", response_model=list[SideChatSummaryResponse])
    async def list_side_chats(request: Request, session_id: str) -> list[SideChatSummaryResponse]:
        uid = ctx.active_user_id(request)
        if await ctx.service.session_owned_by_other(session_id, user_id=uid):
            raise ApiError(404, "会话不存在。")
        items = await ctx.service.list_side_chats(session_id, user_id=uid)
        return [side_chat_summary(item) for item in items]

    @router.get("/api/side-chats/{side_id}", response_model=SideChatDetailResponse)
    async def get_side_chat(request: Request, side_id: str) -> SideChatDetailResponse:
        uid = ctx.active_user_id(request)
        if not NEW_SESSION_ID.fullmatch(side_id):
            raise ApiError(404, "侧边分支不存在。")
        item = await ctx.service.get_side_chat(side_id, user_id=uid)
        if item is None:
            raise ApiError(404, "侧边分支不存在。")
        return side_chat_detail(item)

    @router.delete("/api/side-chats/{side_id}", response_model=DeleteSideChatResponse)
    async def delete_side_chat(request: Request, side_id: str) -> DeleteSideChatResponse:
        uid = ctx.active_user_id(request)
        if not NEW_SESSION_ID.fullmatch(side_id):
            raise ApiError(404, "侧边分支不存在。")
        removed = await ctx.service.delete_side_chat(side_id, user_id=uid)
        if not removed:
            raise ApiError(404, "侧边分支不存在。")
        return DeleteSideChatResponse(deleted=True, id=side_id)

    @router.post("/api/side-chat/stream")
    async def side_chat_stream(request: Request, payload: SideChatRequest) -> StreamingResponse:
        """独立的侧边追问（Side Question / /btw）SSE 接口。"""
        uid = ctx.active_user_id(request)
        admin = ctx.is_admin(request)
        question = payload.question.strip()
        if not question:
            raise ApiError(400, "请输入要追问的内容。")

        clean_side_id = (payload.side_id or "").strip() or None
        if clean_side_id is not None and not NEW_SESSION_ID.fullmatch(clean_side_id):
            raise ApiError(400, "侧边分支标识无效。")

        if payload.session_id and await ctx.service.session_owned_by_other(payload.session_id, user_id=uid):
            raise ApiError(404, "会话不存在。")
        if clean_side_id and await ctx.service.side_chat_owned_by_other(clean_side_id, user_id=uid):
            raise ApiError(404, "侧边分支不存在。")
        side_file_ids = await ctx.validate_user_file_ids(payload.file_ids, user_id=uid)

        if ctx.gateway is not None:
            ctx.gateway.resolve_target(payload.provider, payload.model)

        lock = ctx.session_locks.lock_for(f"side:{uid}:{clean_side_id or payload.session_id or 'new'}")
        if lock.locked():
            raise ApiError(409, "侧边追问正在处理上一条消息，请稍后发送。")
        await lock.acquire()

        seed_history = [(turn.role, turn.content) for turn in payload.history[-20:]]

        async def _side_generator() -> AsyncIterator[bytes]:
            try:
                active_side_id = clean_side_id
                existing_before = (
                    await ctx.service.get_side_chat(clean_side_id, user_id=uid)
                    if clean_side_id
                    else None
                )
                prev_msg_count = len(existing_before.messages) if existing_before else 0
                try:
                    async for item in ctx.iter_with_sse_keepalive(
                        ctx.service.run_side_turn_stream(
                            question,
                            parent_session_id=payload.session_id,
                            side_id=clean_side_id,
                            quote=payload.quote,
                            file_ids=side_file_ids,
                            seed_history=seed_history,
                            provider=payload.provider,
                            model=payload.model,
                            user_id=uid,
                            is_admin=admin,
                            enable_thinking=payload.enable_thinking,
                        )
                    ):
                        if await request.is_disconnected():
                            break
                        if item is None:
                            yield b": keepalive\n\n"
                            continue
                        ev_name = item["event"]
                        ev_data = item["data"]
                        if ev_name == "session":
                            active_side_id = ev_data.get("side_id") or active_side_id
                            yield ctx.format_sse(ev_name, ev_data)
                        elif ev_name == "done":
                            saved = await ctx.service.get_side_chat(ev_data["side_id"], user_id=uid)
                            done_payload: dict[str, Any] = {
                                "reply": ev_data.get("reply", ""),
                                "model_name": ev_data.get("model_name") or ctx.model_label,
                                "side_id": ev_data["side_id"],
                                "parent_session_id": ev_data["parent_session_id"],
                            }
                            if saved is not None:
                                done_payload.update(side_chat_detail(saved).model_dump(mode="json"))
                            yield ctx.format_sse("done", done_payload)
                        else:
                            yield ctx.format_sse(ev_name, ev_data)
                except ValueError as exc:
                    yield ctx.format_sse("error", {"error": str(exc), "code": "INVALID_SIDE_CHAT", "status": 400})
                except GatewayError as exc:
                    if active_side_id and ctx.service.side_chat_store is not None:
                        current = await ctx.service.get_side_chat(active_side_id, user_id=uid)
                        if current is not None and len(current.messages) == prev_msg_count + 1:
                            if prev_msg_count == 0 and existing_before is None:
                                await ctx.service.delete_side_chat(active_side_id, user_id=uid)
                            else:
                                current.messages = current.messages[:prev_msg_count]
                                await ctx.service.side_chat_store.save(current)
                    yield ctx.format_sse(
                        "error",
                        {
                            "error": exc.message,
                            "code": exc.code,
                            "provider": exc.provider,
                            "model": exc.model,
                            "status": exc.status,
                        },
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    logger.exception("侧边追问处理失败: %s", exc)
                    yield ctx.format_sse(
                        "error",
                        {
                            "error": "侧边追问处理未完成，请稍后重试。",
                            "code": "SIDE_CHAT_ERROR",
                            "status": 502,
                        },
                    )
            finally:
                if lock.locked():
                    lock.release()

        return StreamingResponse(
            _side_generator(),
            media_type="text/event-stream; charset=utf-8",
            headers={
                "Cache-Control": "no-cache, no-store",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @router.post("/api/sessions/{session_id}/rollback", response_model=SessionDetailResponse)
    async def rollback_session(request: Request, session_id: str, payload: RollbackRequest) -> SessionDetailResponse:
        uid = ctx.active_user_id(request)
        snapshot_id = payload.snapshot_id.strip()
        if not snapshot_id:
            raise ApiError(400, "请指定要回滚的快照 ID。")
        if await ctx.service.session_owned_by_other(session_id, user_id=uid):
            raise ApiError(404, "会话不存在。")

        lock = ctx.session_locks.lock_for(f"main:{uid}:{session_id}")
        if lock.locked():
            raise ApiError(409, "当前会话正在处理消息，请稍后再回滚。")

        async with lock:
            try:
                await ctx.service.rollback_session(session_id, snapshot_id, user_id=uid)
            except KeyError as exc:
                raise ApiError(404, str(exc.args[0]) if exc.args else "会话或快照不存在。") from exc
            session = await ctx.service.get_session(session_id, user_id=uid)

        if session is None:
            raise ApiError(404, "会话不存在。")
        return session_detail(session)

    @router.get("/api/customizations/usage", response_model=CustomizationBudgetReport)
    async def get_customizations_usage(request: Request) -> CustomizationBudgetReport:
        return await ctx.service.get_customization_usage(
            user_id=ctx.active_user_id(request),
            is_admin=ctx.is_admin(request),
        )

    @router.get("/api/memories", response_model=MemoryListResponse)
    async def list_or_search_memories(
        request: Request,
        query: str = Query(default="", description="检索关键词，留空返回最近记忆"),
        limit: int = Query(default=20, ge=1, le=100),
    ) -> MemoryListResponse:
        uid = ctx.active_user_id(request)
        if ctx.service.memory_store is None:
            return MemoryListResponse(user_id=uid, items=[])
        entries = await ctx.service.memory_store.search(query, user_id=uid, limit=limit)
        return MemoryListResponse(
            user_id=uid,
            items=[memory_item(e) for e in entries],
        )

    @router.post("/api/memories", response_model=MemoryItemResponse, status_code=201)
    async def create_memory(request: Request, payload: RememberRequest) -> MemoryItemResponse:
        uid = ctx.active_user_id(request)
        if ctx.service.memory_store is None:
            raise ApiError(503, "当前服务未启用长期记忆存储。")
        content = payload.content.strip()
        if not content:
            raise ApiError(400, "记忆内容不能为空。")
        scope = MemoryScope.PROFILE if payload.scope == "profile" else MemoryScope.DAILY
        entry = await ctx.service.memory_store.remember(content, user_id=uid, scope=scope)
        return memory_item(entry)

    return router
