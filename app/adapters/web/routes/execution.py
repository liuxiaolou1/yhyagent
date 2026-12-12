"""会话执行环境/权限模式、人工审批、单命令终止、本地反向隧道 WebSocket 与 MCP 管理路由。"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse

from app.domain import CommandPermissionMode, ExecutionTarget

from ..context import NEW_SESSION_ID, WebAppContext
from ..schemas import (
    ApiError,
    ApprovalDecisionRequest,
    RunnerPairResponse,
    SessionDetailResponse,
    UpdateSessionExecutionRequest,
    session_detail,
)

logger = logging.getLogger(__name__)


def build_execution_router(ctx: WebAppContext) -> APIRouter:
    router = APIRouter()

    @router.patch("/api/sessions/{session_id}/execution", response_model=SessionDetailResponse)
    async def update_session_execution(
        request: Request,
        session_id: str,
        payload: UpdateSessionExecutionRequest,
    ) -> SessionDetailResponse:
        uid = ctx.active_user_id(request)
        if not NEW_SESSION_ID.fullmatch(session_id):
            raise ApiError(400, "会话标识无效。")
        if await ctx.service.session_owned_by_other(session_id, user_id=uid):
            raise ApiError(404, "会话不存在。")
        session = await ctx.service.update_session_execution_settings(
            session_id,
            user_id=uid,
            execution_target=ExecutionTarget(payload.execution_target) if payload.execution_target else None,
            command_mode=CommandPermissionMode(payload.command_mode) if payload.command_mode else None,
            clear_prefixes=payload.clear_prefixes,
        )
        return session_detail(session)

    @router.get("/api/approvals/pending")
    async def list_pending_approvals(request: Request) -> dict[str, Any]:
        uid = ctx.active_user_id(request)
        if ctx.approval_broker is None:
            return {"items": []}
        return {"items": ctx.approval_broker.list_pending_for_user(uid)}

    @router.post("/api/approvals/{approval_id}")
    async def resolve_approval(
        request: Request,
        approval_id: str,
        payload: ApprovalDecisionRequest,
    ) -> dict[str, Any]:
        uid = ctx.active_user_id(request)
        if ctx.approval_broker is None:
            raise ApiError(503, "当前服务未启用交互式审批代理。")
        try:
            _, decision = ctx.approval_broker.resolve(
                approval_id,
                user_id=uid,
                action=payload.action,
                reason=payload.reason,
            )
        except KeyError as exc:
            raise ApiError(404, str(exc.args[0]) if exc.args else "审批请求不存在或已过期。") from exc
        except ValueError as exc:
            raise ApiError(400, str(exc)) from exc
        return {
            "resolved": True,
            "approval_id": approval_id,
            "approved": decision.approved,
            "action": decision.action,
            "reason": decision.reason,
            "granted_prefix": decision.granted_prefix,
        }

    @router.post("/api/commands/{request_id}/cancel")
    async def cancel_running_command(request: Request, request_id: str) -> dict[str, Any]:
        uid = ctx.active_user_id(request)
        if ctx.command_executor is None:
            raise ApiError(503, "当前服务未启用命令执行器。")
        cancelled = await ctx.command_executor.cancel_command(request_id, user_id=uid)
        if not cancelled:
            raise ApiError(404, "未找到正在执行的对应命令。")
        return {"cancelled": True, "request_id": request_id}

    @router.post("/api/runner/pair", response_model=RunnerPairResponse)
    async def create_runner_pair_token(request: Request) -> RunnerPairResponse:
        if ctx.runner_registry is None:
            raise ApiError(503, "当前服务未启用本地反向隧道 Runner。")
        uid = ctx.active_user_id(request)
        pair = ctx.runner_registry.issue_token(uid)
        server_url = ctx.resolve_public_base_url(request)
        ws_scheme = "wss" if server_url.startswith("https://") else "ws"
        host_part = server_url.split("://", 1)[1] if "://" in server_url else server_url
        ws_url = f"{ws_scheme}://{host_part}/ws/runner?token={pair.token}"
        cmd_win = (
            f"irm {server_url}/api/runner/script -OutFile myagent_runner.py; "
            f"py -3 myagent_runner.py connect --server {server_url} --token {pair.token} --dir ."
        )
        cmd_unix = (
            f"curl -fsSL {server_url}/api/runner/script -o myagent_runner.py && "
            f"python3 myagent_runner.py connect --server {server_url} --token {pair.token} --dir ."
        )
        return RunnerPairResponse(
            token=pair.token,
            expires_at=pair.expires_at,
            server_url=server_url,
            ws_url=ws_url,
            command_windows=cmd_win,
            command_unix=cmd_unix,
        )

    @router.get("/api/runner/status")
    async def get_runner_status(request: Request) -> dict[str, Any]:
        uid = ctx.active_user_id(request)
        admin_flag = ctx.is_admin(request)
        runner_state = (
            ctx.runner_registry.status_for_user(uid)
            if ctx.runner_registry is not None
            else {"connected": False}
        )
        shell_caps = (
            await ctx.command_executor.probe_capabilities(user_id=uid, is_admin=admin_flag)
            if ctx.command_executor is not None
            else {}
        )
        return {"runner": runner_state, "shell_capabilities": shell_caps}

    @router.post("/api/runner/disconnect")
    async def disconnect_runner(request: Request) -> dict[str, Any]:
        if ctx.runner_registry is None:
            return {"disconnected": False}
        uid = ctx.active_user_id(request)
        removed = await ctx.runner_registry.disconnect_user(uid, revoke_tokens=True)
        return {"disconnected": removed, "revoked": True}

    @router.get("/api/runner/script")
    async def download_runner_script() -> FileResponse:
        script_path = Path(__file__).resolve().parents[4] / "runner" / "myagent_runner.py"
        if not script_path.exists():
            raise ApiError(404, "未找到 myagent_runner.py 脚本。")
        return FileResponse(
            script_path,
            media_type="text/x-python; charset=utf-8",
            filename="myagent_runner.py",
        )

    @router.websocket("/ws/runner")
    async def runner_websocket_endpoint(websocket: WebSocket) -> None:
        if ctx.runner_registry is None:
            await websocket.close(code=4503, reason="Runner tunnel disabled")
            return
        token = (websocket.query_params.get("token") or "").strip()
        auth_res = ctx.runner_registry.authenticate_token(token)
        if auth_res is None:
            await websocket.close(code=4401, reason="Invalid or expired pairing token")
            return
        user_id, persistent_token = auth_res

        await websocket.accept()
        conn = await ctx.runner_registry.register_connection(user_id=user_id, websocket=websocket)
        try:
            await websocket.send_json(
                {
                    "type": "welcome",
                    "user_id": user_id,
                    "connection_id": conn.connection_id,
                    "persistent_token": persistent_token,
                    "heartbeat_interval": 20,
                }
            )
            while True:
                raw = await websocket.receive_json()
                if not isinstance(raw, dict):
                    continue
                msg_type = str(raw.get("type") or "").strip().lower()
                if msg_type == "hello":
                    raw_shells = raw.get("shells")
                    shells = [str(s) for s in raw_shells] if isinstance(raw_shells, list) else None
                    await ctx.runner_registry.update_hello(
                        conn,
                        hostname=str(raw.get("hostname") or ""),
                        os_name=str(raw.get("os") or ""),
                        allowed_root=str(raw.get("allowed_root") or ""),
                        shells=shells,
                        default_shell=str(raw.get("default_shell") or ""),
                        shell_version=str(raw.get("shell_version") or ""),
                        runner_version=str(raw.get("version") or "1.1.0"),
                    )
                elif msg_type == "ping":
                    ctx.runner_registry.touch_heartbeat(conn)
                    await websocket.send_json({"type": "pong"})
                elif msg_type == "pong":
                    ctx.runner_registry.touch_heartbeat(conn)
                elif msg_type == "chunk":
                    ctx.runner_registry.touch_heartbeat(conn)
                    await ctx.runner_registry.handle_chunk_message(conn, raw)
                elif msg_type == "result":
                    ctx.runner_registry.touch_heartbeat(conn)
                    ctx.runner_registry.handle_result_message(conn, raw)
        except WebSocketDisconnect:
            pass
        except Exception as exc:  # noqa: BLE001
            logger.warning("[Runner:%s] WebSocket 会话异常结束: %s", user_id, exc)
        finally:
            await ctx.runner_registry.unregister_connection(conn)

    @router.get("/api/mcp/servers")
    async def list_mcp_servers(request: Request) -> dict[str, Any]:
        ctx.require_admin(request)
        servers = list(ctx.service.list_mcp_servers())
        if ctx.mcp_manager is not None:
            servers.extend(ctx.mcp_manager.status_snapshots())
        return {"servers": servers}

    @router.post("/api/mcp/reload")
    async def reload_mcp_servers(request: Request) -> dict[str, Any]:
        ctx.require_admin(request)
        servers = list(await ctx.service.reload_mcp_tools())
        if ctx.mcp_manager is not None:
            if ctx.registered_mcp_names:
                ctx.service.unregister_tools(ctx.registered_mcp_names)
                ctx.registered_mcp_names.clear()
            mcp_tools = await ctx.mcp_manager.reload()
            ctx.registered_mcp_names[:] = ctx.service.register_tools(mcp_tools)
            servers.extend(ctx.mcp_manager.status_snapshots())
        return {"servers": servers}

    return router
