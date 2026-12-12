"""本地反向隧道 Runner 注册表与远端执行器（WebSocket /ws/runner）。

支持：
- 一次性短时配对令牌（`rtok_...`）与可续期持久凭证（`rkey_...`，落盘保存，支持服务端重启后自动重连与网页端吊销）；
- 上报本机多 Shell 能力（`shells` / `default_shell` / `shell_version`）；
- 按 `user_id` 严格绑定路由，防止跨用户串台；
- 实时分片流式推送（`chunk`）与单命令终止（`cancel`）。
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Protocol

from app.application.ports import CommandChunkCallback
from app.domain import CommandResult, ExecutionTarget

logger = logging.getLogger(__name__)


class RunnerWebSocket(Protocol):
    """兼容 FastAPI WebSocket 与单元测试假对象的最小异步发送协议。"""

    async def send_json(self, data: Any) -> None: ...

    async def close(self, code: int = 1000, reason: str = "") -> None: ...


@dataclass
class RunnerPairingToken:
    token: str
    user_id: str
    created_at: datetime
    expires_at: datetime
    used: bool = False


@dataclass
class RunnerConnection:
    connection_id: str
    user_id: str
    websocket: RunnerWebSocket
    hostname: str = ""
    os_name: str = ""
    allowed_root: str = ""
    shells: list[str] = field(default_factory=list)
    default_shell: str = ""
    shell_version: str = ""
    runner_version: str = "1.1.0"
    connected_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    last_heartbeat: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    pending_requests: dict[str, asyncio.Future[dict[str, Any]]] = field(default_factory=dict)
    chunk_handlers: dict[str, CommandChunkCallback] = field(default_factory=dict)

    def to_status_dict(self) -> dict[str, Any]:
        return {
            "connected": True,
            "connection_id": self.connection_id,
            "user_id": self.user_id,
            "hostname": self.hostname,
            "os": self.os_name,
            "allowed_root": self.allowed_root,
            "shells": list(self.shells),
            "default_shell": self.default_shell,
            "shell_version": self.shell_version,
            "version": self.runner_version,
            "connected_at": self.connected_at.isoformat(),
            "last_heartbeat": self.last_heartbeat.isoformat(),
        }


class RunnerRegistry:
    """维护短时配对令牌、持久重连凭证与 `user_id -> 在线 Runner 连接` 映射。"""

    def __init__(
        self,
        *,
        token_ttl_seconds: int = 600,
        persistent_ttl_days: int = 30,
        store_path: Path | str | None = None,
    ) -> None:
        self.token_ttl_seconds = max(30, int(token_ttl_seconds))
        self.persistent_ttl_days = max(1, int(persistent_ttl_days))
        self._store_path = Path(store_path) if store_path is not None else None
        self._tokens: dict[str, RunnerPairingToken] = {}
        # persistent_token -> {"user_id": str, "created_at": iso, "expires_at": iso}
        self._persistent_tokens: dict[str, dict[str, str]] = {}
        self._connections: dict[str, RunnerConnection] = {}
        self._lock = asyncio.Lock()
        self._load_persistent_tokens()

    def _load_persistent_tokens(self) -> None:
        if self._store_path is None or not self._store_path.exists():
            return
        try:
            raw = json.loads(self._store_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self._persistent_tokens = {
                    str(k): dict(v) for k, v in raw.items() if isinstance(v, dict) and v.get("user_id")
                }
        except Exception as exc:  # noqa: BLE001
            logger.warning("[Runner] 加载持久凭证文件失败（已忽略）: %s", exc)
            self._persistent_tokens = {}

    def _save_persistent_tokens(self) -> None:
        if self._store_path is None:
            return
        try:
            self._store_path.parent.mkdir(parents=True, exist_ok=True)
            self._store_path.write_text(
                json.dumps(self._persistent_tokens, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("[Runner] 持久化凭证失败（已忽略）: %s", exc)

    def _purge_expired_tokens(self) -> None:
        now = datetime.now(timezone.utc)
        for tok, entry in list(self._tokens.items()):
            if entry.used or entry.expires_at <= now:
                del self._tokens[tok]
        changed = False
        for ptok, meta in list(self._persistent_tokens.items()):
            try:
                exp = datetime.fromisoformat(meta.get("expires_at", ""))
                if exp <= now:
                    del self._persistent_tokens[ptok]
                    changed = True
            except ValueError:
                del self._persistent_tokens[ptok]
                changed = True
        if changed:
            self._save_persistent_tokens()

    def issue_token(self, user_id: str, *, ttl_seconds: int | None = None) -> RunnerPairingToken:
        """为指定用户签发一次性短时配对令牌。"""
        clean_uid = (user_id or "default").strip() or "default"
        self._purge_expired_tokens()
        ttl = max(30, int(ttl_seconds or self.token_ttl_seconds))
        now = datetime.now(timezone.utc)
        entry = RunnerPairingToken(
            token=f"rtok_{secrets.token_urlsafe(24)}",
            user_id=clean_uid,
            created_at=now,
            expires_at=now + timedelta(seconds=ttl),
        )
        self._tokens[entry.token] = entry
        return entry

    def _issue_persistent_token(self, user_id: str) -> str:
        now = datetime.now(timezone.utc)
        exp = now + timedelta(days=self.persistent_ttl_days)
        ptok = f"rkey_{secrets.token_urlsafe(30)}"
        self._persistent_tokens[ptok] = {
            "user_id": user_id,
            "created_at": now.isoformat(),
            "expires_at": exp.isoformat(),
        }
        self._save_persistent_tokens()
        return ptok

    def revoke_persistent_tokens(self, user_id: str) -> int:
        clean_uid = (user_id or "default").strip() or "default"
        removed = 0
        for ptok, meta in list(self._persistent_tokens.items()):
            if meta.get("user_id") == clean_uid:
                del self._persistent_tokens[ptok]
                removed += 1
        if removed:
            self._save_persistent_tokens()
        return removed

    def authenticate_token(self, token: str) -> tuple[str, str] | None:
        """校验一次性配对令牌或持久重连凭证，成功返回 (user_id, persistent_token)。"""
        raw = (token or "").strip()
        if not raw:
            return None
        self._purge_expired_tokens()

        # 1. 一次性配对令牌：消费后换发可续期持久凭证
        entry = self._tokens.get(raw)
        if entry is not None and not entry.used and entry.expires_at > datetime.now(timezone.utc):
            entry.used = True
            self._tokens.pop(raw, None)
            persistent = self._issue_persistent_token(entry.user_id)
            return entry.user_id, persistent

        # 2. 持久重连凭证：验证有效并自动续期
        meta = self._persistent_tokens.get(raw)
        if meta is not None:
            uid = str(meta.get("user_id") or "").strip()
            if uid:
                new_exp = datetime.now(timezone.utc) + timedelta(days=self.persistent_ttl_days)
                meta["expires_at"] = new_exp.isoformat()
                self._save_persistent_tokens()
                return uid, raw
        return None

    def consume_token(self, token: str) -> str | None:
        """向后兼容辅助方法：返回认证通过的 user_id。"""
        res = self.authenticate_token(token)
        return res[0] if res is not None else None

    async def register_connection(
        self,
        *,
        user_id: str,
        websocket: RunnerWebSocket,
        hostname: str = "",
        os_name: str = "",
        allowed_root: str = "",
        shells: list[str] | None = None,
        default_shell: str = "",
        shell_version: str = "",
        runner_version: str = "1.1.0",
    ) -> RunnerConnection:
        clean_uid = (user_id or "default").strip() or "default"
        conn = RunnerConnection(
            connection_id=f"run_{uuid.uuid4().hex[:10]}",
            user_id=clean_uid,
            websocket=websocket,
            hostname=hostname.strip(),
            os_name=os_name.strip(),
            allowed_root=allowed_root.strip(),
            shells=list(shells or []),
            default_shell=default_shell.strip(),
            shell_version=shell_version.strip(),
            runner_version=runner_version.strip() or "1.1.0",
        )
        old_conn: RunnerConnection | None = None
        async with self._lock:
            old_conn = self._connections.get(clean_uid)
            self._connections[clean_uid] = conn
        if old_conn is not None:
            self._fail_pending(old_conn, RuntimeError("当前账号有新的本地 Runner 接入，旧连接已下线。"))
            try:
                await old_conn.websocket.close(code=1000, reason="Replaced by new runner connection")
            except Exception:  # noqa: BLE001
                pass
        logger.info(
            "[Runner] 用户 %s 的本地 Runner 已上线 (host=%s, os=%s, shell=%s, dir=%s)",
            clean_uid,
            conn.hostname or "unknown",
            conn.os_name or "unknown",
            conn.default_shell or "auto",
            conn.allowed_root or "unknown",
        )
        return conn

    async def update_hello(
        self,
        conn: RunnerConnection,
        *,
        hostname: str = "",
        os_name: str = "",
        allowed_root: str = "",
        shells: list[str] | None = None,
        default_shell: str = "",
        shell_version: str = "",
        runner_version: str = "",
    ) -> None:
        if hostname:
            conn.hostname = hostname.strip()
        if os_name:
            conn.os_name = os_name.strip()
        if allowed_root:
            conn.allowed_root = allowed_root.strip()
        if isinstance(shells, list) and shells:
            conn.shells = [str(s).strip() for s in shells if str(s).strip()]
        if default_shell:
            conn.default_shell = default_shell.strip()
        if shell_version:
            conn.shell_version = shell_version.strip()
        if runner_version:
            conn.runner_version = runner_version.strip()
        conn.last_heartbeat = datetime.now(timezone.utc)

    def touch_heartbeat(self, conn: RunnerConnection) -> None:
        conn.last_heartbeat = datetime.now(timezone.utc)

    async def unregister_connection(self, conn: RunnerConnection) -> None:
        async with self._lock:
            current = self._connections.get(conn.user_id)
            if current is not None and current.connection_id == conn.connection_id:
                del self._connections[conn.user_id]
        self._fail_pending(conn, RuntimeError("本地 Runner 连接已断开。"))
        logger.info("[Runner] 用户 %s 的本地 Runner 已离线 (%s)", conn.user_id, conn.connection_id)

    async def disconnect_user(self, user_id: str, *, revoke_tokens: bool = True) -> bool:
        clean_uid = (user_id or "default").strip() or "default"
        revoked = self.revoke_persistent_tokens(clean_uid) if revoke_tokens else 0
        async with self._lock:
            conn = self._connections.pop(clean_uid, None)
        if conn is None:
            return revoked > 0
        self._fail_pending(conn, RuntimeError("用户主动断开了本地 Runner 连接。"))
        try:
            code = 4401 if revoke_tokens else 1000
            reason = "Revoked and disconnected by user" if revoke_tokens else "Disconnected by user"
            await conn.websocket.close(code=code, reason=reason)
        except Exception:  # noqa: BLE001
            pass
        return True

    async def shutdown(self) -> None:
        async with self._lock:
            conns = list(self._connections.values())
            self._connections.clear()
        for conn in conns:
            self._fail_pending(conn, RuntimeError("服务端正在关闭。"))
            try:
                # 1001 Going Away：允许客户端在服务端重启后按持久凭证自动重连
                await conn.websocket.close(code=1001, reason="Server shutdown")
            except Exception:  # noqa: BLE001
                pass

    def get_for_user(self, user_id: str) -> RunnerConnection | None:
        clean_uid = (user_id or "default").strip() or "default"
        conn = self._connections.get(clean_uid)
        if conn is None or conn.user_id != clean_uid:
            return None
        return conn

    def status_for_user(self, user_id: str) -> dict[str, Any]:
        conn = self.get_for_user(user_id)
        if conn is None:
            return {
                "connected": False,
                "hostname": "",
                "os": "",
                "allowed_root": "",
                "shells": [],
                "default_shell": "",
                "shell_version": "",
                "version": "",
                "connected_at": None,
                "last_heartbeat": None,
            }
        return conn.to_status_dict()

    async def handle_chunk_message(self, conn: RunnerConnection, message: dict[str, Any]) -> bool:
        req_id = str(message.get("request_id") or "").strip()
        if not req_id:
            return False
        handler = conn.chunk_handlers.get(req_id)
        if handler is None:
            return False
        stream_name = str(message.get("stream") or "stdout").strip()
        chunk_data = str(message.get("data") or "")
        if chunk_data:
            try:
                await handler(stream_name, chunk_data)
            except Exception:  # noqa: BLE001
                pass
        return True

    def handle_result_message(self, conn: RunnerConnection, message: dict[str, Any]) -> bool:
        req_id = str(message.get("request_id") or "").strip()
        if not req_id:
            return False
        conn.chunk_handlers.pop(req_id, None)
        fut = conn.pending_requests.pop(req_id, None)
        if fut is None or fut.done():
            return False
        fut.set_result(message)
        return True

    async def cancel_request(self, request_id: str, *, user_id: str) -> bool:
        """由单命令终止接口触发，向该用户在线 Runner 发送 cancel 帧。"""
        conn = self.get_for_user(user_id)
        if conn is None or request_id not in conn.pending_requests:
            return False
        try:
            await conn.websocket.send_json({"type": "cancel", "request_id": request_id})
            return True
        except Exception:  # noqa: BLE001
            return False

    @staticmethod
    def _fail_pending(conn: RunnerConnection, exc: Exception) -> None:
        conn.chunk_handlers.clear()
        for req_id, fut in list(conn.pending_requests.items()):
            conn.pending_requests.pop(req_id, None)
            if not fut.done():
                fut.set_exception(exc)

    async def execute_for_user(
        self,
        *,
        user_id: str,
        command: str,
        cwd: str | None = None,
        shell: str = "auto",
        timeout: int = 30,
        request_id: str | None = None,
        on_chunk: CommandChunkCallback | None = None,
    ) -> CommandResult:
        clean_uid = (user_id or "default").strip() or "default"
        conn = self.get_for_user(clean_uid)
        if conn is None:
            raise RuntimeError(
                "当前账号未连接本地 Runner。请在「本会话环境与权限」面板中点击「生成本地连接命令」并在本机启动 `myagent_runner.py`。"
            )
        if conn.user_id != clean_uid:
            raise PermissionError("本地 Runner 归属校验失败，拒绝跨用户执行命令。")

        req_id = (request_id or "").strip() or f"cmd_{uuid.uuid4().hex[:12]}"
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        conn.pending_requests[req_id] = fut
        if on_chunk is not None:
            conn.chunk_handlers[req_id] = on_chunk

        effective_timeout = max(1, int(timeout))
        started = time.perf_counter()
        try:
            await conn.websocket.send_json(
                {
                    "type": "exec",
                    "request_id": req_id,
                    "command": command,
                    "cwd": cwd or "",
                    "shell": shell or "auto",
                    "timeout": effective_timeout,
                }
            )
            payload = await asyncio.wait_for(fut, timeout=effective_timeout + 8.0)
        except TimeoutError:
            conn.pending_requests.pop(req_id, None)
            conn.chunk_handlers.pop(req_id, None)
            try:
                await conn.websocket.send_json({"type": "cancel", "request_id": req_id})
            except Exception:  # noqa: BLE001
                pass
            duration_ms = int((time.perf_counter() - started) * 1000)
            return CommandResult(
                exit_code=-1,
                stdout="",
                stderr=f"本地 Runner 执行超时（>{effective_timeout}s），已发送终止信号。",
                cwd=cwd or conn.allowed_root,
                duration_ms=duration_ms,
                target=ExecutionTarget.LOCAL.value,
                timed_out=True,
            )
        except asyncio.CancelledError:
            conn.pending_requests.pop(req_id, None)
            conn.chunk_handlers.pop(req_id, None)
            try:
                await conn.websocket.send_json({"type": "cancel", "request_id": req_id})
            except Exception:  # noqa: BLE001
                pass
            raise
        except Exception:
            conn.pending_requests.pop(req_id, None)
            conn.chunk_handlers.pop(req_id, None)
            raise

        error_msg = str(payload.get("error") or "").strip()
        if error_msg and payload.get("rejected"):
            raise PermissionError(error_msg)

        duration_ms = int(payload.get("duration_ms") or int((time.perf_counter() - started) * 1000))
        stderr_text = str(payload.get("stderr") or "")
        if error_msg and not stderr_text:
            stderr_text = error_msg
        return CommandResult(
            exit_code=int(payload.get("exit_code", -1)),
            stdout=str(payload.get("stdout") or ""),
            stderr=stderr_text,
            cwd=str(payload.get("cwd") or cwd or conn.allowed_root),
            duration_ms=duration_ms,
            target=ExecutionTarget.LOCAL.value,
            timed_out=bool(payload.get("timed_out", False)),
            terminated_by_user=bool(payload.get("terminated_by_user", False)),
        )


class RemoteLocalExecutor:
    """通过反向 WebSocket 隧道把命令路由到当前用户自己的本地电脑执行。"""

    def __init__(self, registry: RunnerRegistry, *, enabled: bool = True, default_timeout: int = 30) -> None:
        self.registry = registry
        self.enabled = bool(enabled)
        self.default_timeout = max(1, int(default_timeout))

    async def execute(
        self,
        command: str,
        *,
        user_id: str,
        cwd: str | None = None,
        shell: str = "auto",
        timeout: int | None = None,
        request_id: str | None = None,
        on_chunk: CommandChunkCallback | None = None,
    ) -> CommandResult:
        if not self.enabled:
            raise RuntimeError("服务端未启用本地反向隧道 Runner（SHELL_LOCAL_RUNNER_ENABLED=false）。")
        return await self.registry.execute_for_user(
            user_id=user_id,
            command=command,
            cwd=cwd,
            shell=shell,
            timeout=int(timeout or self.default_timeout),
            request_id=request_id,
            on_chunk=on_chunk,
        )
