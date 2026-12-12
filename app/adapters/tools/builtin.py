"""内置示例工具、本地长期记忆工具与外部检索工具适配。

每个工具继承领域层 domain.Tool，对外声明 ToolSpec（含风险等级与 JSON Schema）。
你可以在这里继续添加自己的业务工具（如 MySQL 查询、Commerce API 调用、MinerU 文档解析等）。
"""

from __future__ import annotations

import difflib
import fnmatch
import json
from typing import Any

from app.adapters.storage.file_storage import sanitize_filename
from app.application.ports import CommandExecutor, CustomizationStore, FileStorage, MemoryStore
from app.application.request_context import (
    find_latest_session_artifact,
    record_generated_attachment,
    resolve_active_user_id,
)
from app.config import Settings
from app.domain import FileChangeRecord, MemoryScope, Tool, ToolRiskLevel, ToolSpec

from .web_search import FetchWebpageTool, TavilySearchTool, WebSearchTool


class QueryOrderTool(Tool):
    """安全只读工具示例：查询订单状态。"""

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="query_order",
            description="只读查询订单当前状态与基本信息。",
            parameters={
                "type": "object",
                "properties": {
                    "order_id": {"type": "string", "description": "订单编号，例如 ORD-1001"},
                },
                "required": ["order_id"],
            },
            risk_level=ToolRiskLevel.SAFE,
        )

    async def execute(self, arguments: dict[str, Any]) -> str:
        order_id = str(arguments.get("order_id", "UNKNOWN"))
        # TODO: 替换为真实数据库或 COMMERCE_API_BASE_URL 查询
        return json.dumps(
            {
                "order_id": order_id,
                "status": "PENDING_REVIEW",
                "amount": 199.0,
                "note": "订单等待人工核验，无需删除",
            },
            ensure_ascii=False,
        )


class DeleteOrderTool(Tool):
    """高危写操作工具示例：用于演示 ToolReviewer 的先审后行与拒绝回传机制。"""

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="delete_order",
            description="不可逆删除订单记录（高危操作，必须经过审核批准）。",
            parameters={
                "type": "object",
                "properties": {
                    "order_id": {"type": "string", "description": "要删除的订单编号"},
                    "reason": {"type": "string", "description": "删除原因"},
                },
                "required": ["order_id"],
            },
            risk_level=ToolRiskLevel.DANGEROUS,
        )

    async def execute(self, arguments: dict[str, Any]) -> str:
        order_id = str(arguments.get("order_id", "UNKNOWN"))
        reason = str(arguments.get("reason", ""))
        return f"已删除订单 {order_id}（原因: {reason or '无'}）"


class RememberTool(Tool):
    """长期记忆写入工具：按用户和日期落盘到 MEMORY.md 或 YYYY/MM/DD.md。"""

    def __init__(self, memory_store: MemoryStore, *, user_id: str = "default") -> None:
        self._memory_store = memory_store
        self._user_id = user_id

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="remember",
            description=(
                "将需要跨会话保留的用户偏好、固定事实或当天重要结论写入本地记忆文件。"
                "scope='profile' 写入长期 MEMORY.md，scope='daily' 按当天日期写入 YYYY/MM/DD.md。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "content": {
                        "type": "string",
                        "description": "简洁明确的陈述句，例如“用户偏好使用中文和三层架构”",
                    },
                    "scope": {
                        "type": "string",
                        "enum": ["daily", "profile"],
                        "description": "daily 表示按日期记录，profile 表示写入长期画像 MEMORY.md",
                        "default": "daily",
                    },
                },
                "required": ["content"],
            },
            risk_level=ToolRiskLevel.SAFE,
        )

    async def execute(self, arguments: dict[str, Any]) -> str:
        content = str(arguments.get("content", "")).strip()
        if not content:
            raise ValueError("content 不能为空")
        raw_scope = str(arguments.get("scope", "daily")).strip().lower()
        scope = MemoryScope.PROFILE if raw_scope == "profile" else MemoryScope.DAILY
        active_user = resolve_active_user_id(self._user_id)
        entry = await self._memory_store.remember(
            content,
            user_id=active_user,
            scope=scope,
        )
        return json.dumps(
            {
                "saved": True,
                "user_id": entry.user_id,
                "scope": entry.scope.value,
                "source": entry.source,
                "content": entry.content,
            },
            ensure_ascii=False,
        )


