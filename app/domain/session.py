"""领域会话模型：管理持续累积的消息历史与快照回滚能力。"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, Field

from .message import FileAttachment, Message
from .tool import CommandPermissionMode, ExecutionTarget


class FileChangeRecord(BaseModel):
    """单次文件产物创建或更新的行级变更记录（含 difflib unified_diff）。"""

    id: str = Field(default_factory=lambda: f"chg_{uuid4().hex[:10]}")
    file_id: str
    filename: str
    action: Literal["created", "updated"] = "created"
    added_lines: int = 0
    removed_lines: int = 0
    diff_text: str = ""
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class SessionSnapshot(BaseModel):
    """会话某一时刻的轻量快照（记录消息截断点与备注，用于失败回滚）。"""

    id: str
    label: str
    message_count: int
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class ContextSummary(BaseModel):
    """上下文压缩滚动摘要检查点（不删除原始消息，支持与快照回滚联动）。"""

    covered_until: int
    content: str
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class Session(BaseModel):
    """会话聚合根：承载对话历史、快照点、滚动摘要、会话产物与文件变更记录。"""

    id: str = Field(default_factory=lambda: f"sess_{uuid4().hex[:10]}")
    user_id: str = "default"
    title: str = ""
    messages: list[Message] = Field(default_factory=list)
    snapshots: list[SessionSnapshot] = Field(default_factory=list)
    summaries: list[ContextSummary] = Field(default_factory=list)
    artifacts: list[FileAttachment] = Field(default_factory=list)
    file_changes: list[FileChangeRecord] = Field(default_factory=list)
    execution_target: ExecutionTarget = ExecutionTarget.CLOUD
    command_mode: CommandPermissionMode = CommandPermissionMode.REQUEST_REVIEW
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    def allowed_command_prefixes(self) -> list[str]:
        """返回本会话已授权放行的命令前缀列表（去重保序）。"""
        raw = self.metadata.get("allowed_command_prefixes")
        if not isinstance(raw, list):
            return []
        result: list[str] = []
        seen: set[str] = set()
        for item in raw:
            clean = str(item or "").strip()
            if clean and clean not in seen:
                seen.add(clean)
                result.append(clean)
        return result

    def add_allowed_command_prefix(self, prefix: str) -> list[str]:
        """将一条命令前缀加入本会话白名单并持久化在 metadata 中。"""
        clean = str(prefix or "").strip()
        prefixes = self.allowed_command_prefixes()
        if clean and clean not in prefixes:
            prefixes.append(clean)
            self.metadata["allowed_command_prefixes"] = prefixes
            self.updated_at = datetime.now(timezone.utc)
        return prefixes

    def record_command_audit(self, entry: dict[str, Any], *, max_entries: int = 200) -> None:
        """在会话 metadata 中记录命令审计轨迹（保留最近 max_entries 条）。"""
        raw = self.metadata.get("command_audit")
        items = list(raw) if isinstance(raw, list) else []
        items.append(dict(entry))
        if len(items) > max_entries:
            items = items[-max_entries:]
        self.metadata["command_audit"] = items
        self.updated_at = datetime.now(timezone.utc)

    def add_artifact(self, attachment: FileAttachment) -> None:
        """登记会话产物（按 file_id 去重，保留完整版本轨迹）。"""
        if not any(a.id == attachment.id for a in self.artifacts):
            self.artifacts.append(attachment)
            self.updated_at = datetime.now(timezone.utc)

    def add_file_change(self, change: FileChangeRecord) -> None:
        """追加文件变更 Diff 记录。"""
        if not any(c.id == change.id for c in self.file_changes):
            self.file_changes.append(change)
            self.updated_at = datetime.now(timezone.utc)

    @property
    def latest_summary(self) -> ContextSummary | None:
        return self.summaries[-1] if self.summaries else None

    @property
    def summarized_until(self) -> int:
        return self.summaries[-1].covered_until if self.summaries else 0

    def append(self, message: Message) -> None:
        self.messages.append(message)
        self.updated_at = datetime.now(timezone.utc)

    def add_summary(self, covered_until: int, content: str) -> ContextSummary:
        summary = ContextSummary(covered_until=covered_until, content=content)
        self.summaries.append(summary)
        self.updated_at = datetime.now(timezone.utc)
        return summary

    def create_snapshot(self, label: str = "checkpoint") -> SessionSnapshot:
        snap = SessionSnapshot(
            id=f"cp_{len(self.snapshots) + 1:03d}",
            label=label,
            message_count=len(self.messages),
        )
        self.snapshots.append(snap)
        self.updated_at = datetime.now(timezone.utc)
        return snap

    def rollback_to(self, snapshot_id: str) -> SessionSnapshot:
        """将消息历史回滚至指定快照位置，并自动作废超出截断点的滚动摘要。"""
        target = next((s for s in self.snapshots if s.id == snapshot_id), None)
        if target is None:
            raise KeyError(f"未找到快照: {snapshot_id}")
        self.messages = self.messages[: target.message_count]
        self.summaries = [s for s in self.summaries if s.covered_until <= target.message_count]
        self.updated_at = datetime.now(timezone.utc)
        return target


class SideChat(BaseModel):
    """从主会话分叉出的独立侧边问答分支（只读可见主会话历史，单独落盘，绝不写回主会话）。"""

    id: str = Field(default_factory=lambda: f"side_{uuid4().hex[:10]}")
    parent_session_id: str
    user_id: str = "default"
    title: str = ""
    quote: str = ""
    messages: list[Message] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    def append(self, message: Message) -> None:
        self.messages.append(message)
        self.updated_at = datetime.now(timezone.utc)
