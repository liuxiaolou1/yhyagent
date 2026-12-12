"""侧边追问分支（Side Question / /btw）编排执行器：只读可见主对话，独立分支落盘，物理屏蔽写入与高危工具。"""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field

from app.domain import AgentContext, LoopGuard, Message, Role, Session, SideChat

from .request_context import current_is_admin, current_user_id

if TYPE_CHECKING:
    from .agent_service import AgentService, ToolEvent

logger = logging.getLogger(__name__)

DEFAULT_SIDE_CHAT_BLOCKED_TOOLS: frozenset[str] = frozenset(
    {"remember", "delete_order", "save_download_file", "save_artifact_file", "run_command"}
)

SIDE_CHAT_INSTRUCTION = (
    "你正在右侧「侧边追问（Side Question / /btw）」独立分支中与用户讨论。\n"
    "1. 上下文隔离规则（严格遵守）：\n"
    "   - 你可以看到上方主对话的完整历史与摘要作为背景参考；\n"
    "   - 本侧边分支单独保存，**绝不会写回或修改主对话历史**；\n"
    "   - 本侧边分支为只读讨论模式，已物理禁用 `remember`、`run_command` 及所有高危写操作工具，**不会也不允许写入长期记忆**。\n"
    "2. 工具使用：如有需要，你可以使用当前允许的只读工具（例如 `search_memory` 检索过往笔记、`query_order`、`web_search`、`fetch_webpage` 等）辅助回答。\n"
    "3. 回答风格：紧扣用户引用片段和追问，简洁、准确、直接给出结论。"
)


def _supports_kwarg(fn: Any, kwarg: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    if kwarg in sig.parameters:
        return True
    return any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())


class SideTurnResult(BaseModel):
    """侧边追问单轮执行完后的结构化返回值。"""

    side_id: str
    parent_session_id: str
    reply: str
    cycles: int
    stopped_reason: str  # "completed" | "max_cycles"
    model_name: str = ""
    tool_events: list[Any] = Field(default_factory=list)