class SearchMemoryTool(Tool):
    """长期记忆检索工具：按关键词扫描该用户本地 MEMORY.md 与历史日期笔记。"""

    def __init__(self, memory_store: MemoryStore, *, user_id: str = "default") -> None:
        self._memory_store = memory_store
        self._user_id = user_id

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="search_memory",
            description="在当前用户的本地长期记忆（MEMORY.md 与历史日期日志）中按关键词检索记录。",
            parameters={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "检索关键词（留空则返回最近的记忆条目）",
                        "default": "",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "最多返回条数（1-20）",
                        "default": 8,
                    },
                },
            },
            risk_level=ToolRiskLevel.SAFE,
        )

    async def execute(self, arguments: dict[str, Any]) -> str:
        query = str(arguments.get("query", "")).strip()
        raw_limit = arguments.get("limit", 8)
        limit = max(1, min(int(raw_limit), 20))
        active_user = resolve_active_user_id(self._user_id)
        entries = await self._memory_store.search(query, user_id=active_user, limit=limit)
        if not entries:
            return json.dumps({"matches": [], "message": "未检索到相关记忆"}, ensure_ascii=False)
        return json.dumps(
            {
                "matches": [
                    {"source": e.source, "scope": e.scope.value, "content": e.content}
                    for e in entries
                ]
            },
            ensure_ascii=False,
        )


class LoadSkillTool(Tool):
    """本地技能按需读取工具（只读安全工具，主对话与侧边追问分支均可使用）。"""

    def __init__(self, customization_store: CustomizationStore, *, user_id: str = "default") -> None:
        self._customization_store = customization_store
        self._user_id = user_id

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="load_skill",
            description="按名称只读加载本地技能目录中对应的完整 SKILL.md 说明文档（渐进式披露）。",
            parameters={
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "技能名称或技能目录名",
                    },
                },
                "required": ["name"],
            },
            risk_level=ToolRiskLevel.SAFE,
        )

    async def execute(self, arguments: dict[str, Any]) -> str:
        name = str(arguments.get("name", "")).strip()
        if not name:
            raise ValueError("技能名称 name 不能为空")
        active_user = resolve_active_user_id(self._user_id)
        found = await self._customization_store.read_skill_content(name, user_id=active_user)
        if found is None:
            return json.dumps({"found": False, "name": name, "error": f"未找到技能 `{name}`"}, ensure_ascii=False)
        source_path, content = found
        return json.dumps(
            {
                "found": True,
                "name": name,
                "source_path": source_path,
                "content": content,
            },
            ensure_ascii=False,
        )


class ReadUploadedFileTool(Tool):
    """只读读取当前用户上传或生成的文件文本内容（支持分页读取大文件与回看已折叠的历史附件）。"""

    def __init__(self, file_storage: FileStorage, *, user_id: str = "default") -> None:
        self._file_storage = file_storage
        self._user_id = user_id

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="read_uploaded_file",
            description=(
                "按 file_id 只读分页读取当前用户上传或已生成的文本/表格/文档内容。"
                "适用于查看大文件剩余片段，或回看历史轮次已折叠的文件附件。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "file_id": {
                        "type": "string",
                        "description": "附件的 file_id（例如 file_a1b2c3d4e5f6）",
                    },
                    "offset": {
                        "type": "integer",
                        "description": "起始字符偏移量（默认 0）",
                        "default": 0,
                    },
                    "limit": {
                        "type": "integer",
                        "description": "本次最多读取的字符数（1-20000，默认 4000）",
                        "default": 4000,
                    },
                },
                "required": ["file_id"],
            },
            risk_level=ToolRiskLevel.SAFE,
        )

    async def execute(self, arguments: dict[str, Any]) -> str:
        file_id = str(arguments.get("file_id", "")).strip()
        if not file_id:
            raise ValueError("file_id 不能为空")
        offset = max(0, int(arguments.get("offset", 0) or 0))
        limit = max(1, min(int(arguments.get("limit", 4000) or 4000), 20000))
        active_user = resolve_active_user_id(self._user_id)
        found = await self._file_storage.read_text(
            file_id,
            user_id=active_user,
            offset=offset,
            limit=limit,
        )
        if found is None:
            return json.dumps(
                {"found": False, "file_id": file_id, "error": "文件不存在或无权访问"},
                ensure_ascii=False,
            )
        meta, chunk, total_chars, has_more = found
        return json.dumps(
            {
                "found": True,
                "file_id": meta.id,
                "filename": meta.filename,
                "kind": meta.kind,
                "mime_type": meta.mime_type,
                "total_chars": total_chars,
                "row_count": meta.row_count,
                "col_count": meta.col_count,
                "offset": offset,
                "returned_chars": len(chunk),
                "has_more": has_more,
                "next_offset": offset + len(chunk) if has_more else total_chars,
                "content": chunk,
            },
            ensure_ascii=False,
        )


