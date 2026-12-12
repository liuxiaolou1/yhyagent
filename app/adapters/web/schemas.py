"""Web 层 Pydantic 请求/响应 DTO、业务异常与序列化转换函数。"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from app.adapters.gateway import ModelDescriptor, UsageRecord
from app.domain import (
    FileAttachment,
    FileChangeRecord,
    InviteCode,
    MemoryEntry,
    PublicUser,
    Session,
    SideChat,
)


class ApiError(Exception):
    """统一业务异常：返回前端 chat.js 约定的 {"error": "..."} 结构。"""

    def __init__(
        self,
        status_code: int,
        message: str,
        *,
        code: str = "API_ERROR",
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.code = code
        self.headers = dict(headers) if headers else None


class StatusResponse(BaseModel):
    model: str
    offline: bool
    user_id: str
    default_provider: str = "default"
    models: list[ModelDescriptor] = Field(default_factory=list)
    auth_enabled: bool = False
    auth_required: bool = False
    invite_code_required: bool = False
    is_admin: bool = True
    current_user: PublicUser | None = None
    shell_capabilities: dict[str, Any] = Field(default_factory=dict)


class AuthConfigResponse(BaseModel):
    auth_enabled: bool
    auth_required: bool
    invite_code_required: bool = False
    registration_method: Literal["email_only"] = "email_only"
    phone_registration_supported: bool = False


class SendCodeRequest(BaseModel):
    email: str
    purpose: Literal["register", "reset_password"] = "register"
    invite_code: str = ""


class RegisterRequest(BaseModel):
    username: str
    email: str
    password: str
    code: str
    invite_code: str = ""


class CreateInviteCodeRequest(BaseModel):
    max_uses: int = Field(default=1, ge=1, le=1000)
    expires_in_days: int | None = Field(default=None, ge=1, le=3650)
    note: str = ""
    code: str = ""


class InviteCodeItemResponse(BaseModel):
    id: str
    code: str
    note: str = ""
    max_uses: int
    used_count: int
    remaining_uses: int
    is_active: bool
    status: str
    created_by: str = ""
    expires_at: datetime | None = None
    last_used_at: datetime | None = None
    last_used_by: str | None = None
    created_at: datetime


class InviteCodeListResponse(BaseModel):
    items: list[InviteCodeItemResponse] = Field(default_factory=list)


def invite_code_item(invite: InviteCode) -> InviteCodeItemResponse:
    return InviteCodeItemResponse(
        id=invite.id,
        code=invite.code,
        note=invite.note,
        max_uses=invite.max_uses,
        used_count=invite.used_count,
        remaining_uses=invite.remaining_uses,
        is_active=invite.is_active,
        status=invite.status_at(),
        created_by=invite.created_by,
        expires_at=invite.expires_at,
        last_used_at=invite.last_used_at,
        last_used_by=invite.last_used_by,
        created_at=invite.created_at,
    )


class LoginRequest(BaseModel):
    username: str
    password: str


class ForgotPasswordRequest(BaseModel):
    email: str


class ResetPasswordRequest(BaseModel):
    email: str
    code: str
    new_password: str


class ChangePasswordRequest(BaseModel):
    old_password: str
    new_password: str


class SessionSummaryResponse(BaseModel):
    id: str
    title: str
    user_id: str = "default"
    message_count: int = 0
    summary_count: int = 0
    last_model: str = ""
    updated_at: datetime


class MessageItemResponse(BaseModel):
    role: str
    content: str
    reasoning: str = ""
    attachments: list[FileAttachment] = Field(default_factory=list)
    tool_name: str | None = None
    model_name: str | None = None
    intermediate: bool = False


class SnapshotItemResponse(BaseModel):
    id: str
    label: str
    message_count: int
    created_at: datetime


class SessionDetailResponse(BaseModel):
    id: str
    title: str
    user_id: str = "default"
    last_model: str = ""
    summary: str = ""
    execution_target: str = "cloud"
    command_mode: str = "request_review"
    allowed_command_prefixes: list[str] = Field(default_factory=list)
    artifact_count: int = 0
    change_count: int = 0
    snapshots: list[SnapshotItemResponse] = Field(default_factory=list)
    messages: list[MessageItemResponse] = Field(default_factory=list)


class SessionArtifactsResponse(BaseModel):
    session_id: str
    artifacts: list[FileAttachment] = Field(default_factory=list)
    artifact_count: int = 0
    total_added: int = 0
    total_removed: int = 0
    change_count: int = 0
    changes: list[FileChangeRecord] = Field(default_factory=list)


class SendMessageRequest(BaseModel):
    content: str = ""
    file_ids: list[str] = Field(default_factory=list)
    provider: str | None = None
    model: str | None = None
    enable_thinking: bool | None = None
    execution_target: Literal["cloud", "local"] | None = None
    command_mode: Literal["request_review", "auto", "turbo"] | None = None


class SteerMessageRequest(BaseModel):
    message: str = ""
    file_ids: list[str] = Field(default_factory=list)


class SteerMessageResponse(BaseModel):
    queued: bool
    steer_id: str | None = None
    position: int | None = None
    message: str = ""
    attachments: list[FileAttachment] = Field(default_factory=list)
    reason: str | None = None


class CancelSteerResponse(BaseModel):
    cancelled: bool
    steer_id: str


class UpdateSessionExecutionRequest(BaseModel):
    execution_target: Literal["cloud", "local"] | None = None
    command_mode: Literal["request_review", "auto", "turbo"] | None = None
    clear_prefixes: bool = False


class ApprovalDecisionRequest(BaseModel):
    action: Literal["approve", "approve_prefix", "approve_and_turbo", "reject"]
    reason: str = ""


class RunnerPairResponse(BaseModel):
    token: str
    expires_at: datetime
    server_url: str
    ws_url: str
    command_windows: str
    command_unix: str
    script_download_url: str = "/api/runner/script"


class SideChatTurn(BaseModel):
    role: Literal["user", "assistant"]
    content: str


class SideChatRequest(BaseModel):
    question: str
    quote: str = ""
    session_id: str | None = None
    side_id: str | None = None
    file_ids: list[str] = Field(default_factory=list)
    history: list[SideChatTurn] = Field(default_factory=list)
    provider: str | None = None
    model: str | None = None
    enable_thinking: bool | None = None


class DeleteFileResponse(BaseModel):
    deleted: bool
    id: str


class SideChatSummaryResponse(BaseModel):
    id: str
    parent_session_id: str
    title: str
    quote: str = ""
    last_model: str = ""
    message_count: int = 0
    created_at: datetime
    updated_at: datetime


class SideChatDetailResponse(BaseModel):
    id: str
    side_id: str
    parent_session_id: str
    title: str
    quote: str = ""
    last_model: str = ""
    messages: list[MessageItemResponse] = Field(default_factory=list)


class DeleteSideChatResponse(BaseModel):
    deleted: bool
    id: str


class RollbackRequest(BaseModel):
    snapshot_id: str


class RememberRequest(BaseModel):
    content: str
    scope: Literal["daily", "profile"] = "daily"


class MemoryItemResponse(BaseModel):
    user_id: str
    scope: str
    source: str
    content: str
    created_at: datetime


class MemoryListResponse(BaseModel):
    user_id: str
    items: list[MemoryItemResponse] = Field(default_factory=list)


class GatewayModelsResponse(BaseModel):
    models: list[ModelDescriptor] = Field(default_factory=list)


class AddModelRequest(BaseModel):
    provider: str
    model: str
    name: str = ""
    vendor_label: str = ""
    base_url: str = ""
    api_key: str = ""


class DeleteModelResponse(BaseModel):
    deleted: bool
    id: str


class GatewayUsageResponse(BaseModel):
    items: list[UsageRecord] = Field(default_factory=list)
    next_cursor: int = 0


def session_summary(session: Session) -> SessionSummaryResponse:
    return SessionSummaryResponse(
        id=session.id,
        title=session.title or session.id,
        user_id=session.user_id,
        message_count=len(session.messages),
        summary_count=len(session.summaries),
        last_model=str(session.metadata.get("last_model") or ""),
        updated_at=session.updated_at,
    )


def collect_session_artifacts(session: Session) -> list[FileAttachment]:
    """合并 session.artifacts 与历史消息中的附件（按 file_id 去重，兼容旧会话）。"""
    seen: set[str] = set()
    ordered: list[FileAttachment] = []
    for att in session.artifacts:
        if att.id not in seen:
            seen.add(att.id)
            ordered.append(att)
    for msg in session.messages:
        for att in msg.attachments:
            if att.id not in seen:
                seen.add(att.id)
                ordered.append(att)
    return ordered


def session_detail(session: Session) -> SessionDetailResponse:
    all_artifacts = collect_session_artifacts(session)
    return SessionDetailResponse(
        id=session.id,
        title=session.title or session.id,
        user_id=session.user_id,
        last_model=str(session.metadata.get("last_model") or ""),
        summary=session.latest_summary.content if session.latest_summary else "",
        execution_target=session.execution_target.value,
        command_mode=session.command_mode.value,
        allowed_command_prefixes=session.allowed_command_prefixes(),
        artifact_count=len(all_artifacts),
        change_count=len(session.file_changes),
        snapshots=[
            SnapshotItemResponse(
                id=s.id,
                label=s.label,
                message_count=s.message_count,
                created_at=s.created_at,
            )
            for s in session.snapshots
        ],
        messages=[
            MessageItemResponse(
                role=message.role.value,
                content=message.content,
                reasoning=message.reasoning,
                attachments=list(message.attachments),
                tool_name=message.tool_name,
                model_name=message.model_name,
                intermediate=bool(message.tool_calls),
            )
            for message in session.messages
            if message.role.value != "system"
        ],
    )


def memory_item(entry: MemoryEntry) -> MemoryItemResponse:
    return MemoryItemResponse(
        user_id=entry.user_id,
        scope=entry.scope.value,
        source=entry.source,
        content=entry.content,
        created_at=entry.created_at,
    )


def side_chat_summary(side_chat: SideChat) -> SideChatSummaryResponse:
    return SideChatSummaryResponse(
        id=side_chat.id,
        parent_session_id=side_chat.parent_session_id,
        title=side_chat.title or side_chat.id,
        quote=side_chat.quote,
        last_model=str(side_chat.metadata.get("last_model") or ""),
        message_count=len(side_chat.messages),
        created_at=side_chat.created_at,
        updated_at=side_chat.updated_at,
    )


def side_chat_detail(side_chat: SideChat) -> SideChatDetailResponse:
    return SideChatDetailResponse(
        id=side_chat.id,
        side_id=side_chat.id,
        parent_session_id=side_chat.parent_session_id,
        title=side_chat.title or side_chat.id,
        quote=side_chat.quote,
        last_model=str(side_chat.metadata.get("last_model") or ""),
        messages=[
            MessageItemResponse(
                role=message.role.value,
                content=message.content,
                reasoning=message.reasoning,
                attachments=list(message.attachments),
                tool_name=message.tool_name,
                model_name=message.model_name,
                intermediate=bool(message.tool_calls),
            )
            for message in side_chat.messages
            if message.role.value != "system"
        ],
    )
