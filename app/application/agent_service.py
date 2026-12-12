"""应用层核心编排服务：AgentService。

核心运行流程：
1. 加载或创建会话 -> 记录本轮快照 -> 追加用户消息并立即落盘。
2. 进入决策循环（受 max_cycles 上限保护）：
   - 按需触发滚动摘要压缩并落盘（委托 context_governance）。
   - 执行扩展预算治理与附件消息视图组装（委托 context_governance & lazy_mcp）。
   - 组装上下文交给 ModelClient，追加助手回复并立即落盘。
   - 若模型无工具调用 -> 返回最终回复，本轮结束。
   - 若模型提出工具调用 -> 依次经过 LoopGuard 防死循环检查 + ToolReviewer 审核：
     * 审核通过 -> 执行工具，将结果写回消息并落盘。
     * 审核拒绝 -> 不执行工具，将拒绝原因写回消息并落盘，交回模型重新决策。
3. 侧边追问分支（/btw）委托 side_chat_runner 在只读模式下独立落盘执行。
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import AsyncIterator, Callable
from typing import Any, Iterable

from pydantic import BaseModel, Field

from app.domain import (
    AgentContext,
    CommandPermissionMode,
    ContextUsageReport,
    CustomizationBudgetReport,
    ExecutionTarget,
    FileAttachment,
    GovernedCustomizations,
    LoopGuard,
    Message,
    Session,
    SessionSnapshot,
    SideChat,
    Tool,
    ToolCall,
    ToolResult,
    ToolRiskLevel,
)

from .context_governance import (
    INLINE_TEXT_ATTACHMENT_LIMIT,
    LARGE_FILE_PREVIEW_CHARS,
    RECENT_IMAGE_USER_TURNS,
    compose_governed_instruction,
    compute_context_usage_report,
    govern_customizations,
    infer_context_window as _infer_context_window,
    load_memory_context,
    maybe_compress_context,
    prepare_model_messages,
    record_session_usage as _record_session_usage,
    split_memory_sections,
)
from .lazy_mcp import (
    LoadMcpToolsMetaTool as _LoadMcpToolsMetaTool,
    compact_lazy_summary as _compact_lazy_summary,
    extract_activated_mcp_tools,
    is_lazy_mcp_tool as _is_lazy_mcp_tool,
    is_mcp_tool as _is_mcp_tool,
    mcp_server_name as _mcp_server_name,
    prepare_turn_tools,
    score_lazy_tool_match as _score_lazy_tool_match,
)
from .ports import (
    CommandExecutor,
    ContextCompressor,
    CustomizationStore,
    FileStorage,
    McpToolProvider,
    MemoryStore,
    ModelClient,
    SessionStore,
    SideChatStore,
    ToolReviewer,
)
from .request_context import (
    current_approval_emitter,
    current_command_mode,
    current_execution_target,
    current_is_admin,
    current_session_artifacts,
    current_session_id,
    current_turn_file_changes,
    current_turn_generated_files,
    current_user_id,
)
from .side_chat_runner import (
    DEFAULT_SIDE_CHAT_BLOCKED_TOOLS,
    SIDE_CHAT_INSTRUCTION,
    execute_side_turn_stream,
)
from .steer_broker import SessionSteerBroker

logger = logging.getLogger(__name__)


def _supports_kwarg(fn: Any, kwarg: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    if kwarg in sig.parameters:
        return True
    return any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())


DEFAULT_INSTRUCTION = (
    "你是一个严谨、可靠的任务执行助手。\n"
    "1. 工具使用原则：当需要外部信息或执行操作时，必须通过真实工具调用完成，严禁口头编造执行结果。\n"
    "2. 长期记忆规则（严格遵守）：\n"
    "   - 只要用户告知自己的姓名、称呼、身份、长期偏好、常用配置，或明确要求“记住某件事”，"
    "必须立即实际发起 `remember` 工具调用（姓名/偏好/固定信息用 `scope=\"profile\"`，当天事件或阶段性结论用 `scope=\"daily\"`）；\n"
    "   - 严禁在未真正调用 `remember` 工具并收到成功返回前，口头声称「已记录」「已保存到长期记忆 / MEMORY.md」；\n"
    "   - 当用户询问过往记录或个人信息且当前上下文未体现时，应先调用 `search_memory` 工具检索。\n"
    "3. 审核拒绝处理：如果某次工具调用被系统审核拒绝，请认真阅读拒绝原因，调整方案或向用户说明情况，不要盲目重复同样的调用。"
)


class ToolEvent(BaseModel):
    """单次工具调用及审核审计记录（方便入口层展示或记录 Trace）。"""

    cycle: int
    tool_name: str
    arguments: dict
    approved: bool
    success: bool
    summary: str


class TurnResult(BaseModel):
    """单轮对话执行完后的结构化返回值。"""

    session_id: str
    reply: str
    cycles: int
    stopped_reason: str  # "completed" | "max_cycles"
    snapshot_id: str
    model_name: str = ""
    tool_events: list[ToolEvent] = Field(default_factory=list)


class SideTurnResult(BaseModel):
    """侧边追问单轮执行完后的结构化返回值。"""

    side_id: str
    parent_session_id: str
    reply: str
    cycles: int
    stopped_reason: str  # "completed" | "max_cycles"
    model_name: str = ""
    tool_events: list[ToolEvent] = Field(default_factory=list)


class AgentService:
    """应用层编排服务：对外作为 CLI / Web 入口的唯一调用门面。"""

    def __init__(
        self,
        *,
        model_client: ModelClient,
        session_store: SessionStore,
        tool_reviewer: ToolReviewer,
        tools: Iterable[Tool] = (),
        instruction: str = DEFAULT_INSTRUCTION,
        user_id: str = "default",
        memory_store: MemoryStore | None = None,
        customization_store: CustomizationStore | None = None,
        customization_token_budget: int = 20000,
        mcp_providers: Iterable[McpToolProvider] = (),
        side_chat_store: SideChatStore | None = None,
        file_storage: FileStorage | None = None,
        command_executor: CommandExecutor | None = None,
        side_chat_blocked_tools: Iterable[str] | None = None,
        context_compressor: ContextCompressor | None = None,
        steer_broker: SessionSteerBroker | None = None,
        max_cycles: int = 8,
        max_repeat_calls: int = 2,
        max_history_messages: int = 40,
        compress_trigger_messages: int = 24,
        compress_trigger_chars: int = 12000,
        compress_keep_recent: int = 10,
        memory_recent_days: int = 2,
    ) -> None:
        self.model_client = model_client
        self.session_store = session_store
        self.tool_reviewer = tool_reviewer
        self._tools: dict[str, Tool] = {t.spec.name: t for t in tools}
        self.instruction = instruction
        self.user_id = user_id
        self.memory_store = memory_store
        self.customization_store = customization_store
        self.customization_token_budget = max(100, customization_token_budget)
        self.mcp_providers: list[McpToolProvider] = list(mcp_providers)
        self.side_chat_store = side_chat_store
        self.file_storage = file_storage
        self.command_executor = command_executor
        self.side_chat_blocked_tools: set[str] = (
            set(side_chat_blocked_tools)
            if side_chat_blocked_tools is not None
            else set(DEFAULT_SIDE_CHAT_BLOCKED_TOOLS)
        )
        self.context_compressor = context_compressor
        self.steer_broker: SessionSteerBroker = (
            steer_broker if steer_broker is not None else SessionSteerBroker()
        )
        self.max_cycles = max_cycles
        self.max_repeat_calls = max_repeat_calls
        self.max_history_messages = max_history_messages
        self.compress_trigger_messages = compress_trigger_messages
        self.compress_trigger_chars = compress_trigger_chars
        self.compress_keep_recent = compress_keep_recent
        self.memory_recent_days = memory_recent_days

    # ── 会话与工具注册管理 ────────────────────────────────────────────────

    async def create_session(
        self,
        *,
        session_id: str | None = None,
        title: str = "",
        user_id: str | None = None,
        execution_target: ExecutionTarget = ExecutionTarget.CLOUD,
        command_mode: CommandPermissionMode = CommandPermissionMode.REQUEST_REVIEW,
    ) -> Session:
        owner = user_id or self.user_id
        session = (
            Session(
                id=session_id,
                user_id=owner,
                title=title,
                execution_target=execution_target,
                command_mode=command_mode,
            )
            if session_id
            else Session(
                user_id=owner,
                title=title,
                execution_target=execution_target,
                command_mode=command_mode,
            )
        )
        await self.session_store.save(session)
        return session

    async def update_session_execution_settings(
        self,
        session_id: str,
        *,
        user_id: str | None = None,
        execution_target: ExecutionTarget | None = None,
        command_mode: CommandPermissionMode | None = None,
        clear_prefixes: bool = False,
    ) -> Session:
        """更新并持久化指定会话的工作环境与命令权限模式（不存在时按该 session_id 初始化）。"""
        owner = self._resolve_owner(user_id)
        session = await self.get_session(session_id, user_id=owner)
        if session is None:
            session = Session(id=session_id, user_id=owner, title="")
        if execution_target is not None:
            session.execution_target = execution_target
        if command_mode is not None:
            session.command_mode = command_mode
        if clear_prefixes:
            session.metadata.pop("allowed_command_prefixes", None)
        await self.session_store.save(session)
        return session

    def _resolve_owner(self, user_id: str | None = None) -> str:
        return (user_id or self.user_id).strip() or self.user_id

    @staticmethod
    def _is_admin_only_tool(tool: Tool) -> bool:
        return bool(getattr(tool, "admin_only", False))

    async def session_owned_by_other(self, session_id: str, *, user_id: str | None = None) -> bool:
        """检查 session_id 是否已被其他用户占用（用于防水平越权返回 404）。"""
        owner = self._resolve_owner(user_id)
        checker = getattr(self.session_store, "exists_for_other_user", None)
        if callable(checker):
            return bool(await checker(session_id, user_id=owner))
        existing = await self.session_store.get(session_id)
        return existing is not None and existing.user_id != owner

    async def side_chat_owned_by_other(self, side_id: str, *, user_id: str | None = None) -> bool:
        """检查 side_id 是否已被其他用户占用（用于防水平越权返回 404）。"""
        if self.side_chat_store is None:
            return False
        owner = self._resolve_owner(user_id)
        checker = getattr(self.side_chat_store, "exists_for_other_user", None)
        if callable(checker):
            return bool(await checker(side_id, user_id=owner))
        existing = await self.side_chat_store.get(side_id)
        return existing is not None and existing.user_id != owner

    async def get_session(self, session_id: str, *, user_id: str | None = None) -> Session | None:
        owner = self._resolve_owner(user_id)
        session = await self.session_store.get(session_id, user_id=owner)
        if session is None:
            return None
        if user_id is not None and session.user_id != owner:
            return None
        return session

    async def list_sessions(self, *, user_id: str | None = None) -> list[Session]:
        owner = self._resolve_owner(user_id)
        sessions = await self.session_store.list_sessions(user_id=owner)
        if user_id is not None:
            return [s for s in sessions if s.user_id == owner]
        return sessions

    def registered_tools(self) -> dict[str, Tool]:
        """返回当前已注册的工具映射副本（含内置工具及动态注册的 MCP 工具）。"""
        return dict(self._tools)

    def register_tools(self, tools: Iterable[Tool]) -> list[str]:
        """动态注册或替换工具（例如 MCP 客户端在生命周期启动后注册远端工具）。"""
        registered: list[str] = []
        for tool in tools:
            name = tool.spec.name
            self._tools[name] = tool
            registered.append(name)
        return registered

    def unregister_tools(
        self,
        tool_names: Iterable[str] | None = None,
        *,
        prefix: str | None = None,
    ) -> list[str]:
        """按工具名列表或前缀移除动态注册的工具，返回实际移除的工具名列表。"""
        removed: list[str] = []
        if tool_names is not None:
            for name in list(tool_names):
                if name in self._tools:
                    del self._tools[name]
                    removed.append(name)
        if prefix:
            for name in [k for k in self._tools if k.startswith(prefix)]:
                del self._tools[name]
                removed.append(name)
        return removed

    def side_chat_allowed_tools(self, *, is_admin: bool = True) -> dict[str, Tool]:
        """侧边追问允许的只读工具集合：物理级排除 remember、所有 DANGEROUS 高危工具及非管理员不可见的 admin_only 工具。"""
        return {
            name: tool
            for name, tool in self._tools.items()
            if name not in self.side_chat_blocked_tools
            and tool.spec.risk_level != ToolRiskLevel.DANGEROUS
            and (is_admin or not self._is_admin_only_tool(tool))
        }

    async def _all_tools(self, *, force_refresh_mcp: bool = False, is_admin: bool = True) -> dict[str, Tool]:
        """合并内置工具与已配置 MCP 远端工具（按需异步拉取并缓存；非管理员自动过滤 admin_only 工具）。"""
        merged: dict[str, Tool] = {
            name: tool
            for name, tool in self._tools.items()
            if is_admin or not self._is_admin_only_tool(tool)
        }
        for provider in self.mcp_providers:
            if not provider.configured:
                continue
            try:
                remote_tools = await provider.list_tools(force_refresh=force_refresh_mcp)
            except Exception as exc:  # noqa: BLE001
                logger.warning("[MCP:%s] 获取工具列表异常，已忽略: %s", provider.server_name, exc)
                continue
            for tool in remote_tools:
                if is_admin or not self._is_admin_only_tool(tool):
                    merged[tool.spec.name] = tool
        return merged

    async def _side_chat_all_allowed_tools(self, *, is_admin: bool = True) -> dict[str, Tool]:
        """侧边追问允许的全部只读工具（含只读 MCP 工具，仍物理屏蔽 remember、高危与非管理员 admin_only 工具）。"""
        all_tools = await self._all_tools(is_admin=is_admin)
        return {
            name: tool
            for name, tool in all_tools.items()
            if name not in self.side_chat_blocked_tools and tool.spec.risk_level != ToolRiskLevel.DANGEROUS
        }

    def list_mcp_servers(self) -> list[dict[str, Any]]:
        """返回已注册 MCP Server 的脱敏状态快照。"""
        return [provider.status_snapshot() for provider in self.mcp_providers]

    async def reload_mcp_tools(self) -> list[dict[str, Any]]:
        """强制重新拉取所有已配置 MCP Server 的工具清单并返回最新状态。"""
        await self._all_tools(force_refresh_mcp=True)
        return self.list_mcp_servers()

    # ── 上下文治理与动态指令委托 ──────────────────────────────────────────

    @staticmethod
    def _split_memory_sections(memory_context: str) -> list[tuple[str, str]]:
        return split_memory_sections(memory_context)

    @staticmethod
    def _compose_governed_instruction(base_instruction: str, governed: GovernedCustomizations) -> str:
        return compose_governed_instruction(base_instruction, governed)

    @staticmethod
    def _extract_activated_mcp_tools(session: Session) -> set[str]:
        return extract_activated_mcp_tools(session)

    @staticmethod
    def _prepare_turn_tools(
        base_tools: dict[str, Tool],
        *,
        activated: set[str],
        on_activate: Callable[[set[str]], None] | None = None,
    ) -> dict[str, Tool]:
        return prepare_turn_tools(base_tools, activated=activated, on_activate=on_activate)

    async def _compose_runtime_instruction(
        self,
        base_instruction: str,
        governed: GovernedCustomizations,
        *,
        session: Session,
        is_admin: bool,
    ) -> str:
        """在受预算治理的指令基础上，动态注入当前会话的命令执行环境（OS / 默认 Shell / 根目录与语法提示）。"""
        text = self._compose_governed_instruction(base_instruction, governed)
        if self.command_executor is None or "run_command" not in governed.active_tool_names:
            return text
        describer = getattr(self.command_executor, "describe_session_environment", None)
        if not callable(describer):
            return text
        try:
            env_desc = str(
                await describer(
                    user_id=session.user_id,
                    target=session.execution_target,
                    is_admin=is_admin,
                )
            ).strip()
        except Exception as exc:  # noqa: BLE001
            logger.debug("[Shell] 动态组装执行环境说明失败，已忽略: %s", exc)
            return text
        if not env_desc:
            return text
        return f"{text}\n\n## 当前命令执行环境\n{env_desc}" if text else f"## 当前命令执行环境\n{env_desc}"

    async def _govern_customizations(
        self,
        *,
        user_id: str,
        tools_map: dict[str, Tool],
        activated_mcp_tools: Iterable[str] = (),
    ) -> GovernedCustomizations:
        return await govern_customizations(
            user_id=user_id,
            tools_map=tools_map,
            memory_store=self.memory_store,
            customization_store=self.customization_store,
            memory_recent_days=self.memory_recent_days,
            budget_tokens=self.customization_token_budget,
            activated_mcp_tools=activated_mcp_tools,
        )

    async def get_customization_usage(
        self,
        *,
        user_id: str | None = None,
        is_admin: bool = True,
    ) -> CustomizationBudgetReport:
        """返回当前用户的 Customizations Token 预算汇总与逐项明细报告。"""
        owner = self._resolve_owner(user_id)
        all_tools = await self._all_tools(is_admin=is_admin)
        governed = await self._govern_customizations(user_id=owner, tools_map=all_tools)
        return governed.report

    async def _load_memory_context(self, user_id: str) -> str:
        return await load_memory_context(
            self.memory_store,
            user_id=user_id,
            recent_days=self.memory_recent_days,
        )

    async def _maybe_compress_context(self, session: Session) -> None:
        await maybe_compress_context(
            session,
            compressor=self.context_compressor,
            session_store=self.session_store,
            trigger_messages=self.compress_trigger_messages,
            trigger_chars=self.compress_trigger_chars,
            keep_recent=self.compress_keep_recent,
        )

    async def _prepare_model_messages(
        self,
        messages: list[Message],
        *,
        user_id: str,
    ) -> list[Message]:
        return await prepare_model_messages(
            messages,
            user_id=user_id,
            file_storage=self.file_storage,
        )

    async def get_context_usage(
        self,
        session_id: str,
        *,
        model: str | None = None,
        user_id: str | None = None,
        is_admin: bool = True,
    ) -> ContextUsageReport:
        """计算指定会话当前的上下文占用、旧工具折叠效果、压缩进度与真实 token 统计。"""
        owner = self._resolve_owner(user_id)
        session = await self.get_session(session_id, user_id=owner)
        if session is None:
            raise KeyError(f"会话不存在: {session_id}")

        base_tools = await self._all_tools(is_admin=is_admin)
        activated_mcp = self._extract_activated_mcp_tools(session)
        all_tools = self._prepare_turn_tools(base_tools, activated=activated_mcp)
        governed = await self._govern_customizations(
            user_id=session.user_id,
            tools_map=all_tools,
            activated_mcp_tools=activated_mcp,
        )
        effective_instruction = self._compose_governed_instruction(self.instruction, governed)
        governed_tools = [all_tools[name].spec for name in governed.active_tool_names if name in all_tools]
        active_model = (model or str(session.metadata.get("last_model") or "")).strip()

        return compute_context_usage_report(
            session=session,
            base_instruction=self.instruction,
            effective_instruction=effective_instruction,
            memory_context=governed.memory_text,
            governed_tools=governed_tools,
            active_model=active_model,
            max_cycles=self.max_cycles,
            max_history_messages=self.max_history_messages,
            has_compressor=self.context_compressor is not None,
            compress_trigger_messages=self.compress_trigger_messages,
            compress_trigger_chars=self.compress_trigger_chars,
            compress_keep_recent=self.compress_keep_recent,
        )

    # ── 侧边追问分支（Side Chat / /btw） ──────────────────────────────────

    async def get_side_chat(self, side_id: str, *, user_id: str | None = None) -> SideChat | None:
        if self.side_chat_store is None:
            return None
        owner = self._resolve_owner(user_id)
        item = await self.side_chat_store.get(side_id, user_id=owner)
        if item is None:
            return None
        if user_id is not None and item.user_id != owner:
            return None
        return item

    async def list_side_chats(self, parent_session_id: str, *, user_id: str | None = None) -> list[SideChat]:
        if self.side_chat_store is None:
            return []
        owner = self._resolve_owner(user_id)
        items = await self.side_chat_store.list_by_parent(parent_session_id, user_id=owner)
        if user_id is not None:
            return [item for item in items if item.user_id == owner]
        return items

    async def delete_side_chat(self, side_id: str, *, user_id: str | None = None) -> bool:
        if self.side_chat_store is None:
            return False
        owner = self._resolve_owner(user_id)
        return await self.side_chat_store.delete(side_id, user_id=owner)

    async def _save_side_chat(self, side_chat: SideChat) -> None:
        if self.side_chat_store is not None:
            await self.side_chat_store.save(side_chat)

    async def run_side_turn(
        self,
        question: str,
        *,
        parent_session_id: str | None = None,
        side_id: str | None = None,
        quote: str = "",
        file_ids: list[str] | None = None,
        seed_history: list[tuple[str, str]] = (),
        user_id: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        enable_thinking: bool | None = None,
        is_admin: bool = True,
    ) -> SideTurnResult:
        """非流式侧边追问入口：复用 run_side_turn_stream，保证只读工具与独立分支落盘一致。"""
        done_payload: dict[str, Any] | None = None
        async for ev in self.run_side_turn_stream(
            question,
            parent_session_id=parent_session_id,
            side_id=side_id,
            quote=quote,
            file_ids=file_ids,
            seed_history=seed_history,
            user_id=user_id,
            provider=provider,
            model=model,
            enable_thinking=enable_thinking,
            is_admin=is_admin,
        ):
            if ev["event"] == "done":
                done_payload = ev["data"]
        if done_payload is None:
            raise RuntimeError("侧边追问未返回完成事件")
        return SideTurnResult.model_validate(done_payload)

    async def run_side_turn_stream(
        self,
        question: str,
        *,
        parent_session_id: str | None = None,
        side_id: str | None = None,
        quote: str = "",
        file_ids: list[str] | None = None,
        seed_history: list[tuple[str, str]] = (),
        user_id: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        enable_thinking: bool | None = None,
        is_admin: bool = True,
    ) -> AsyncIterator[dict[str, Any]]:
        """流式执行侧边追问分支（委托 side_chat_runner）。"""
        async for ev in execute_side_turn_stream(
            self,
            question,
            tool_event_cls=ToolEvent,
            parent_session_id=parent_session_id,
            side_id=side_id,
            quote=quote,
            file_ids=file_ids,
            seed_history=seed_history,
            user_id=user_id,
            provider=provider,
            model=model,
            enable_thinking=enable_thinking,
            is_admin=is_admin,
        ):
            yield ev

    # ── 附件校验与会话回滚 ────────────────────────────────────────────────

    async def resolve_user_attachments(
        self,
        file_ids: Iterable[str] | None,
        *,
        user_id: str | None = None,
    ) -> list[FileAttachment]:
        """对外公开的用户附件校验解析方法，供 Web 层复用。"""
        return await self._resolve_user_attachments(file_ids, user_id=self._resolve_owner(user_id))

    async def _consume_pending_steers(
        self,
        *,
        owner: str,
        session: Session,
        guard: LoopGuard,
        cycle: int,
        activated_mcp: set[str],
        all_tools: dict[str, Tool],
    ) -> list[dict[str, Any]]:
        """原子取出并落盘当前会话排队中的实时引导消息，返回需推送的 `steer_consumed` 事件列表。"""
        drained = self.steer_broker.drain(owner, session.id)
        if not drained:
            return []
        events: list[dict[str, Any]] = []
        for steer in drained:
            steer_attachments: list[FileAttachment] = []
            if steer.file_ids:
                try:
                    steer_attachments = await self._resolve_user_attachments(steer.file_ids, user_id=owner)
                except KeyError as exc:
                    logger.warning("[Session %s] 实时引导附件解析失败，已忽略: %s", session.id, exc)
                    steer_attachments = []
            for att in steer_attachments:
                session.add_artifact(att)
            if steer_attachments and "read_uploaded_file" in all_tools:
                activated_mcp.add("read_uploaded_file")
                session.metadata["activated_mcp_tools"] = sorted(activated_mcp)
            steer_text = steer.message.strip() or ("请查看并分析我补充上传的附件。" if steer_attachments else "")
            if not steer_text and not steer_attachments:
                continue
            session.append(Message.user(steer_text, attachments=steer_attachments))
            await self.session_store.save(session)
            events.append(
                {
                    "event": "steer_consumed",
                    "data": {
                        "steer_id": steer.id,
                        "message": steer_text,
                        "attachments": [att.model_dump(mode="json") for att in steer_attachments],
                        "cycle": cycle,
                    },
                }
            )
        if events:
            guard.reset()
            logger.info(
                "[Session %s | Cycle %d] 已消费 %d 条实时引导消息并重置 LoopGuard。",
                session.id,
                cycle,
                len(events),
            )
        return events

    async def _resolve_user_attachments(
        self,
        file_ids: Iterable[str] | None,
        *,
        user_id: str,
    ) -> list[FileAttachment]:
        """解析并校验属于当前用户的 file_ids；任一缺失或越权均抛出 KeyError。"""
        clean_ids: list[str] = []
        seen: set[str] = set()
        for raw in file_ids or ():
            fid = str(raw or "").strip()
            if fid and fid not in seen:
                seen.add(fid)
                clean_ids.append(fid)
        if not clean_ids:
            return []
        if self.file_storage is None:
            raise KeyError("当前服务未启用文件存储。")
        resolved: list[FileAttachment] = []
        for fid in clean_ids:
            meta = await self.file_storage.get_meta(fid, user_id=user_id)
            if meta is None:
                raise KeyError(f"文件 {fid} 不存在。")
            resolved.append(meta)
        return resolved

    async def rollback_session(
        self,
        session_id: str,
        snapshot_id: str,
        *,
        user_id: str | None = None,
    ) -> SessionSnapshot:
        owner = self._resolve_owner(user_id)
        session = await self.get_session(session_id, user_id=owner)
        if session is None:
            raise KeyError(f"会话不存在: {session_id}")
        target = session.rollback_to(snapshot_id)
        await self.session_store.save(session)
        logger.warning(
            "[Session %s] 已回滚至快照 %s (messages=%d, summaries=%d)",
            session.id,
            target.id,
            target.message_count,
            len(session.summaries),
        )
        return target

    # ── 主对话决策循环（同步 / 流式） ─────────────────────────────────────

    async def _init_turn_session(
        self,
        *,
        user_input: str,
        session_id: str | None,
        owner: str,
        resolved_attachments: list[FileAttachment],
        execution_target: ExecutionTarget | None,
        command_mode: CommandPermissionMode | None,
    ) -> tuple[Session, str]:
        session = await self.get_session(session_id, user_id=owner) if session_id else None
        fallback_title = user_input[:40] or (resolved_attachments[0].filename[:40] if resolved_attachments else "新对话")
        if session is None:
            session = Session(
                id=session_id or Session().id,
                user_id=owner,
                title=fallback_title,
            )
        elif not session.title:
            session.title = fallback_title
        if execution_target is not None:
            session.execution_target = execution_target
        if command_mode is not None:
            session.command_mode = command_mode
        return session, fallback_title

    @staticmethod
    def _record_run_command_audit(session: Session, tool_call: ToolCall, tool_result: ToolResult) -> None:
        if tool_call.name == "run_command":
            session.record_command_audit(
                {
                    "command": str(tool_call.arguments.get("command") or ""),
                    "cwd": str(tool_call.arguments.get("cwd") or ""),
                    "target": session.execution_target.value,
                    "mode": session.command_mode.value,
                    "approved": tool_result.approved,
                    "success": tool_result.success,
                }
            )

    async def run_turn(
        self,
        user_input: str,
        *,
        session_id: str | None = None,
        user_id: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        enable_thinking: bool | None = None,
        is_admin: bool = True,
        file_ids: list[str] | None = None,
        execution_target: ExecutionTarget | None = None,
        command_mode: CommandPermissionMode | None = None,
    ) -> TurnResult:
        owner = self._resolve_owner(user_id)
        resolved_attachments = await self._resolve_user_attachments(file_ids, user_id=owner)
        session, fallback_title = await self._init_turn_session(
            user_input=user_input,
            session_id=session_id,
            owner=owner,
            resolved_attachments=resolved_attachments,
            execution_target=execution_target,
            command_mode=command_mode,
        )

        user_token = current_user_id.set(owner)
        sess_token = current_session_id.set(session.id)
        admin_token = current_is_admin.set(is_admin)
        target_token = current_execution_target.set(session.execution_target)
        mode_token = current_command_mode.set(session.command_mode)
        turn_generated: list[FileAttachment] = []
        gen_token = current_turn_generated_files.set(turn_generated)
        art_token = current_session_artifacts.set(session.artifacts)
        chg_token = current_turn_file_changes.set(session.file_changes)
        try:
            snapshot = session.create_snapshot(label=f"before_turn:{fallback_title[:20]}")
            for att in resolved_attachments:
                session.add_artifact(att)
            session.append(Message.user(user_input, attachments=resolved_attachments))
            await self.session_store.save(session)

            guard = LoopGuard(max_repeat_calls=self.max_repeat_calls)
            base_tools = await self._all_tools(is_admin=is_admin)
            activated_mcp = self._extract_activated_mcp_tools(session)

            def _persist_activated(names: set[str]) -> None:
                session.metadata["activated_mcp_tools"] = sorted(names)

            all_tools = self._prepare_turn_tools(
                base_tools,
                activated=activated_mcp,
                on_activate=_persist_activated,
            )
            tool_events: list[ToolEvent] = []
            last_model_name = ""

            for cycle in range(1, self.max_cycles + 1):
                await self._maybe_compress_context(session)
                governed = await self._govern_customizations(
                    user_id=session.user_id,
                    tools_map=all_tools,
                    activated_mcp_tools=activated_mcp,
                )
                effective_instruction = await self._compose_runtime_instruction(
                    self.instruction,
                    governed,
                    session=session,
                    is_admin=is_admin,
                )
                governed_tool_specs = [
                    all_tools[name].spec for name in governed.active_tool_names if name in all_tools
                ]
                active_messages = await self._prepare_model_messages(
                    list(session.messages[session.summarized_until :]),
                    user_id=session.user_id,
                )
                latest_summary = session.latest_summary.content if session.latest_summary else ""

                logger.info(
                    "[Session %s | Cycle %d/%d] 请求模型决策 (provider=%s, model=%s)...",
                    session.id,
                    cycle,
                    self.max_cycles,
                    provider or "default",
                    model or "default",
                )
                context = AgentContext(
                    session_id=session.id,
                    user_id=session.user_id,
                    provider=provider,
                    model=model,
                    enable_thinking=enable_thinking,
                    instruction=effective_instruction,
                    summary=latest_summary,
                    memory_context=governed.memory_text,
                    messages=active_messages,
                    tools=governed_tool_specs,
                    cycle=cycle,
                    max_cycles=self.max_cycles,
                    max_history_messages=self.max_history_messages,
                )

                response = await self.model_client.generate(context)
                if response.model_name:
                    last_model_name = response.model_name
                    session.metadata["last_model"] = response.model_name
                _record_session_usage(session, response.usage)

                final_attachments = list(turn_generated) if not response.tool_calls else []
                session.append(
                    Message.assistant(
                        content=response.content,
                        tool_calls=response.tool_calls,
                        model_name=response.model_name or None,
                        attachments=final_attachments,
                        reasoning=response.reasoning,
                    )
                )
                await self.session_store.save(session)

                if not response.tool_calls:
                    logger.info("[Session %s | Cycle %d] 模型给出最终回复，本轮结束。", session.id, cycle)
                    return TurnResult(
                        session_id=session.id,
                        reply=response.content,
                        cycles=cycle,
                        stopped_reason="completed",
                        snapshot_id=snapshot.id,
                        model_name=last_model_name,
                        tool_events=tool_events,
                    )

                for tool_call in response.tool_calls:
                    result = await self._handle_tool_call(session, tool_call, guard, allowed_tools=all_tools)
                    current_command_mode.set(session.command_mode)
                    self._record_run_command_audit(session, tool_call, result)
                    session.append(Message.tool(result))
                    await self.session_store.save(session)

                    tool_events.append(
                        ToolEvent(
                            cycle=cycle,
                            tool_name=tool_call.name,
                            arguments=tool_call.arguments,
                            approved=result.approved,
                            success=result.success,
                            summary=result.output if result.success else (result.error or ""),
                        )
                    )

            limit_reply = f"已达到最大循环次数上限（{self.max_cycles} 轮），本轮决策自动结束。你可以继续补充指令接着聊。"
            session.append(
                Message.assistant(
                    content=limit_reply,
                    model_name=last_model_name or None,
                    attachments=list(turn_generated),
                )
            )
            await self.session_store.save(session)
            logger.warning("[Session %s] 达到最大循环次数上限 (%d)，强制结束本轮。", session.id, self.max_cycles)

            return TurnResult(
                session_id=session.id,
                reply=limit_reply,
                cycles=self.max_cycles,
                stopped_reason="max_cycles",
                snapshot_id=snapshot.id,
                model_name=last_model_name,
                tool_events=tool_events,
            )
        finally:
            current_turn_file_changes.reset(chg_token)
            current_session_artifacts.reset(art_token)
            current_turn_generated_files.reset(gen_token)
            current_command_mode.reset(mode_token)
            current_execution_target.reset(target_token)
            current_session_id.reset(sess_token)
            current_user_id.reset(user_token)
            current_is_admin.reset(admin_token)

    async def run_turn_stream(
        self,
        user_input: str,
        *,
        session_id: str | None = None,
        user_id: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        enable_thinking: bool | None = None,
        is_admin: bool = True,
        file_ids: list[str] | None = None,
        execution_target: ExecutionTarget | None = None,
        command_mode: CommandPermissionMode | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """流式执行单轮决策循环：实时产出 session / status / delta / approval_required / tool_output / tool / done 事件。"""
        owner = self._resolve_owner(user_id)
        resolved_attachments = await self._resolve_user_attachments(file_ids, user_id=owner)
        session, fallback_title = await self._init_turn_session(
            user_input=user_input,
            session_id=session_id,
            owner=owner,
            resolved_attachments=resolved_attachments,
            execution_target=execution_target,
            command_mode=command_mode,
        )

        user_token = current_user_id.set(owner)
        sess_token = current_session_id.set(session.id)
        admin_token = current_is_admin.set(is_admin)
        target_token = current_execution_target.set(session.execution_target)
        mode_token = current_command_mode.set(session.command_mode)
        turn_generated: list[FileAttachment] = []
        gen_token = current_turn_generated_files.set(turn_generated)
        art_token = current_session_artifacts.set(session.artifacts)
        chg_token = current_turn_file_changes.set(session.file_changes)
        try:
            self.steer_broker.register_active(owner, session.id)
            snapshot = session.create_snapshot(label=f"before_turn:{fallback_title[:20]}")
            for att in resolved_attachments:
                session.add_artifact(att)
            session.append(Message.user(user_input, attachments=resolved_attachments))
            await self.session_store.save(session)

            tool_events: list[ToolEvent] = []
            last_model_name = ""
            partial_content: list[str] = []
            partial_reasoning: list[str] = []
            effective_max_cycles = self.max_cycles
            max_steer_bonus = 4
            steer_bonus_used = 0
            continued_by_steer = False
            steered_count = 0
            cycle = 0

            try:
                yield {
                    "event": "session",
                    "data": {"session_id": session.id, "snapshot_id": snapshot.id},
                }

                guard = LoopGuard(max_repeat_calls=self.max_repeat_calls)
                base_tools = await self._all_tools(is_admin=is_admin)
                activated_mcp = self._extract_activated_mcp_tools(session)

                def _persist_activated_stream(names: set[str]) -> None:
                    session.metadata["activated_mcp_tools"] = sorted(names)

                all_tools = self._prepare_turn_tools(
                    base_tools,
                    activated=activated_mcp,
                    on_activate=_persist_activated_stream,
                )

                while cycle < effective_max_cycles:
                    cycle += 1
                    partial_content.clear()
                    partial_reasoning.clear()
                    await self._maybe_compress_context(session)
                    governed = await self._govern_customizations(
                        user_id=session.user_id,
                        tools_map=all_tools,
                        activated_mcp_tools=activated_mcp,
                    )
                    effective_instruction = await self._compose_runtime_instruction(
                        self.instruction,
                        governed,
                        session=session,
                        is_admin=is_admin,
                    )
                    governed_tool_specs = [
                        all_tools[name].spec for name in governed.active_tool_names if name in all_tools
                    ]
                    active_messages = await self._prepare_model_messages(
                        list(session.messages[session.summarized_until :]),
                        user_id=session.user_id,
                    )
                    latest_summary = session.latest_summary.content if session.latest_summary else ""

                    logger.info(
                        "[Session %s | Cycle %d/%d] 流式请求模型决策 (provider=%s, model=%s)...",
                        session.id,
                        cycle,
                        effective_max_cycles,
                        provider or "default",
                        model or "default",
                    )
                    if continued_by_steer:
                        thinking_msg = f"已收到你的实时引导，正在调整方向继续思考（第 {cycle} 轮）…"
                        continued_by_steer = False
                    elif cycle == 1:
                        thinking_msg = "正在请求模型思考…"
                    else:
                        thinking_msg = f"正在结合工具结果继续思考（第 {cycle} 轮）…"
                    yield {
                        "event": "status",
                        "data": {
                            "phase": "thinking",
                            "cycle": cycle,
                            "message": thinking_msg,
                        },
                    }
                    context = AgentContext(
                        session_id=session.id,
                        user_id=session.user_id,
                        provider=provider,
                        model=model,
                        enable_thinking=enable_thinking,
                        instruction=effective_instruction,
                        summary=latest_summary,
                        memory_context=governed.memory_text,
                        messages=active_messages,
                        tools=governed_tool_specs,
                        cycle=cycle,
                        max_cycles=effective_max_cycles,
                        max_history_messages=self.max_history_messages,
                    )

                    stream_fn = getattr(self.model_client, "generate_stream", None)
                    if callable(stream_fn):
                        queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()

                        async def _on_delta(chunk: str) -> None:
                            await queue.put(("delta", chunk))

                        async def _on_reasoning(chunk: str) -> None:
                            await queue.put(("reasoning", chunk))

                        async def _produce() -> None:
                            try:
                                if _supports_kwarg(stream_fn, "on_reasoning"):
                                    resp = await stream_fn(context, on_delta=_on_delta, on_reasoning=_on_reasoning)
                                else:
                                    resp = await stream_fn(context, on_delta=_on_delta)
                                await queue.put(("response", resp))
                            except BaseException as exc:  # noqa: BLE001
                                await queue.put(("error", exc))

                        producer = asyncio.create_task(_produce())
                        response = None
                        try:
                            while True:
                                kind, payload = await queue.get()
                                if kind == "reasoning":
                                    if isinstance(payload, str) and payload:
                                        partial_reasoning.append(payload)
                                    yield {"event": "reasoning", "data": {"cycle": cycle, "content": payload}}
                                elif kind == "delta":
                                    if isinstance(payload, str) and payload:
                                        partial_content.append(payload)
                                    yield {"event": "delta", "data": {"cycle": cycle, "content": payload}}
                                elif kind == "response":
                                    response = payload
                                    break
                                elif kind == "error":
                                    raise payload
                        finally:
                            if not producer.done():
                                producer.cancel()
                                try:
                                    await producer
                                except asyncio.CancelledError:
                                    pass
                    else:
                        response = await self.model_client.generate(context)
                        if response.reasoning:
                            partial_reasoning.append(response.reasoning)
                            yield {"event": "reasoning", "data": {"cycle": cycle, "content": response.reasoning}}
                        if response.content and not response.tool_calls:
                            partial_content.append(response.content)
                            yield {"event": "delta", "data": {"cycle": cycle, "content": response.content}}

                    assert response is not None
                    if response.model_name:
                        last_model_name = response.model_name
                        session.metadata["last_model"] = response.model_name
                    _record_session_usage(session, response.usage)

                    final_attachments = list(turn_generated) if not response.tool_calls else []
                    session.append(
                        Message.assistant(
                            content=response.content,
                            tool_calls=response.tool_calls,
                            model_name=response.model_name or None,
                            attachments=final_attachments,
                            reasoning=response.reasoning,
                        )
                    )
                    if final_attachments:
                        turn_generated.clear()
                    await self.session_store.save(session)
                    partial_content.clear()
                    partial_reasoning.clear()

                    if not response.tool_calls:
                        # 检查点 2：模型准备结束输出 done 前，检查是否收到实时引导消息
                        steer_events = await self._consume_pending_steers(
                            owner=owner,
                            session=session,
                            guard=guard,
                            cycle=cycle,
                            activated_mcp=activated_mcp,
                            all_tools=all_tools,
                        )
                        if steer_events:
                            steered_count += len(steer_events)
                            for sev in steer_events:
                                yield sev
                            if cycle >= effective_max_cycles and steer_bonus_used < max_steer_bonus:
                                effective_max_cycles += 1
                                steer_bonus_used += 1
                            continued_by_steer = True
                            yield {
                                "event": "status",
                                "data": {
                                    "phase": "steering",
                                    "cycle": cycle,
                                    "message": "已收到你的实时引导，准备开启新一轮回复…",
                                },
                            }
                            continue

                        logger.info("[Session %s | Cycle %d] 流式输出完成，本轮结束。", session.id, cycle)
                        result = TurnResult(
                            session_id=session.id,
                            reply=response.content,
                            cycles=cycle,
                            stopped_reason="completed",
                            snapshot_id=snapshot.id,
                            model_name=last_model_name,
                            tool_events=tool_events,
                        )
                        yield {"event": "done", "data": result.model_dump(mode="json")}
                        return

                    for tool_call in response.tool_calls:
                        yield {
                            "event": "status",
                            "data": {
                                "phase": "tool",
                                "cycle": cycle,
                                "tool_name": tool_call.name,
                                "message": (
                                    "正在检查命令权限并准备执行…"
                                    if tool_call.name == "run_command"
                                    else f"正在调用工具 {tool_call.name}…"
                                ),
                            },
                        }
                        tool_queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()

                        async def _emit_tool_event(ev_payload: dict[str, Any]) -> None:
                            await tool_queue.put(("event", ev_payload))

                        async def _run_single_tool(tc: ToolCall) -> None:
                            emitter_tok = current_approval_emitter.set(_emit_tool_event)
                            try:
                                res = await self._handle_tool_call(session, tc, guard, allowed_tools=all_tools)
                                await tool_queue.put(("result", res))
                            except BaseException as exc:  # noqa: BLE001
                                await tool_queue.put(("error", exc))
                            finally:
                                current_approval_emitter.reset(emitter_tok)

                        tool_task = asyncio.create_task(_run_single_tool(tool_call))
                        tool_result: ToolResult | None = None
                        try:
                            while True:
                                kind, payload = await tool_queue.get()
                                if kind == "event":
                                    yield payload
                                elif kind == "result":
                                    tool_result = payload
                                    break
                                elif kind == "error":
                                    raise payload
                        finally:
                            if not tool_task.done():
                                tool_task.cancel()
                                try:
                                    await tool_task
                                except asyncio.CancelledError:
                                    pass

                        assert tool_result is not None
                        current_command_mode.set(session.command_mode)
                        self._record_run_command_audit(session, tool_call, tool_result)
                        session.append(Message.tool(tool_result))
                        await self.session_store.save(session)

                        ev = ToolEvent(
                            cycle=cycle,
                            tool_name=tool_call.name,
                            arguments=tool_call.arguments,
                            approved=tool_result.approved,
                            success=tool_result.success,
                            summary=tool_result.output if tool_result.success else (tool_result.error or ""),
                        )
                        tool_events.append(ev)
                        yield {"event": "tool", "data": ev.model_dump(mode="json")}

                    # 检查点 1：本轮工具全部执行完 -> 下一轮 cycle 请求模型前，原子消费排队引导消息
                    steer_events = await self._consume_pending_steers(
                        owner=owner,
                        session=session,
                        guard=guard,
                        cycle=cycle,
                        activated_mcp=activated_mcp,
                        all_tools=all_tools,
                    )
                    if steer_events:
                        steered_count += len(steer_events)
                        for sev in steer_events:
                            yield sev
                        if cycle >= effective_max_cycles and steer_bonus_used < max_steer_bonus:
                            effective_max_cycles += 1
                            steer_bonus_used += 1
                        continued_by_steer = True
            except (asyncio.CancelledError, GeneratorExit):
                if partial_content or partial_reasoning:
                    text = "".join(partial_content).strip()
                    reasoning_text = "".join(partial_reasoning).strip()
                    stopped_content = f"{text}\n\n（已停止生成）" if text else "（已停止生成）"
                    session.append(
                        Message.assistant(
                            content=stopped_content,
                            model_name=last_model_name or (f"{provider}/{model}" if provider and model else None),
                            attachments=list(turn_generated),
                            reasoning=reasoning_text,
                        )
                    )
                    try:
                        await asyncio.shield(self.session_store.save(session))
                    except BaseException:  # noqa: BLE001
                        pass
                elif not tool_events and steered_count == 0:
                    try:
                        session.rollback_to(snapshot.id)
                        await asyncio.shield(self.session_store.save(session))
                    except BaseException:  # noqa: BLE001
                        pass
                logger.info("[Session %s] 流式生成已被用户取消。", session.id)
                raise

            limit_reply = f"已达到最大循环次数上限（{effective_max_cycles} 轮），本轮决策自动结束。你可以继续补充指令接着聊。"
            session.append(
                Message.assistant(
                    content=limit_reply,
                    model_name=last_model_name or None,
                    attachments=list(turn_generated),
                )
            )
            await self.session_store.save(session)
            yield {"event": "delta", "data": {"cycle": cycle, "content": limit_reply}}
            result = TurnResult(
                session_id=session.id,
                reply=limit_reply,
                cycles=cycle,
                stopped_reason="max_cycles",
                snapshot_id=snapshot.id,
                model_name=last_model_name,
                tool_events=tool_events,
            )
            yield {"event": "done", "data": result.model_dump(mode="json")}
        finally:
            self.steer_broker.unregister_active(owner, session.id)
            current_turn_file_changes.reset(chg_token)
            current_session_artifacts.reset(art_token)
            current_turn_generated_files.reset(gen_token)
            current_command_mode.reset(mode_token)
            current_execution_target.reset(target_token)
            current_session_id.reset(sess_token)
            current_user_id.reset(user_token)
            current_is_admin.reset(admin_token)

    async def _handle_tool_call(
        self,
        session: Session,
        tool_call: ToolCall,
        guard: LoopGuard,
        *,
        allowed_tools: dict[str, Tool] | None = None,
    ) -> ToolResult:
        registry = self._tools if allowed_tools is None else allowed_tools
        tool = registry.get(tool_call.name)
        if tool is None and tool_call.name in ("load_tools", "load_mcp_tools"):
            alt_name = "load_mcp_tools" if tool_call.name == "load_tools" else "load_tools"
            tool = registry.get(alt_name)
        if tool is None:
            if allowed_tools is not None and tool_call.name in self._tools:
                logger.warning("[SideChat] 物理拦截未授权写入/记忆工具: %s", tool_call.name)
                return ToolResult(
                    tool_call_id=tool_call.id,
                    tool_name=tool_call.name,
                    success=False,
                    approved=False,
                    error=(
                        f"侧边问答为只读讨论模式，已禁止调用 `{tool_call.name}`"
                        "（不允许写入主会话或长期记忆）。"
                    ),
                )
            logger.warning("[Tool] 模型请求了未注册的工具: %s", tool_call.name)
            return ToolResult(
                tool_call_id=tool_call.id,
                tool_name=tool_call.name,
                success=False,
                approved=False,
                error=f"未注册的工具 `{tool_call.name}`",
            )

        guard_res = guard.check_and_record(tool_call)
        if not guard_res.allowed:
            logger.warning("[Guard] 拦截工具 %s: %s", tool_call.name, guard_res.reason)
            return ToolResult(
                tool_call_id=tool_call.id,
                tool_name=tool_call.name,
                success=False,
                approved=False,
                error=guard_res.reason,
            )

        decision = await self.tool_reviewer.review(session, tool.spec, tool_call)
        if not decision.approved:
            logger.warning(
                "[Review:%s] 拒绝工具 %s(%s): %s",
                decision.reviewer,
                tool_call.name,
                tool_call.arguments,
                decision.reason,
            )
            return ToolResult(
                tool_call_id=tool_call.id,
                tool_name=tool_call.name,
                success=False,
                approved=False,
                error=decision.reason or "审核未通过",
            )

        logger.info("[Tool] 审核通过，执行 %s(%s)", tool_call.name, tool_call.arguments)
        try:
            output = await tool.execute(tool_call.arguments)
            return ToolResult(
                tool_call_id=tool_call.id,
                tool_name=tool_call.name,
                success=True,
                approved=True,
                output=output,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("[Tool] 执行 %s 异常", tool_call.name)
            return ToolResult(
                tool_call_id=tool_call.id,
                tool_name=tool_call.name,
                success=False,
                approved=True,
                error=str(exc),
            )