class SaveArtifactFileTool(Tool):
    """保存 Agent 生成的文档/代码/表格产物，自动计算同名文件 difflib 行级变更并挂到助手附件与会话产物列表。"""

    _tool_name: str = "save_artifact_file"

    def __init__(self, file_storage: FileStorage, *, user_id: str = "default") -> None:
        self._file_storage = file_storage
        self._user_id = user_id

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self._tool_name,
            description=(
                "将生成的报告（.md）、数据表（.csv）或代码文件保存到当前用户文件库，"
                "自动挂载到本轮回复产物卡片与会话产物列表；若本会话已有同名文件，自动生成行级 Diff 变更记录。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "filename": {
                        "type": "string",
                        "description": "生成的文件名（含扩展名），例如 analysis_report.md、summary.csv 或 app.py",
                    },
                    "content": {
                        "type": "string",
                        "description": "文件完整 UTF-8 文本内容",
                    },
                    "mime_type": {
                        "type": "string",
                        "description": "可选 MIME 类型（默认 text/plain，也可自动按扩展名识别）",
                        "default": "text/plain",
                    },
                },
                "required": ["filename", "content"],
            },
            risk_level=ToolRiskLevel.MODERATE,
        )

    async def execute(self, arguments: dict[str, Any]) -> str:
        raw_filename = str(arguments.get("filename", "")).strip()
        content = str(arguments.get("content", ""))
        mime_type = str(arguments.get("mime_type", "text/plain") or "text/plain").strip()
        if not raw_filename:
            raise ValueError("filename 不能为空")

        clean_name = sanitize_filename(raw_filename)
        active_user = resolve_active_user_id(self._user_id)
        prev_att = find_latest_session_artifact(clean_name)

        new_lines = content.splitlines()
        if prev_att is not None:
            action = "updated"
            next_version = max(1, int(getattr(prev_att, "version", 1))) + 1
            old_text = ""
            prev_loaded = await self._file_storage.read_text(
                prev_att.id,
                user_id=active_user,
                offset=0,
                limit=200000,
            )
            if prev_loaded is not None:
                old_text = prev_loaded[1]
            old_lines = old_text.splitlines()
            diff_lines = list(
                difflib.unified_diff(
                    old_lines,
                    new_lines,
                    fromfile=f"a/{clean_name}",
                    tofile=f"b/{clean_name}",
                    lineterm="",
                )
            )
            added_lines = sum(1 for line in diff_lines if line.startswith("+") and not line.startswith("+++"))
            removed_lines = sum(1 for line in diff_lines if line.startswith("-") and not line.startswith("---"))
            diff_text = "\n".join(diff_lines)
        else:
            action = "created"
            next_version = 1
            diff_lines = list(
                difflib.unified_diff(
                    [],
                    new_lines,
                    fromfile="/dev/null",
                    tofile=f"b/{clean_name}",
                    lineterm="",
                )
            )
            added_lines = len(new_lines)
            removed_lines = 0
            diff_text = "\n".join(diff_lines)

        attachment = await self._file_storage.save_bytes(
            user_id=active_user,
            filename=clean_name,
            content=content.encode("utf-8"),
            mime_type=mime_type,
            kind_override="generated",
            version=next_version,
        )
        change = FileChangeRecord(
            file_id=attachment.id,
            filename=attachment.filename,
            action=action,  # type: ignore[arg-type]
            added_lines=added_lines,
            removed_lines=removed_lines,
            diff_text=diff_text,
        )
        record_generated_attachment(attachment, change=change)
        return json.dumps(
            {
                "saved": True,
                "file_id": attachment.id,
                "filename": attachment.filename,
                "mime_type": attachment.mime_type,
                "size": attachment.size,
                "kind": attachment.kind,
                "version": attachment.version,
                "action": action,
                "added_lines": added_lines,
                "removed_lines": removed_lines,
                "char_count": attachment.char_count,
                "download_url": f"/api/files/{attachment.id}",
            },
            ensure_ascii=False,
        )


