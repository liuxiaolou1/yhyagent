"""按需懒加载（Lazy）工具（内置不常用工具 + MCP 远端工具）的识别、目录摘要、相关性检索与动态激活元工具。"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import Any

from app.domain import Session, Tool, ToolRiskLevel, ToolSpec

_CJK_RE = re.compile(r"[\u4e00-\u9fff]+")
_ASCII_WORD_RE = re.compile(r"[a-z0-9]+")

_VERBOSE_DESC_PREFIXES = (
    "根据用户输入的",
    "根据用户输入",
    "根据用户起终点经纬度坐标",
    "根据输入起点终点经纬度坐标",
    "根据起终点经纬度",
    "根据起终点信息",
    "根据城市名称或者标准adcode",
    "根据关键词以及坐标location",
    "将一个高德经纬度坐标转换为",
    "将详细的结构化地址转换为",
    "测量两个经纬度坐标之间的",
    "用于行程规划结果在",
    "查询关键词搜或者周边搜获取到的",
)

# 常用内置不常用工具的精简目录提示（确保每条目录约 8~12 tokens，语义直观且极省 Token）
_BUILTIN_COMPACT_LABELS: dict[str, str] = {
    "run_command": "执行Shell命令",
    "remember": "写入长期记忆",
    "search_memory": "检索长期记忆",
    "query_order": "查询订单状态",
    "delete_order": "删除订单",
    "read_uploaded_file": "读取上传文件",
    "save_artifact_file": "保存产物文件",
    "web_search": "联网搜索",
    "fetch_webpage": "抓取网页正文",
}

META_LOADER_NAMES: frozenset[str] = frozenset({"load_tools", "load_mcp_tools"})


def is_mcp_tool(tool: Tool) -> bool:
    return tool.spec.name.startswith("mcp_") or bool(getattr(tool, "is_mcp", False))


def is_lazy_tool(tool: Tool) -> bool:
    """判断任意工具（内置不常用工具或 MCP 工具）是否标记为按需懒加载。"""
    return bool(getattr(tool, "lazy", False))


def is_lazy_mcp_tool(tool: Tool) -> bool:
    return is_mcp_tool(tool) and bool(getattr(tool, "lazy", False))


def mcp_server_name(tool: Tool) -> str:
    explicit = str(getattr(tool, "server_name", "") or "").strip()
    if explicit:
        return explicit
    name = tool.spec.name
    if name.startswith("mcp_"):
        rest = name[4:]
        if "__" in rest:
            return rest.split("__", 1)[0]
        if "_" in rest:
            return rest.split("_", 1)[0]
    return "mcp"


def tool_group_name(tool: Tool) -> str:
    return mcp_server_name(tool) if is_mcp_tool(tool) else "builtin"


def meta_loader_tool_name(lazy_candidates: dict[str, Tool]) -> str:
    """当存在内置懒加载工具时使用统一名称 `load_tools`；仅存在 MCP 懒加载工具时兼容保持 `load_mcp_tools`。"""
    if any(not is_mcp_tool(t) for t in lazy_candidates.values()):
        return "load_tools"
    return "load_mcp_tools"


def compact_lazy_summary(tool: Tool) -> str:
    """为未激活的 lazy 工具生成极简目录项（每条约 8~12 tokens，大幅压缩预算占用）。"""
    if not is_mcp_tool(tool):
        builtin_label = _BUILTIN_COMPACT_LABELS.get(tool.spec.name)
        if builtin_label:
            return f"{tool.spec.name}({builtin_label})"

    remote = str(getattr(tool, "remote_name", "") or tool.spec.name).strip()
    desc = " ".join((tool.spec.description or "").split()).strip()
    for prefix in _VERBOSE_DESC_PREFIXES:
        if desc.startswith(prefix):
            desc = desc[len(prefix) :].strip(" ：:,，。")
            break
    if desc:
        for sep in ("。", ".", "；", ";", "，", ",", " "):
            if sep in desc:
                head = desc.split(sep, 1)[0].strip()
                if len(head) >= 3:
                    desc = head
                    break
        if len(desc) > 10:
            desc = desc[:10].rstrip()
    return f"{remote}({desc})" if desc else remote


def score_lazy_tool_match(tool: Tool, query: str) -> int:
    """结合完整匹配、英文词元与中文二元组（bigram）对懒加载工具做轻量相关性打分。"""
    q = query.strip().lower()
    if not q:
        return 1
    remote = str(getattr(tool, "remote_name", "") or "").lower()
    group = tool_group_name(tool).lower()
    label = _BUILTIN_COMPACT_LABELS.get(tool.spec.name, "").lower()
    hay = f"{tool.spec.name.lower()} {remote} {group} {label} {(tool.spec.description or '').lower()}"

    score = 0
    if q in hay:
        score += 12
    for part in q.split():
        if part and part in hay:
            score += 5
    for word in _ASCII_WORD_RE.findall(q):
        if len(word) >= 2 and word in hay:
            score += 4
    for chunk in _CJK_RE.findall(q):
        if len(chunk) == 1:
            if chunk in hay:
                score += 1
        else:
            if chunk in hay:
                score += 8
            for idx in range(len(chunk) - 1):
                bg = chunk[idx : idx + 2]
                if bg in hay:
                    score += 3
    return score


class LoadMcpToolsMetaTool(Tool):
    """内置只读元工具：按关键词、精确工具名或分组/服务名动态激活尚未加载的按需（lazy）内置或 MCP 工具。"""

    is_mcp: bool = False

    def __init__(
        self,
        *,
        lazy_candidates: dict[str, Tool],
        activated: set[str],
        on_activate: Callable[[set[str]], None] | None = None,
        tool_name: str | None = None,
    ) -> None:
        self._lazy_candidates = lazy_candidates
        self._activated = activated
        self._on_activate = on_activate
        resolved_name = tool_name or meta_loader_tool_name(lazy_candidates)
        has_builtin = any(not is_mcp_tool(t) for t in lazy_candidates.values())
        if has_builtin:
            desc = "按关键词、工具名或分组激活按需懒加载工具（内置/MCP），下轮即可直接调用。"
            query_desc = "关键词（如 命令、记忆、产物、驾车路线）"
            names_desc = "精确工具名列表（如 run_command、save_artifact_file）"
            server_desc = "分组/服务名（如 builtin、amap）"
        else:
            desc = (
                "按关键词、工具名或服务名动态激活尚未加载的按需（lazy）MCP 工具。"
                "激活后，在下一轮决策中即可直接调用这些工具的完整接口。"
            )
            query_desc = "关键词检索，如“驾车路线”“地铁”“周边”“地理编码”"
            names_desc = "要激活的工具名列表（支持完整名如 mcp_amap_maps_geo 或远端名如 maps_geo）"
            server_desc = "可选：按 MCP 服务名筛选（如 amap、chrome_devtools）"

        self._spec = ToolSpec(
            name=resolved_name,
            description=desc,
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": query_desc},
                    "names": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": names_desc,
                    },
                    "server": {"type": "string", "description": server_desc},
                },
                "required": [],
            },
            risk_level=ToolRiskLevel.SAFE,
        )

    @property
    def spec(self) -> ToolSpec:
        return self._spec

    async def execute(self, arguments: dict[str, Any]) -> str:
        query = str(arguments.get("query") or "").strip()
        server_filter = str(arguments.get("server") or arguments.get("group") or "").strip().lower()
        raw_names = arguments.get("names") or []
        if isinstance(raw_names, str):
            raw_names = [item.strip() for item in raw_names.split(",") if item.strip()]
        target_names = [str(n).strip().lower() for n in raw_names if str(n).strip()]

        pool = list(self._lazy_candidates.values())
        if server_filter:
            pool = [t for t in pool if tool_group_name(t).lower() == server_filter]

        matched: list[Tool] = []
        seen: set[str] = set()

        if target_names:
            for tool in pool:
                full_lower = tool.spec.name.lower()
                remote_lower = str(getattr(tool, "remote_name", "") or "").lower()
                if full_lower in target_names or (remote_lower and remote_lower in target_names):
                    if tool.spec.name not in seen:
                        matched.append(tool)
                        seen.add(tool.spec.name)

        if query:
            scored: list[tuple[int, Tool]] = []
            for tool in pool:
                if tool.spec.name in seen:
                    continue
                s = score_lazy_tool_match(tool, query)
                if s > 0:
                    scored.append((s, tool))
            scored.sort(key=lambda pair: (-pair[0], pair[1].spec.name))
            for _, tool in scored[:5]:
                matched.append(tool)
                seen.add(tool.spec.name)

        if not target_names and not query and server_filter:
            for tool in pool[:5]:
                if tool.spec.name not in seen:
                    matched.append(tool)
                    seen.add(tool.spec.name)

        newly_activated: list[dict[str, str]] = []
        already_active: list[str] = []
        for tool in matched:
            if tool.spec.name in self._activated:
                already_active.append(tool.spec.name)
            else:
                self._activated.add(tool.spec.name)
                newly_activated.append(
                    {
                        "name": tool.spec.name,
                        "remote_name": str(getattr(tool, "remote_name", "") or tool.spec.name),
                        "server": tool_group_name(tool),
                        "risk_level": tool.spec.risk_level.value,
                        "description": tool.spec.description,
                    }
                )

        if newly_activated and self._on_activate is not None:
            self._on_activate(set(self._activated))

        return json.dumps(
            {
                "activated": newly_activated,
                "already_active": already_active,
                "total_lazy_available": len(self._lazy_candidates),
                "hint": (
                    "已激活的工具将在下一轮决策中提供完整参数 Schema，请直接发起对应工具调用。"
                    if newly_activated or already_active
                    else "未匹配到符合条件的按需工具，请尝试更换关键词或参考系统指令中的目录名。"
                ),
            },
            ensure_ascii=False,
        )


LoadToolsMetaTool = LoadMcpToolsMetaTool


def extract_activated_mcp_tools(session: Session) -> set[str]:
    """读取本会话已激活的懒加载工具（兼容新旧 metadata 键名；有文件附件时自动免激活 read_uploaded_file）。"""
    out: set[str] = set()
    for key in ("activated_mcp_tools", "activated_tools"):
        raw = session.metadata.get(key)
        if isinstance(raw, list):
            out.update(str(name).strip() for name in raw if str(name).strip())
    if session.artifacts or any(getattr(m, "attachments", None) for m in session.messages):
        out.add("read_uploaded_file")
    return out


def prepare_turn_tools(
    base_tools: dict[str, Tool],
    *,
    activated: set[str],
    on_activate: Callable[[set[str]], None] | None = None,
) -> dict[str, Tool]:
    """若存在按需懒加载工具（内置或 MCP），自动注入唯一只读元工具；无懒加载工具时不暴露。"""
    lazy_candidates = {name: tool for name, tool in base_tools.items() if is_lazy_tool(tool)}
    if not lazy_candidates:
        return dict(base_tools)
    prepared = dict(base_tools)
    meta_tool = LoadMcpToolsMetaTool(
        lazy_candidates=lazy_candidates,
        activated=activated,
        on_activate=on_activate,
    )
    prepared[meta_tool.spec.name] = meta_tool
    return prepared