async def execute_side_turn_stream(
    service: AgentService,
    question: str,
    *,
    tool_event_cls: type[ToolEvent],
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
    """流式执行侧边追问分支（仿 Antigravity /btw）。"""
    parent_id = (parent_session_id or "").strip() or "standalone"
    owner = service._resolve_owner(user_id)
    parent = await service.get_session(parent_id, user_id=owner) if parent_session_id else None
    if user_id is None and parent is not None and parent.user_id:
        owner = parent.user_id

    resolved_attachments = await service._resolve_user_attachments(file_ids, user_id=owner)

    side_chat = await service.get_side_chat(side_id, user_id=owner) if (side_id and service.side_chat_store) else None
    if side_chat is not None:
        if side_chat.parent_session_id != parent_id:
            raise ValueError(f"侧边分支 {side_chat.id} 不属于主会话 {parent_id}")
        if quote.strip():
            side_chat.quote = quote.strip()[:2000]
        if not side_chat.title:
            side_chat.title = question[:40]
    else:
        side_chat = SideChat(
            id=side_id or SideChat(parent_session_id=parent_id).id,
            parent_session_id=parent_id,
            user_id=owner,
            title=question[:40],
            quote=quote.strip()[:2000],
        )
        for role_name, content_text in seed_history[-20:]:
            clean_text = content_text.strip()
            if not clean_text:
                continue
            side_chat.append(Message.user(clean_text) if role_name == "user" else Message.assistant(clean_text))

    user_token = current_user_id.set(owner)
    admin_token = current_is_admin.set(is_admin)
    try:
        side_chat.append(Message.user(question, attachments=resolved_attachments))
        await service._save_side_chat(side_chat)

        tool_events: list[ToolEvent] = []
        last_model_name = ""
        partial_content: list[str] = []
        partial_reasoning: list[str] = []

        try:
            yield {
                "event": "session",
                "data": {"side_id": side_chat.id, "parent_session_id": side_chat.parent_session_id},
            }

            base_allowed_tools = await service._side_chat_all_allowed_tools(is_admin=is_admin)
            side_activated_mcp: set[str] = set()
            if resolved_attachments or (parent and (parent.artifacts or any(m.attachments for m in parent.messages))):
                side_activated_mcp.add("read_uploaded_file")
            allowed_tools = service._prepare_turn_tools(
                base_allowed_tools,
                activated=side_activated_mcp,
            )
            guard = LoopGuard(max_repeat_calls=service.max_repeat_calls)

            parent_summary = parent.latest_summary.content.strip() if (parent and parent.latest_summary) else ""
            parent_messages = list(parent.messages[parent.summarized_until :]) if parent else []

            instruction_parts = [SIDE_CHAT_INSTRUCTION]
            if side_chat.quote:
                instruction_parts.append(f"## 用户引用的片段\n> {side_chat.quote}")
            if resolved_attachments:
                refs = ", ".join(f"{a.filename} (file_id={a.id})" for a in resolved_attachments)
                instruction_parts.append(
                    f"## 当前关联文件\n{refs}\n（如需阅读文件更多上下文，可调用 read_uploaded_file 工具）"
                )
            side_instruction = "\n\n".join(instruction_parts)
            review_session = Session(id=side_chat.id, user_id=side_chat.user_id, title=side_chat.title)

            for cycle in range(1, service.max_cycles + 1):
                partial_content.clear()
                partial_reasoning.clear()
                governed = await service._govern_customizations(
                    user_id=side_chat.user_id,
                    tools_map=allowed_tools,
                    activated_mcp_tools=side_activated_mcp,
                )
                effective_side_instruction = service._compose_governed_instruction(side_instruction, governed)
                governed_tool_specs = [
                    allowed_tools[name].spec for name in governed.active_tool_names if name in allowed_tools
                ]
                combined_messages = await service._prepare_model_messages(
                    [*parent_messages, *side_chat.messages],
                    user_id=side_chat.user_id,
                )

                logger.info(
                    "[SideChat %s (parent=%s) | Cycle %d/%d] 流式请求模型决策 (provider=%s, model=%s)...",
                    side_chat.id,
                    side_chat.parent_session_id,
                    cycle,
                    service.max_cycles,
                    provider or "default",
                    model or "default",
                )
                context = AgentContext(
                    session_id=side_chat.id,
                    user_id=side_chat.user_id,
                    provider=provider,
                    model=model,
                    enable_thinking=enable_thinking,
                    instruction=effective_side_instruction,
                    summary=parent_summary,
                    memory_context=governed.memory_text,
                    messages=combined_messages,
                    tools=governed_tool_specs,
                    cycle=cycle,
                    max_cycles=service.max_cycles,
                    max_history_messages=service.max_history_messages,
                )

                stream_fn = getattr(service.model_client, "generate_stream", None)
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
                    response = await service.model_client.generate(context)
                    if response.reasoning:
                        partial_reasoning.append(response.reasoning)
                        yield {"event": "reasoning", "data": {"cycle": cycle, "content": response.reasoning}}
                    if response.content and not response.tool_calls:
                        partial_content.append(response.content)
                        yield {"event": "delta", "data": {"cycle": cycle, "content": response.content}}

                assert response is not None
                if response.model_name:
                    last_model_name = response.model_name
                    side_chat.metadata["last_model"] = response.model_name

                side_chat.append(
                    Message.assistant(
                        content=response.content,
                        tool_calls=response.tool_calls,
                        model_name=response.model_name or None,
                        reasoning=response.reasoning,
                    )
                )
                await service._save_side_chat(side_chat)
                partial_content.clear()
                partial_reasoning.clear()

                if not response.tool_calls:
                    result = SideTurnResult(
                        side_id=side_chat.id,
                        parent_session_id=side_chat.parent_session_id,
                        reply=response.content,
                        cycles=cycle,
                        stopped_reason="completed",
                        model_name=last_model_name,
                        tool_events=tool_events,
                    )
                    yield {"event": "done", "data": result.model_dump(mode="json")}
                    return

                for tool_call in response.tool_calls:
                    tool_result = await service._handle_tool_call(
                        review_session,
                        tool_call,
                        guard,
                        allowed_tools=allowed_tools,
                    )
                    side_chat.append(Message.tool(tool_result))
                    await service._save_side_chat(side_chat)

                    ev = tool_event_cls(
                        cycle=cycle,
                        tool_name=tool_call.name,
                        arguments=tool_call.arguments,
                        approved=tool_result.approved,
                        success=tool_result.success,
                        summary=tool_result.output if tool_result.success else (tool_result.error or ""),
                    )
                    tool_events.append(ev)
                    yield {"event": "tool", "data": ev.model_dump(mode="json")}
        except (asyncio.CancelledError, GeneratorExit):
            if partial_content or partial_reasoning:
                text = "".join(partial_content).strip()
                reasoning_text = "".join(partial_reasoning).strip()
                stopped_content = f"{text}\n\n（已停止生成）" if text else "（已停止生成）"
                side_chat.append(
                    Message.assistant(
                        content=stopped_content,
                        model_name=last_model_name or (f"{provider}/{model}" if provider and model else None),
                        reasoning=reasoning_text,
                    )
                )
                try:
                    await asyncio.shield(service._save_side_chat(side_chat))
                except BaseException:  # noqa: BLE001
                    pass
            elif not tool_events and side_chat.messages and side_chat.messages[-1].role == Role.USER:
                side_chat.messages.pop()
                try:
                    await asyncio.shield(service._save_side_chat(side_chat))
                except BaseException:  # noqa: BLE001
                    pass
            logger.info("[SideChat %s] 流式生成已被用户取消。", side_chat.id)
            raise

        limit_reply = f"侧边追问已达到最大循环次数上限（{service.max_cycles} 轮），自动结束本轮。"
        side_chat.append(Message.assistant(content=limit_reply, model_name=last_model_name or None))
        await service._save_side_chat(side_chat)
        yield {"event": "delta", "data": {"cycle": service.max_cycles, "content": limit_reply}}
        result = SideTurnResult(
            side_id=side_chat.id,
            parent_session_id=side_chat.parent_session_id,
            reply=limit_reply,
            cycles=service.max_cycles,
            stopped_reason="max_cycles",
            model_name=last_model_name,
            tool_events=tool_events,
        )
        yield {"event": "done", "data": result.model_dump(mode="json")}
    finally:
        current_user_id.reset(user_token)
        current_is_admin.reset(admin_token)