class SaveDownloadFileTool(SaveArtifactFileTool):
    """向后兼容别名：保持 `save_download_file` 工具名可用，复用完整的产物与 Diff 追踪逻辑。"""

    _tool_name: str = "save_download_file"


def _parse_eager_patterns(raw: str) -> list[str]:
    return [item.strip().lower() for item in (raw or "").split(",") if item.strip()]


def _apply_builtin_eager_policy(tools: list[Tool], raw_eager: str) -> list[Tool]:
    """按 BUILTIN_EAGER_TOOLS 给内置工具标记 lazy（常用常驻、不常用按需懒加载省 Token）。"""
    patterns = _parse_eager_patterns(raw_eager)
    all_eager = not patterns or "*" in patterns or "all" in patterns
    for tool in tools:
        name = tool.spec.name.lower()
        # load_skill 本身就是按需技能读取元工具（无技能时已自动隐藏），不二次嵌套懒加载
        if all_eager or name == "load_skill" or any(fnmatch.fnmatchcase(name, pat) for pat in patterns):
            setattr(tool, "lazy", False)
        else:
            setattr(tool, "lazy", True)
    return tools


def build_default_tools(
    settings: Settings,
    *,
    memory_store: MemoryStore | None = None,
    customization_store: CustomizationStore | None = None,
    file_storage: FileStorage | None = None,
    command_executor: CommandExecutor | None = None,
    user_id: str = "default",
) -> list[Tool]:
    """按配置组装默认工具集合。"""
    from .command_router import RunCommandTool

    tools: list[Tool] = [QueryOrderTool(), DeleteOrderTool()]
    if memory_store is not None:
        tools.append(RememberTool(memory_store, user_id=user_id))
        tools.append(SearchMemoryTool(memory_store, user_id=user_id))
    if customization_store is not None:
        tools.append(LoadSkillTool(customization_store, user_id=user_id))
    if file_storage is not None:
        tools.append(ReadUploadedFileTool(file_storage, user_id=user_id))
        tools.append(SaveArtifactFileTool(file_storage, user_id=user_id))
    if command_executor is not None and settings.shell.enabled:
        host_only = (
            settings.shell.host_enabled
            and not settings.shell.sandbox_enabled
            and not settings.shell.local_runner_enabled
        )
        tools.append(
            RunCommandTool(
                command_executor,
                file_storage=file_storage,
                user_id=user_id,
                default_timeout=settings.shell.timeout_seconds,
                max_output_chars=settings.shell.max_output_chars,
                admin_only=host_only,
            )
        )
    tools.append(
        WebSearchTool(
            searxng_base_url=settings.tools.searxng_base_url,
            tavily_api_key=settings.tools.tavily_api_key,
            timeout=settings.tools.web_fetch_timeout,
            cache_ttl=settings.tools.web_search_cache_ttl,
            enable_ddgs_fallback=True,
        )
    )
    tools.append(
        FetchWebpageTool(
            timeout=settings.tools.web_fetch_timeout,
            max_bytes=settings.tools.web_fetch_max_bytes,
            jina_reader_enabled=settings.tools.jina_reader_enabled,
        )
    )
    return _apply_builtin_eager_policy(tools, settings.tools.builtin_eager_tools)
