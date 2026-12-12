"""应用层端口接口（Ports）：通过依赖反转隔离模型 API、存储介质、长期记忆、上下文压缩与工具审核策略。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any, Protocol

from app.domain import (
    AgentContext,
    CommandResult,
    EmailVerificationCode,
    ExecutionTarget,
    FileAttachment,
    InviteCode,
    MemoryEntry,
    MemoryScope,
    Message,
    ModelResponse,
    ReviewDecision,
    RuleEntry,
    Session,
    SideChat,
    SkillSummary,
    Tool,
    ToolCall,
    ToolSpec,
    UserAccount,
    VerificationPurpose,
)


class ModelClient(Protocol):
    """大模型访问端口：屏蔽各家厂商协议差异。"""

    async def generate(self, context: AgentContext) -> ModelResponse: ...


class SessionStore(Protocol):
    """会话持久化端口：支持按 user_id 隔离持续保存消息、滚动摘要与回滚快照。"""

    async def get(self, session_id: str, *, user_id: str | None = None) -> Session | None: ...

    async def save(self, session: Session) -> None: ...

    async def list_sessions(self, *, user_id: str | None = None) -> list[Session]: ...


class SideChatStore(Protocol):
    """侧边问答分支持久化端口：按 user_id 隔离存储，绝不污染主会话。"""

    async def get(self, side_id: str, *, user_id: str | None = None) -> SideChat | None: ...

    async def save(self, side_chat: SideChat) -> None: ...

    async def list_by_parent(self, parent_session_id: str, *, user_id: str | None = None) -> list[SideChat]: ...

    async def delete(self, side_id: str, *, user_id: str | None = None) -> bool: ...


class FileStorage(Protocol):
    """用户文件存储端口：按 user_id 物理隔离，支持上传、解析文本/表格预览与安全下载（易扩展 OSS）。"""

    async def save_bytes(
        self,
        *,
        user_id: str,
        filename: str,
        content: bytes,
        mime_type: str = "",
        kind_override: str | None = None,
        version: int = 1,
    ) -> FileAttachment: ...

    async def get_meta(self, file_id: str, *, user_id: str) -> FileAttachment | None: ...

    async def read_bytes(self, file_id: str, *, user_id: str) -> tuple[FileAttachment, bytes] | None: ...

    async def read_text(
        self,
        file_id: str,
        *,
        user_id: str,
        offset: int = 0,
        limit: int = 4000,
    ) -> tuple[FileAttachment, str, int, bool] | None: ...

    async def get_preview(
        self,
        file_id: str,
        *,
        user_id: str,
        max_rows: int = 200,
        max_chars: int = 50000,
    ) -> dict[str, Any] | None: ...

    async def delete(self, file_id: str, *, user_id: str) -> bool: ...

    async def exists_for_other_user(self, file_id: str, *, user_id: str) -> bool: ...


class MemoryStore(Protocol):
    """长期记忆端口：按用户与日期记录长期偏好和每日笔记，支持上下文加载与检索。"""

    async def remember(
        self,
        content: str,
        *,
        user_id: str = "default",
        scope: MemoryScope = MemoryScope.DAILY,
        recorded_at: datetime | None = None,
    ) -> MemoryEntry: ...

    async def load_context(
        self,
        *,
        user_id: str = "default",
        recent_days: int = 2,
        max_chars: int = 3000,
    ) -> str: ...

    async def search(
        self,
        query: str,
        *,
        user_id: str = "default",
        limit: int = 10,
    ) -> list[MemoryEntry]: ...


class ContextCompressor(Protocol):
    """上下文压缩端口：将早期对话与已有摘要合并为增量滚动摘要。"""

    async def summarize(
        self,
        *,
        previous_summary: str,
        messages: list[Message],
    ) -> str: ...


class CustomizationStore(Protocol):
    """本地规则与技能扩展读取端口（支持渐进式披露与按需加载完整 SKILL.md）。"""

    async def load_rules(self, *, user_id: str = "default") -> list[RuleEntry]: ...

    async def load_skills(self, *, user_id: str = "default") -> list[SkillSummary]: ...

    async def read_skill_content(
        self,
        name: str,
        *,
        user_id: str = "default",
    ) -> tuple[str, str] | None: ...


class ToolReviewer(Protocol):
    """工具审核端口：在执行任何工具前做规则校验、风控模型审核或人工确认。"""

    async def review(
        self,
        session: Session,
        tool_spec: ToolSpec,
        tool_call: ToolCall,
    ) -> ReviewDecision: ...


CommandChunkCallback = Callable[[str, str], Awaitable[None]]


class CommandExecutor(Protocol):
    """命令执行端口：按会话目标环境路由到云端 Docker 沙箱、本地反向隧道 Runner 或受限宿主机。"""

    async def execute(
        self,
        command: str,
        *,
        user_id: str,
        session_id: str,
        target: ExecutionTarget,
        cwd: str | None = None,
        shell: str = "auto",
        timeout: int = 30,
        is_admin: bool = False,
        request_id: str | None = None,
        on_chunk: CommandChunkCallback | None = None,
        file_storage: FileStorage | None = None,
        session_artifacts: list[FileAttachment] | None = None,
    ) -> CommandResult: ...

    async def cancel_command(self, request_id: str, *, user_id: str) -> bool: ...

    async def startup(self) -> None: ...

    async def shutdown(self) -> None: ...

    async def probe_capabilities(self, *, user_id: str, is_admin: bool) -> dict[str, Any]: ...

    async def describe_session_environment(
        self,
        *,
        user_id: str,
        target: ExecutionTarget,
        is_admin: bool,
    ) -> str: ...


class McpToolProvider(Protocol):
    """MCP 远端工具发现端口：按需异步发现并缓存远端 MCP Server 暴露的工具集合。"""

    server_name: str

    @property
    def configured(self) -> bool: ...

    async def list_tools(self, *, force_refresh: bool = False) -> list[Tool]: ...

    def status_snapshot(self) -> dict[str, Any]: ...


class McpClientLifecycle(Protocol):
    """MCP 客户端生命周期端口：由入口层在启动/退出时统一连接与释放外部 MCP Server。"""

    async def startup(self, *, reload_config: bool = False) -> list[Tool]: ...

    async def shutdown(self) -> None: ...

    async def reload(self) -> list[Tool]: ...

    def get_tools(self) -> list[Tool]: ...

    def get_tool_names(self) -> list[str]: ...

    def status_snapshots(self) -> list[dict[str, Any]]: ...


class AuthStore(Protocol):
    """用户与邮箱验证码持久化端口（默认生产实现为 PostgreSQL，离线测试可用内存实现）。"""

    async def ensure_schema(self) -> None: ...

    async def get_user_by_id(self, user_id: str) -> UserAccount | None: ...

    async def get_user_by_username(self, username: str) -> UserAccount | None: ...

    async def get_user_by_email(self, email: str) -> UserAccount | None: ...

    async def create_user(self, user: UserAccount) -> UserAccount: ...

    async def update_password(self, user_id: str, new_password_hash: str) -> UserAccount | None: ...

    async def bump_token_version(self, user_id: str) -> int: ...

    async def save_verification_code(self, code: EmailVerificationCode) -> None: ...

    async def get_latest_verification_code(
        self,
        email: str,
        purpose: VerificationPurpose,
    ) -> EmailVerificationCode | None: ...

    async def increment_code_attempts(self, code_id: str) -> int: ...

    async def mark_code_used(self, code_id: str, used_at: datetime) -> None: ...

    async def create_invite_code(self, invite: InviteCode) -> InviteCode: ...

    async def get_invite_code(self, code: str) -> InviteCode | None: ...

    async def list_invite_codes(self, *, limit: int = 100) -> list[InviteCode]: ...

    async def consume_invite_code(
        self,
        code: str,
        *,
        used_at: datetime,
        used_by: str,
    ) -> InviteCode | None: ...

    async def revoke_invite_code(self, invite_id: str) -> InviteCode | None: ...


class EmailSender(Protocol):
    """邮件发送端口（默认实现为 Gmail SMTP SSL）。"""

    async def send_verification_email(
        self,
        *,
        to_email: str,
        code: str,
        purpose: VerificationPurpose,
        expires_minutes: int,
    ) -> None: ...
