"""上下文治理、扩展预算裁剪、附件消息视图组装、用量统计与滚动摘要压缩。"""

from __future__ import annotations

import json
import logging
from typing import Iterable

from app.domain import (
    AgentContext,
    ContextUsageReport,
    CustomizationCategory,
    CustomizationGovernor,
    CustomizationItem,
    CustomizationStatus,
    FileAttachment,
    GovernedCustomizations,
    Message,
    Role,
    Session,
    Tool,
    estimate_tokens,
)

from .lazy_mcp import (
    META_LOADER_NAMES,
    LoadMcpToolsMetaTool,
    compact_lazy_summary,
    is_lazy_tool,
    is_mcp_tool,
    mcp_server_name,
    meta_loader_tool_name,
)
from .ports import ContextCompressor, CustomizationStore, FileStorage, MemoryStore, SessionStore

logger = logging.getLogger(__name__)

INLINE_TEXT_ATTACHMENT_LIMIT = 4000
LARGE_FILE_PREVIEW_CHARS = 600
RECENT_IMAGE_USER_TURNS = 2


def infer_context_window(model_name: str) -> int | None:
    """按常见模型家族给出参考上下文窗口大小（仅作占比展示参考）。"""
    lower = model_name.strip().lower()
    if not lower or "offline" in lower:
        return None
    if "gemini" in lower:
        return 1_000_000
    if any(key in lower for key in ("qwen", "deepseek", "glm", "gpt-4o", "gpt-5", "minimax", "kimi")):
        return 128_000
    return 128_000


def record_session_usage(session: Session, usage: dict[str, int]) -> None:
    """将上游真实返回的 usage 记录到 session.metadata 中，便于跨重启查询累计消耗。"""
    prompt_tokens = usage.get("prompt_tokens", usage.get("input_tokens"))
    completion_tokens = usage.get("completion_tokens", usage.get("output_tokens"))
    total_tokens = usage.get("total_tokens")
    if total_tokens is None and (prompt_tokens is not None or completion_tokens is not None):
        total_tokens = (prompt_tokens or 0) + (completion_tokens or 0)

    cum = session.metadata.get("cumulative_usage")
    if not isinstance(cum, dict):
        cum = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "calls": 0}
    cum = {
        "prompt_tokens": int(cum.get("prompt_tokens", 0)) + int(prompt_tokens or 0),
        "completion_tokens": int(cum.get("completion_tokens", 0)) + int(completion_tokens or 0),
        "total_tokens": int(cum.get("total_tokens", 0)) + int(total_tokens or 0),
        "calls": int(cum.get("calls", 0)) + 1,
    }
    session.metadata["cumulative_usage"] = cum

    if prompt_tokens is not None or completion_tokens is not None or total_tokens is not None:
        session.metadata["last_usage"] = {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": total_tokens,
        }


def split_memory_sections(memory_context: str) -> list[tuple[str, str]]:
    """把 memory_context 按 `### 标题` 拆成逐项条目，方便预算面板展示明细。"""
    text = memory_context.strip()
    if not text:
        return []
    sections: list[tuple[str, str]] = []
    current_title = "长期记忆"
    current_lines: list[str] = []
    for line in text.splitlines():
        if line.startswith("### "):
            if current_lines:
                sections.append((current_title, "\n".join(current_lines).strip()))
            current_title = line[4:].strip() or "长期记忆"
            current_lines = [line]
        else:
            current_lines.append(line)
    if current_lines:
        sections.append((current_title, "\n".join(current_lines).strip()))
    return [(title, body) for title, body in sections if body]


def compose_governed_instruction(base_instruction: str, governed: GovernedCustomizations) -> str:
    sections: list[str] = []
    if base_instruction.strip():
        sections.append(base_instruction.strip())
    if governed.rules_text.strip():
        sections.append(f"## 本地规则\n{governed.rules_text.strip()}")
    if governed.skills_text.strip():
        sections.append(
            "## 可用技能（渐进式披露：仅在任务匹配时调用 `load_skill` 工具读取完整 SKILL.md）\n"
            f"{governed.skills_text.strip()}"
        )
    if governed.lazy_mcp_text.strip():
        loader_name = "load_tools" if "load_tools" in governed.active_tool_names else "load_mcp_tools"
        sections.append(
            f"## 按需可用工具目录（渐进式披露：仅在需要时调用 `{loader_name}` 激活，下一轮即可直接调用）\n"
            f"{governed.lazy_mcp_text.strip()}"
        )
    return "\n\n".join(sections)


