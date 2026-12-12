"""Web 端交互式审批代理（ApprovalBroker）与分级工具审核器（WebToolReviewer）。

核心流程：
- `SAFE` / `MODERATE`：自动放行（黑名单除外）
- `run_command`：
  1. 灾难级硬底线拦截（全模式含 Turbo 强制生效）
  2. `turbo`：本会话免审批放行
  3. `auto`：云端 Docker 沙箱可用时自动放行；本地环境仅放行安全只读命令，其余进入审批
  4. 本会话前缀白名单 `session.allowed_command_prefixes()` 命中时自动放行（严禁链式拼接绕过）
  5. `request_review` 或未命中放行规则：
     - 有流式审批通道（`current_approval_emitter`）-> 推送 `approval_required` 并挂起 Future（带超时与断连取消）
     - 无审批通道（非流式 POST / `/mcp`）-> 立即快速拒绝并返回明确原因，绝不挂起死锁
     - CLI 交互模式（`cli_interactive=True`）-> 终端 `y/p/t/N` 审批
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from app.adapters.tools.shell_safety import (
    check_catastrophic_command,
    extract_command_prefix,
    is_safe_readonly_command,
    matches_allowed_prefixes,
)
from app.application.request_context import current_approval_emitter
from app.domain import (
    ApprovalAction,
    CommandPermissionMode,
    ExecutionTarget,
    ReviewDecision,
    Session,
    ToolCall,
    ToolRiskLevel,
    ToolSpec,
)

logger = logging.getLogger(__name__)


@dataclass
class PendingApproval:
    approval_id: str
    user_id: str
    session_id: str
    tool_name: str
    arguments: dict[str, Any]
    command: str
    cwd: str
    target: str
    suggested_prefix: str
    reason: str
    timeout_seconds: int
    future: asyncio.Future[ReviewDecision]
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    expires_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def to_event_payload(self) -> dict[str, Any]:
        return {
            "approval_id": self.approval_id,
            "session_id": self.session_id,
            "tool_name": self.tool_name,
            "arguments": self.arguments,
            "command": self.command,
            "cwd": self.cwd,
            "target": self.target,
            "suggested_prefix": self.suggested_prefix,
            "reason": self.reason,
            "timeout_seconds": self.timeout_seconds,
            "created_at": self.created_at.isoformat(),
            "expires_at": self.expires_at.isoformat(),
        }


class ApprovalBroker:
    """内存审批协调器：按 approval_id 管理挂起协程，严格校验 user_id 归属防止跨用户审批。"""

    def __init__(self, *, default_timeout_seconds: int = 120) -> None:
        self.default_timeout_seconds = max(5, int(default_timeout_seconds))
        self._pending: dict[str, PendingApproval] = {}

    def create(
        self,
        *,
        user_id: str,
        session_id: str,
        tool_name: str,
        arguments: dict[str, Any],
        command: str = "",
        cwd: str = "",
        target: str = ExecutionTarget.CLOUD.value,
        suggested_prefix: str = "",
        reason: str = "",
        timeout_seconds: int | None = None,
    ) -> PendingApproval:
        loop = asyncio.get_running_loop()
        ttl = max(5, int(timeout_seconds or self.default_timeout_seconds))
        now = datetime.now(timezone.utc)
        approval_id = f"apr_{uuid.uuid4().hex[:12]}"
        pending = PendingApproval(
            approval_id=approval_id,
            user_id=(user_id or "default").strip() or "default",
            session_id=session_id,
            tool_name=tool_name,
            arguments=dict(arguments),
            command=command,
            cwd=cwd,
            target=target,
            suggested_prefix=suggested_prefix,
            reason=reason,
            timeout_seconds=ttl,
            future=loop.create_future(),
            created_at=now,
            expires_at=now + timedelta(seconds=ttl),
        )
        self._pending[approval_id] = pending
        return pending

    def get(self, approval_id: str, *, user_id: str) -> PendingApproval | None:
        item = self._pending.get(approval_id)
        if item is None:
            return None
        clean_uid = (user_id or "default").strip() or "default"
        if item.user_id != clean_uid:
            return None
        return item

    def list_pending_for_user(self, user_id: str) -> list[dict[str, Any]]:
        clean_uid = (user_id or "default").strip() or "default"
        return [
            item.to_event_payload()
            for item in self._pending.values()
            if item.user_id == clean_uid and not item.future.done()
        ]

    def resolve(
        self,
        approval_id: str,
        *,
        user_id: str,
        action: ApprovalAction | str,
        reason: str = "",
    ) -> tuple[PendingApproval, ReviewDecision]:
        """由 Web 接口触发，唤醒对应的等待协程；跨用户或已失效时抛出 KeyError。"""
        item = self.get(approval_id, user_id=user_id)
        if item is None:
            raise KeyError("审批请求不存在或已失效。")
        if item.future.done():
            self._pending.pop(approval_id, None)
            raise KeyError("该审批请求已处理完成。")

        try:
            act = action if isinstance(action, ApprovalAction) else ApprovalAction(str(action).strip().lower())
        except ValueError as exc:
            raise ValueError(f"不支持的审批动作: {action}") from exc

        if act == ApprovalAction.APPROVE:
            decision = ReviewDecision(
                approved=True,
                reason="用户人工批准本次执行",
                reviewer="human",
                action=act.value,
            )
        elif act == ApprovalAction.APPROVE_PREFIX:
            prefix = item.suggested_prefix or extract_command_prefix(item.command)
            decision = ReviewDecision(
                approved=True,
                reason=f"用户批准并在本会话信任前缀 `{prefix}`" if prefix else "用户人工批准本次执行",
                reviewer="human",
                action=act.value,
                granted_prefix=prefix,
            )
        elif act == ApprovalAction.APPROVE_AND_TURBO:
            decision = ReviewDecision(
                approved=True,
                reason="用户批准并将本会话切换为 Turbo 全自动模式",
                reviewer="human",
                action=act.value,
            )
        else:
            decision = ReviewDecision(
                approved=False,
                reason=reason.strip() or "用户拒绝执行该操作。",
                reviewer="human",
                action=ApprovalAction.REJECT.value,
            )

        self._pending.pop(approval_id, None)
        if not item.future.done():
            item.future.set_result(decision)
        return item, decision

    def cancel(self, approval_id: str) -> None:
        item = self._pending.pop(approval_id, None)
        if item is not None and not item.future.done():
            item.future.cancel()

    def cancel_session(self, session_id: str) -> int:
        count = 0
        for aid, item in list(self._pending.items()):
            if item.session_id == session_id:
                self._pending.pop(aid, None)
                if not item.future.done():
                    item.future.cancel()
                count += 1
        return count

    @property
    def pending_count(self) -> int:
        return len(self._pending)


class WebToolReviewer:
    """实现 application.ports.ToolReviewer 端口的分级审核器（兼容 Web SSE 与 CLI）。"""

    def __init__(
        self,
        *,
        broker: ApprovalBroker | None = None,
        sandbox_checker: Callable[[], Awaitable[bool]] | None = None,
        cli_interactive: bool = False,
        blocked_tools: set[str] | None = None,
        interactive_dangerous_tools: set[str] | None = None,
        approval_timeout_seconds: int = 120,
    ) -> None:
        self.broker = broker or ApprovalBroker(default_timeout_seconds=approval_timeout_seconds)
        self._sandbox_checker = sandbox_checker
        self.cli_interactive = cli_interactive
        self.blocked_tools = blocked_tools or set()
        self.interactive_dangerous_tools = (
            set(interactive_dangerous_tools)
            if interactive_dangerous_tools is not None
            else {"run_command"}
        )
        self.approval_timeout_seconds = max(5, int(approval_timeout_seconds))

    async def _is_sandbox_available(self) -> bool:
        if self._sandbox_checker is None:
            return False
        try:
            return bool(await self._sandbox_checker())
        except Exception:  # noqa: BLE001
            return False

    async def review(
        self,
        session: Session,
        tool_spec: ToolSpec,
        tool_call: ToolCall,
    ) -> ReviewDecision:
        if tool_call.name in self.blocked_tools:
            return ReviewDecision(
                approved=False,
                reason=f"工具 `{tool_call.name}` 当前处于策略禁用名单中。",
                reviewer="policy",
            )

        if tool_spec.risk_level in (ToolRiskLevel.SAFE, ToolRiskLevel.MODERATE):
            return ReviewDecision(approved=True, reason="低/中风险工具自动放行", reviewer="policy")

        # 针对 run_command 的会话级分级策略与硬底线保护
        if tool_call.name == "run_command":
            command = str(tool_call.arguments.get("command") or "").strip()
            cwd = str(tool_call.arguments.get("cwd") or "").strip()
            target = session.execution_target
            mode = session.command_mode
            sandbox_ok = (target == ExecutionTarget.CLOUD) and (await self._is_sandbox_available())

            # 1. 全模式不可绕过的灾难级硬拦截
            hard_block = check_catastrophic_command(command, is_sandbox=sandbox_ok)
            if hard_block is not None:
                return ReviewDecision(approved=False, reason=hard_block, reviewer="safety_hard_block")

            # 2. Turbo 模式：本会话免审批直接放行
            if mode == CommandPermissionMode.TURBO:
                return ReviewDecision(
                    approved=True,
                    reason="本会话处于 Turbo 模式，自动放行命令执行",
                    reviewer="turbo",
                )

            # 3. Auto 模式：云端沙箱自动放行；本地环境仅安全只读命令自动放行
            if mode == CommandPermissionMode.AUTO:
                if target == ExecutionTarget.CLOUD and sandbox_ok:
                    return ReviewDecision(
                        approved=True,
                        reason="云端 Docker 沙箱 Auto 模式自动放行",
                        reviewer="sandbox_auto",
                    )
                if target == ExecutionTarget.LOCAL and is_safe_readonly_command(command):
                    return ReviewDecision(
                        approved=True,
                        reason="本地 Auto 模式自动放行安全只读命令",
                        reviewer="readonly_auto",
                    )

            # 4. 本会话已信任的命令前缀白名单
            matched_prefix = matches_allowed_prefixes(command, session.allowed_command_prefixes())
            if matched_prefix:
                return ReviewDecision(
                    approved=True,
                    reason=f"命中本会话已信任前缀 `{matched_prefix}`，自动放行",
                    reviewer="session_prefix",
                )

            reason_hint = (
                f"请求在{'云端沙箱' if target == ExecutionTarget.CLOUD else '本地电脑'}执行命令"
                if mode == CommandPermissionMode.REQUEST_REVIEW
                else "当前环境或命令超出 Auto 自动放行范围，需要人工确认"
            )
            return await self._request_human_approval(
                session=session,
                tool_spec=tool_spec,
                tool_call=tool_call,
                command=command,
                cwd=cwd,
                target=target.value,
                suggested_prefix=extract_command_prefix(command),
                reason=reason_hint,
            )

        # 其他 DANGEROUS 工具：若未开启该工具的 Web 交互审批且非 CLI 交互模式，保持原有策略即刻拒绝行为
        if tool_call.name not in self.interactive_dangerous_tools and not self.cli_interactive:
            return ReviewDecision(
                approved=False,
                reason=(
                    f"工具 `{tool_call.name}` 属于高危操作 (risk={tool_spec.risk_level.value})，"
                    "自动策略拒绝直接执行，请改用安全只读工具或向用户申请明确授权。"
                ),
                reviewer="policy",
            )

        return await self._request_human_approval(
            session=session,
            tool_spec=tool_spec,
            tool_call=tool_call,
            command="",
            cwd="",
            target=session.execution_target.value,
            suggested_prefix="",
            reason=f"工具 `{tool_call.name}` 属于高危操作 (risk={tool_spec.risk_level.value})，需要人工审批。",
        )

    async def _request_human_approval(
        self,
        *,
        session: Session,
        tool_spec: ToolSpec,
        tool_call: ToolCall,
        command: str,
        cwd: str,
        target: str,
        suggested_prefix: str,
        reason: str,
    ) -> ReviewDecision:
        emitter = current_approval_emitter.get()

        # 1. 存在 Web SSE 交互审批通道 -> 推送卡片并挂起 Future 等待用户点击
        if emitter is not None:
            pending = self.broker.create(
                user_id=session.user_id,
                session_id=session.id,
                tool_name=tool_call.name,
                arguments=tool_call.arguments,
                command=command,
                cwd=cwd,
                target=target,
                suggested_prefix=suggested_prefix,
                reason=reason,
                timeout_seconds=self.approval_timeout_seconds,
            )
            await emitter({"event": "approval_required", "data": pending.to_event_payload()})
            try:
                decision = await asyncio.wait_for(pending.future, timeout=self.approval_timeout_seconds)
            except TimeoutError:
                self.broker.cancel(pending.approval_id)
                await emitter(
                    {
                        "event": "approval_resolved",
                        "data": {
                            "approval_id": pending.approval_id,
                            "approved": False,
                            "action": "timeout",
                            "reason": "审批超时未响应，已自动拒绝执行。",
                        },
                    }
                )
                return ReviewDecision(
                    approved=False,
                    reason=f"审批超过 {self.approval_timeout_seconds} 秒未响应，已自动拒绝执行。",
                    reviewer="timeout",
                    action="timeout",
                )
            except asyncio.CancelledError:
                self.broker.cancel(pending.approval_id)
                raise

            # 审批动作带来的会话权限升级
            if decision.approved:
                if decision.action == ApprovalAction.APPROVE_PREFIX.value and decision.granted_prefix:
                    session.add_allowed_command_prefix(decision.granted_prefix)
                elif decision.action == ApprovalAction.APPROVE_AND_TURBO.value:
                    session.command_mode = CommandPermissionMode.TURBO

            await emitter(
                {
                    "event": "approval_resolved",
                    "data": {
                        "approval_id": pending.approval_id,
                        "approved": decision.approved,
                        "action": decision.action,
                        "reason": decision.reason,
                        "granted_prefix": decision.granted_prefix,
                        "command_mode": session.command_mode.value,
                        "allowed_command_prefixes": session.allowed_command_prefixes(),
                    },
                }
            )
            return decision

        # 2. CLI 交互模式 -> 终端确认
        if self.cli_interactive:
            prefix_hint = f" / [p] 信任前缀 `{suggested_prefix}`" if suggested_prefix else ""
            prompt = (
                f"\n[人工审核] 模型请求执行高危工具 `{tool_call.name}` (target={target})\n"
                f"  参数: {tool_call.arguments}\n"
                f"  是否批准? [y] 允许一次{prefix_hint} / [t] 本会话切 Turbo / [N] 拒绝: "
            )
            answer = (await asyncio.to_thread(input, prompt)).strip().lower()
            if answer in ("y", "yes"):
                return ReviewDecision(approved=True, reason="CLI 人工确认通过", reviewer="human", action="approve")
            if answer == "p" and suggested_prefix:
                session.add_allowed_command_prefix(suggested_prefix)
                return ReviewDecision(
                    approved=True,
                    reason=f"CLI 人工批准并信任前缀 `{suggested_prefix}`",
                    reviewer="human",
                    action="approve_prefix",
                    granted_prefix=suggested_prefix,
                )
            if answer in ("t", "turbo"):
                session.command_mode = CommandPermissionMode.TURBO
                return ReviewDecision(
                    approved=True,
                    reason="CLI 人工批准并切换至 Turbo 模式",
                    reviewer="human",
                    action="approve_and_turbo",
                )
            return ReviewDecision(
                approved=False,
                reason="用户人工审批拒绝了本次高危工具调用。",
                reviewer="human",
                action="reject",
            )

        # 3. 非流式 POST / `/mcp` 入口无交互通道 -> 立即快速失败，绝不挂起死锁
        return ReviewDecision(
            approved=False,
            reason=(
                f"工具 `{tool_call.name}` 属于高危操作 (risk={tool_spec.risk_level.value})，"
                "当前为非流式或 MCP 调用且无交互审批通道，已立即拒绝执行。"
                "请改在 Web 流式界面审批，或先将该会话切换为允许自动执行的模式（Auto / Turbo）。"
            ),
            reviewer="policy",
            action="no_channel",
        )
