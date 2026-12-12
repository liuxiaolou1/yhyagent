"""请求级租户与权限上下文（基于 contextvars.ContextVar，零改动 Tool.execute 签名）。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from typing import Any

from app.domain import CommandPermissionMode, ExecutionTarget

# 当前异步任务对应的真实用户 ID（未设置时各工具自动回退自身默认 user_id，兼容单人模式与 CLI）
current_user_id: ContextVar[str | None] = ContextVar("myagent_current_user_id", default=None)

# 当前异步任务对应的会话 ID（供命令沙箱按 (user_id, session_id) 隔离工作目录）
current_session_id: ContextVar[str | None] = ContextVar("myagent_current_session_id", default=None)

# 当前异步任务是否具备管理员权限（默认 True，保证本地单人模式与 CLI 100% 兼容）
current_is_admin: ContextVar[bool] = ContextVar("myagent_current_is_admin", default=True)

# 当前会话选定的命令执行目标与权限模式
current_execution_target: ContextVar[ExecutionTarget] = ContextVar(
    "myagent_current_execution_target",
    default=ExecutionTarget.CLOUD,
)
current_command_mode: ContextVar[CommandPermissionMode] = ContextVar(
    "myagent_current_command_mode",
    default=CommandPermissionMode.REQUEST_REVIEW,
)

# 当前流式请求挂载的交互式事件发射器（None 表示非流式或 MCP 入口，无前端审批通道）
current_approval_emitter: ContextVar[Callable[[dict[str, Any]], Awaitable[None]] | None] = ContextVar(
    "myagent_current_approval_emitter",
    default=None,
)

# 当前对话轮次由 save_artifact_file / save_download_file 生成的附件收集列表（供 AgentService 自动挂到助手回复消息）
current_turn_generated_files: ContextVar[list[Any] | None] = ContextVar(
    "myagent_turn_generated_files",
    default=None,
)

# 当前会话已登记的产物列表引用（供工具检索同名上一版本并登记新产物）
current_session_artifacts: ContextVar[list[Any] | None] = ContextVar(
    "myagent_session_artifacts",
    default=None,
)

# 当前会话的文件变更记录列表引用（供 save_artifact_file 追加 difflib 变更记录）
current_turn_file_changes: ContextVar[list[Any] | None] = ContextVar(
    "myagent_turn_file_changes",
    default=None,
)


def resolve_active_user_id(fallback: str = "default") -> str:
    """获取当前协程上下文中的 user_id；无上下文时回退到 fallback。"""
    active = current_user_id.get()
    if active and active.strip():
        return active.strip()
    return (fallback or "default").strip() or "default"


def is_current_user_admin() -> bool:
    """获取当前协程上下文中的管理员标记。"""
    return bool(current_is_admin.get())


def find_latest_session_artifact(filename: str) -> Any | None:
    """在当前会话的产物列表中按文件名倒序查找最新版本附件。"""
    clean = (filename or "").strip()
    if not clean:
        return None
    artifacts = current_session_artifacts.get()
    if not isinstance(artifacts, list):
        return None
    for item in reversed(artifacts):
        if getattr(item, "filename", "") == clean:
            return item
    return None


def record_generated_attachment(attachment: Any, *, change: Any | None = None) -> None:
    """在当前对话轮次中登记一条由工具生成的下载/产物附件及可选变更记录。"""
    bucket = current_turn_generated_files.get()
    if isinstance(bucket, list) and not any(getattr(a, "id", None) == getattr(attachment, "id", None) for a in bucket):
        bucket.append(attachment)
    session_artifacts = current_session_artifacts.get()
    if isinstance(session_artifacts, list) and not any(
        getattr(a, "id", None) == getattr(attachment, "id", None) for a in session_artifacts
    ):
        session_artifacts.append(attachment)
    if change is not None:
        changes = current_turn_file_changes.get()
        if isinstance(changes, list) and not any(
            getattr(c, "id", None) == getattr(change, "id", None) for c in changes
        ):
            changes.append(change)