async def load_memory_context(
    memory_store: MemoryStore | None,
    *,
    user_id: str,
    recent_days: int,
) -> str:
    if memory_store is None:
        return ""
    try:
        return await memory_store.load_context(
            user_id=user_id,
            recent_days=recent_days,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("[Memory] 加载用户 %s 的长期记忆失败，已忽略: %s", user_id, exc)
        return ""


async def govern_customizations(
    *,
    user_id: str,
    tools_map: dict[str, Tool],
    memory_store: MemoryStore | None,
    customization_store: CustomizationStore | None,
    memory_recent_days: int,
    budget_tokens: int,
    activated_mcp_tools: Iterable[str] = (),
) -> GovernedCustomizations:
    """收集 memory / rules / skills / builtin_tools / mcp_tools，经过预算治理器裁剪与渐进式披露降级。"""
    memory_context = await load_memory_context(
        memory_store,
        user_id=user_id,
        recent_days=memory_recent_days,
    )
    rules = []
    skills = []
    if customization_store is not None:
        try:
            rules = await customization_store.load_rules(user_id=user_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[Customizations] 读取本地规则失败，已忽略: %s", exc)
        try:
            skills = await customization_store.load_skills(user_id=user_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[Customizations] 读取本地技能失败，已忽略: %s", exc)

    activated_set = {str(n).strip() for n in activated_mcp_tools if str(n).strip()}
    unactivated_lazy_map = {
        name: tool for name, tool in tools_map.items() if is_lazy_tool(tool) and name not in activated_set
    }
    unactivated_lazy = list(unactivated_lazy_map.keys())
    loader_name = meta_loader_tool_name(unactivated_lazy_map) if unactivated_lazy_map else "load_mcp_tools"

    effective_tools_map = dict(tools_map)
    if unactivated_lazy and not any(k in effective_tools_map for k in META_LOADER_NAMES):
        effective_tools_map[loader_name] = LoadMcpToolsMetaTool(
            lazy_candidates=unactivated_lazy_map,
            activated=set(activated_set),
            tool_name=loader_name,
        )

    items: list[CustomizationItem] = []

    for idx, (title, body) in enumerate(split_memory_sections(memory_context), start=1):
        items.append(
            CustomizationItem(
                id=f"memory:{idx}",
                name=title,
                category=CustomizationCategory.MEMORY,
                content=body,
                source_path=f"{user_id}/memory",
            )
        )

    for rule in rules:
        items.append(
            CustomizationItem(
                id=rule.id,
                name=rule.name,
                category=CustomizationCategory.RULES,
                content=f"### 规则：{rule.name}\n{rule.content}",
                description=rule.description,
                source_path=rule.source_path,
            )
        )

    for skill in skills:
        items.append(
            CustomizationItem(
                id=skill.id,
                name=skill.name,
                category=CustomizationCategory.SKILLS,
                content=f"- `{skill.name}`: {skill.description}（按需调用 `load_skill` 读取完整说明）",
                description=skill.description,
                source_path=skill.source_path,
            )
        )

    for name, tool in effective_tools_map.items():
        if name == "load_skill" and not skills:
            continue
        if name in META_LOADER_NAMES and not unactivated_lazy:
            continue
        spec = tool.spec
        is_mcp = is_mcp_tool(tool)
        schema_text = json.dumps(
            {
                "name": spec.name,
                "description": spec.description,
                "parameters": spec.parameters,
            },
            ensure_ascii=False,
        )
        if is_lazy_tool(tool) and name not in activated_set:
            index_line = compact_lazy_summary(tool)
            if is_mcp:
                server_name = mcp_server_name(tool)
                category = CustomizationCategory.MCP_TOOLS
                source_path = f"mcp:{server_name}"
            else:
                category = CustomizationCategory.BUILTIN_TOOLS
                source_path = "builtin"
            items.append(
                CustomizationItem(
                    id=f"tool:{spec.name}",
                    name=spec.name,
                    category=category,
                    content=index_line,
                    original_tokens=estimate_tokens(schema_text),
                    status=CustomizationStatus.LAZY,
                    reason=f"按需懒加载（调用 {loader_name} 激活）",
                    description=spec.description,
                    source_path=source_path,
                )
            )
            continue

        items.append(
            CustomizationItem(
                id=f"tool:{spec.name}",
                name=spec.name,
                category=CustomizationCategory.MCP_TOOLS if is_mcp else CustomizationCategory.BUILTIN_TOOLS,
                content=schema_text,
                description=spec.description,
                source_path=f"mcp:{mcp_server_name(tool)}" if is_mcp else "builtin",
            )
        )

    governor = CustomizationGovernor(budget_tokens=budget_tokens)
    return governor.govern(items, user_id=user_id)


def _format_attachment_shape(att: FileAttachment) -> str:
    parts: list[str] = []
    if att.row_count > 0 or att.col_count > 0:
        parts.append(f"{att.row_count}行×{att.col_count}列")
    if att.char_count > 0:
        parts.append(f"{att.char_count}字")
    return "，".join(parts)


async def prepare_model_messages(
    messages: list[Message],
    *,
    user_id: str,
    file_storage: FileStorage | None,
) -> list[Message]:
    """按附件类型构建发给模型的消息视图（不修改已落盘原始会话）。"""
    user_indices = [idx for idx, m in enumerate(messages) if m.role == Role.USER]
    last_user_idx = user_indices[-1] if user_indices else -1
    recent_image_user_indices = set(user_indices[-RECENT_IMAGE_USER_TURNS:])

    prepared: list[Message] = []
    for idx, msg in enumerate(messages):
        if not msg.attachments:
            prepared.append(msg)
            continue

        if msg.role != Role.USER:
            note_lines = [
                f"[已生成文件: {att.filename} (file_id={att.id}, kind={att.kind})]"
                for att in msg.attachments
            ]
            merged = f"{msg.content}\n" + "\n".join(note_lines) if msg.content else "\n".join(note_lines)
            prepared.append(msg.model_copy(update={"content": merged, "attachments": []}))
            continue

        is_current_turn = idx == last_user_idx
        allow_visual_image = idx in recent_image_user_indices
        extra_blocks: list[str] = []
        kept_visual_attachments: list[FileAttachment] = []

        for att in msg.attachments:
            shape = _format_attachment_shape(att)
            shape_suffix = f", {shape}" if shape else ""
            if att.kind == "image":
                if allow_visual_image:
                    kept_visual_attachments.append(att)
                    extra_blocks.append(f"[图片附件: {att.filename} (file_id={att.id})]")
                else:
                    extra_blocks.append(f"[历史图片附件: {att.filename} (file_id={att.id})]")
                continue

            if not is_current_turn:
                extra_blocks.append(
                    f"[历史文件附件: {att.filename} (file_id={att.id}, kind={att.kind}{shape_suffix}，如需回看请调用 read_uploaded_file)]"
                )
                continue

            text_chunk = ""
            total_chars = att.char_count
            if file_storage is not None:
                loaded = await file_storage.read_text(
                    att.id,
                    user_id=user_id,
                    offset=0,
                    limit=INLINE_TEXT_ATTACHMENT_LIMIT + 1,
                )
                if loaded is not None:
                    _, text_chunk, total_chars, _ = loaded

            if not text_chunk:
                extra_blocks.append(
                    f"[附件: {att.filename} (file_id={att.id}, kind={att.kind}, size={att.size} bytes，无可提取纯文本)]"
                )
            elif total_chars <= INLINE_TEXT_ATTACHMENT_LIMIT:
                extra_blocks.append(
                    f"[附件: {att.filename} (file_id={att.id}, kind={att.kind}{shape_suffix})]\n{text_chunk}"
                )
            else:
                preview = text_chunk[:LARGE_FILE_PREVIEW_CHARS]
                extra_blocks.append(
                    f"[大文件附件: {att.filename} (file_id={att.id}, kind={att.kind}{shape_suffix}, 共 {total_chars} 字)]\n"
                    f"前 {LARGE_FILE_PREVIEW_CHARS} 字预览：\n{preview}\n"
                    f"...（文件内容较长，请按需调用 read_uploaded_file(file_id=\"{att.id}\", offset={LARGE_FILE_PREVIEW_CHARS}, limit=4000) 分页阅读）"
                )

        combined_content = msg.content
        if extra_blocks:
            suffix = "\n\n".join(extra_blocks)
            combined_content = f"{combined_content}\n\n{suffix}" if combined_content else suffix

        prepared.append(
            msg.model_copy(
                update={
                    "content": combined_content,
                    "attachments": kept_visual_attachments,
                }
            )
        )
    return prepared


def compute_context_usage_report(
    *,
    session: Session,
    base_instruction: str,
    effective_instruction: str,
    memory_context: str,
    governed_tools: list,
    active_model: str,
    max_cycles: int,
    max_history_messages: int,
    has_compressor: bool,
    compress_trigger_messages: int,
    compress_trigger_chars: int,
    compress_keep_recent: int,
) -> ContextUsageReport:
    """计算指定会话当前的上下文占用、旧工具折叠效果、压缩进度与真实 token 统计。"""
    latest_summary = session.latest_summary.content if session.latest_summary else ""
    active_messages = list(session.messages[session.summarized_until :])

    context = AgentContext(
        session_id=session.id,
        user_id=session.user_id,
        instruction=effective_instruction,
        summary=latest_summary,
        memory_context=memory_context,
        messages=active_messages,
        tools=governed_tools,
        max_cycles=max_cycles,
        max_history_messages=max_history_messages,
    )
    composed_system = context.composed_instruction()
    windowed = context.windowed_messages()

    active_chars = sum(len(m.content) for m in active_messages)
    folded_chars = sum(len(m.content) for m in windowed)
    total_context_chars = len(composed_system) + folded_chars

    estimated_tokens = estimate_tokens(composed_system) + sum(
        estimate_tokens(m.content) + 4 for m in windowed
    )

    last_usage = session.metadata.get("last_usage") if isinstance(session.metadata.get("last_usage"), dict) else {}
    cum_usage = (
        session.metadata.get("cumulative_usage")
        if isinstance(session.metadata.get("cumulative_usage"), dict)
        else {}
    )
    last_prompt = last_usage.get("prompt_tokens") if isinstance(last_usage.get("prompt_tokens"), int) else None
    last_completion = (
        last_usage.get("completion_tokens") if isinstance(last_usage.get("completion_tokens"), int) else None
    )
    last_total = last_usage.get("total_tokens") if isinstance(last_usage.get("total_tokens"), int) else None

    usage_source = "reported" if last_prompt is not None else "estimated"
    window_tokens = infer_context_window(active_model)
    basis_tokens = last_prompt if last_prompt is not None else estimated_tokens
    window_ratio = round(basis_tokens / window_tokens, 6) if window_tokens else None

    msg_ratio = round(len(active_messages) / compress_trigger_messages, 4)
    char_ratio = round(active_chars / compress_trigger_chars, 4)
    will_compress = (
        has_compressor
        and len(active_messages) > compress_keep_recent
        and (len(active_messages) > compress_trigger_messages or active_chars > compress_trigger_chars)
    )

    return ContextUsageReport(
        session_id=session.id,
        user_id=session.user_id,
        model_name=active_model,
        total_messages=len(session.messages),
        summarized_until=session.summarized_until,
        active_messages=len(active_messages),
        windowed_messages=len(windowed),
        summary_count=len(session.summaries),
        instruction_chars=len(base_instruction.strip()),
        memory_chars=len(memory_context.strip()),
        summary_chars=len(latest_summary.strip()),
        active_messages_chars=active_chars,
        folded_messages_chars=folded_chars,
        total_context_chars=total_context_chars,
        estimated_context_tokens=estimated_tokens,
        context_window_tokens=window_tokens,
        context_window_ratio=window_ratio,
        last_prompt_tokens=last_prompt,
        last_completion_tokens=last_completion,
        last_total_tokens=last_total,
        cumulative_prompt_tokens=int(cum_usage.get("prompt_tokens", 0)),
        cumulative_completion_tokens=int(cum_usage.get("completion_tokens", 0)),
        cumulative_total_tokens=int(cum_usage.get("total_tokens", 0)),
        model_calls=int(cum_usage.get("calls", 0)),
        usage_source=usage_source,
        compress_trigger_messages=compress_trigger_messages,
        compress_trigger_chars=compress_trigger_chars,
        compress_keep_recent=compress_keep_recent,
        compress_message_ratio=msg_ratio,
        compress_char_ratio=char_ratio,
        will_compress_next_turn=will_compress,
    )


async def maybe_compress_context(
    session: Session,
    *,
    compressor: ContextCompressor | None,
    session_store: SessionStore,
    trigger_messages: int,
    trigger_chars: int,
    keep_recent: int,
) -> None:
    if compressor is None:
        return

    covered = session.summarized_until
    active = session.messages[covered:]
    if len(active) <= keep_recent:
        return

    active_chars = sum(len(m.content) for m in active)
    if len(active) <= trigger_messages and active_chars <= trigger_chars:
        return

    split_idx = len(session.messages) - keep_recent
    while split_idx > covered and session.messages[split_idx].role == Role.TOOL:
        split_idx -= 1

    if split_idx <= covered:
        return

    to_compress = session.messages[covered:split_idx]
    prev_summary = session.latest_summary.content if session.latest_summary else ""
    try:
        new_summary = (
            await compressor.summarize(
                previous_summary=prev_summary,
                messages=to_compress,
            )
        ).strip()
    except Exception as exc:  # noqa: BLE001
        logger.warning("[Context] 生成滚动摘要失败，本轮暂沿用原历史窗口: %s", exc)
        return

    if not new_summary:
        return

    session.add_summary(covered_until=split_idx, content=new_summary)
    await session_store.save(session)
    logger.info(
        "[Session %s] 已触发上下文压缩: covered_until=%d (本次压缩 %d 条，保留最近 %d 条)",
        session.id,
        split_idx,
        len(to_compress),
        len(session.messages) - split_idx,
    )
