"""标准 MCP Client 适配器、Chrome DevTools MCP 白名单/风险分级、预算治理与容错生命周期单元测试。

全部使用内存中的 Fake MCP Session，不依赖真实网络、外部 MCP 进程或本机启动浏览器。
"""

from __future__ import annotations

import json
import tempfile
import unittest
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from app.adapters.mcp import (
    CHROME_DEVTOOLS_ALLOWED_TOOLS,
    CHROME_DEVTOOLS_RISK_OVERRIDES,
    McpClientManager,
    McpServerConfig,
    McpToolAdapter,
    build_chrome_devtools_mcp_config,
    build_chrome_devtools_mcp_example_payload,
    load_mcp_server_configs,
)
from app.adapters.review import PolicyToolReviewer
from app.adapters.storage import InMemorySessionStore, InMemorySideChatStore
from app.adapters.web.server import create_app
from app.application import AgentService
from app.domain import (
    AgentContext,
    CustomizationCategory,
    CustomizationStatus,
    ModelResponse,
    ToolCall,
    ToolRiskLevel,
)


@dataclass
class FakeRemoteTool:
    name: str
    description: str
    inputSchema: dict[str, Any] = field(default_factory=lambda: {"type": "object", "properties": {}, "required": []})


@dataclass
class FakeContentBlock:
    type: str
    text: str = ""
    mimeType: str = ""
    data: str = ""


@dataclass
class FakeCallToolResult:
    content: list[Any]
    isError: bool = False
    structuredContent: Any = None


@dataclass
class FakeListToolsResult:
    tools: list[FakeRemoteTool]


class FakeMcpSession:
    """模拟官方 Python MCP SDK ClientSession（list_tools + call_tool）。"""

    def __init__(
        self,
        tools: list[FakeRemoteTool],
        *,
        call_handler: Any = None,
    ) -> None:
        self._tools = tools
        self._call_handler = call_handler
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def list_tools(self) -> FakeListToolsResult:
        return FakeListToolsResult(tools=list(self._tools))

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        self.calls.append((name, dict(arguments)))
        if self._call_handler is not None:
            return await self._call_handler(name, arguments)
        return FakeCallToolResult(content=[FakeContentBlock(type="text", text=f"ok:{name}:{arguments}")])


def _make_chrome_devtools_catalog() -> list[FakeRemoteTool]:
    """模拟 Google 官方 chrome-devtools-mcp@latest 暴露的完整 33 个远端工具清单。"""
    names = [
        "click",
        "close_page",
        "drag",
        "emulate",
        "evaluate_script",
        "fill",
        "fill_form",
        "get_console_message",
        "get_css_styles",
        "get_network_request",
        "handle_dialog",
        "hover",
        "lighthouse_audit",
        "list_console_messages",
        "list_network_requests",
        "list_pages",
        "navigate_page",
        "new_page",
        "performance_analyze_insight",
        "performance_start_trace",
        "performance_stop_trace",
        "press_key",
        "resize_page",
        "screencast_start",
        "screencast_stop",
        "select_page",
        "set_logpoints",
        "take_heapsnapshot",
        "take_screenshot",
        "take_snapshot",
        "type_text",
        "upload_file",
        "wait_for",
    ]
    return [
        FakeRemoteTool(
            name=name,
            description=f"Chrome DevTools MCP 工具 `{name}`：操作或观测浏览器页面、控制台与网络请求。",
            inputSchema={
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "目标页面 URL"},
                    "uid": {"type": "string", "description": "页面快照中的元素唯一标识"},
                    "value": {"type": "string", "description": "输入文本或表达式内容"},
                },
                "required": ["url"] if name == "navigate_page" else [],
            },
        )
        for name in names
    ]


class ScriptedCallModel:
    """脚本化模型：第 1 轮调用指定工具，第 2 轮返回工具执行/拒绝摘要。"""

    def __init__(self, tool_name: str, arguments: dict[str, Any]) -> None:
        self.tool_name = tool_name
        self.arguments = arguments
        self.seen_tool_names: list[list[str]] = []

    async def generate(self, context: AgentContext) -> ModelResponse:
        self.seen_tool_names.append([t.name for t in context.tools])
        tool_msgs = [m for m in context.messages if m.role.value == "tool"]
        if not tool_msgs:
            return ModelResponse(
                content=f"尝试调用 {self.tool_name}",
                tool_calls=[ToolCall(name=self.tool_name, arguments=self.arguments)],
            )
        return ModelResponse(content=f"收到工具反馈：{tool_msgs[-1].content}")


class TestMcpAdapterAndLifecycle(unittest.IsolatedAsyncioTestCase):
    async def test_1_tool_discovery_wrapping_and_multimodal_output(self) -> None:
        """场景 1：验证 mcp_<server>__<tool> 命名、is_mcp=True、inputSchema 映射与文本/图片/JSON 输出格式化。"""
        catalog = _make_chrome_devtools_catalog()

        async def _handler(name: str, arguments: dict[str, Any]) -> FakeCallToolResult:
            if name == "take_screenshot":
                return FakeCallToolResult(
                    content=[
                        FakeContentBlock(type="text", text="已截取当前视口"),
                        FakeContentBlock(type="image", mimeType="image/png", data="A" * 512),
                    ]
                )
            return FakeCallToolResult(content=[], structuredContent={"url": arguments.get("url"), "status": 200})

        session = FakeMcpSession(catalog, call_handler=_handler)
        nav_tool = next(t for t in catalog if t.name == "navigate_page")
        adapter_nav = McpToolAdapter(
            session=session,
            server_name="Chrome_DevTools",
            remote_tool=nav_tool,
            risk_level=ToolRiskLevel.SAFE,
        )
        self.assertTrue(adapter_nav.is_mcp)
        self.assertEqual(adapter_nav.spec.name, "mcp_chrome_devtools__navigate_page")
        self.assertEqual(adapter_nav.spec.risk_level, ToolRiskLevel.SAFE)
        self.assertEqual(adapter_nav.spec.parameters["type"], "object")
        self.assertIn("url", adapter_nav.spec.parameters["properties"])
        self.assertEqual(adapter_nav.spec.parameters["required"], ["url"])

        nav_out = await adapter_nav.execute({"url": "https://example.com"})
        self.assertIn("https://example.com", nav_out)
        self.assertIn("200", nav_out)

        shot_tool = next(t for t in catalog if t.name == "take_screenshot")
        adapter_shot = McpToolAdapter(
            session=session,
            server_name="chrome_devtools",
            remote_tool=shot_tool,
            risk_level=ToolRiskLevel.SAFE,
        )
        shot_out = await adapter_shot.execute({})
        self.assertIn("已截取当前视口", shot_out)
        self.assertIn("[image: image/png, 512 chars base64]", shot_out)
        self.assertNotIn("A" * 100, shot_out)

    async def test_2_whitelist_and_blacklist_reduce_mcp_token_usage(self) -> None:
        """场景 2：模拟 chrome-devtools-mcp 返回 33 个工具，验证白名单/黑名单过滤并显著降低 MCP_TOOLS Token 占用。"""
        full_catalog = _make_chrome_devtools_catalog()
        self.assertEqual(len(full_catalog), 33)

        async def _factory(_cfg: McpServerConfig, _stack: AsyncExitStack) -> FakeMcpSession:
            return FakeMcpSession(full_catalog)

        # 验证默认有头预设 / --autoConnect / --headless 参数拼装
        default_cfg = build_chrome_devtools_mcp_config()
        self.assertEqual(default_cfg.name, "chrome_devtools")
        self.assertEqual(default_cfg.args, ["-y", "chrome-devtools-mcp@latest"])
        self.assertEqual(build_chrome_devtools_mcp_config(auto_connect=True).args[-1], "--autoConnect")
        self.assertEqual(build_chrome_devtools_mcp_config(headless=True).args[-1], "--headless")

        # 未加白名单：注册全部 33 个工具
        full_cfg = McpServerConfig(name="chrome_devtools", transport="stdio", command="npx")
        full_mgr = McpClientManager([full_cfg], session_factory=_factory)
        full_tools = await full_mgr.startup()
        self.assertEqual(len(full_tools), len(full_catalog))

        svc_full = AgentService(
            model_client=ScriptedCallModel("noop", {}),
            session_store=InMemorySessionStore(),
            tool_reviewer=PolicyToolReviewer(),
            user_id="u_full",
        )
        svc_full.register_tools(full_tools)
        full_report = await svc_full.get_customization_usage()
        full_mcp_tokens = next(c for c in full_report.categories if c.category == CustomizationCategory.MCP_TOOLS).tokens

        # 启用 Chrome DevTools 默认白名单（11 个）+ 黑名单排除 close_page（剩 10 个）
        wl_cfg = build_chrome_devtools_mcp_config(blocked_tools=["close_page"])
        wl_mgr = McpClientManager([wl_cfg], session_factory=_factory)
        wl_tools = await wl_mgr.startup()
        self.assertEqual(len(wl_tools), len(CHROME_DEVTOOLS_ALLOWED_TOOLS) - 1)
        wl_names = {t.spec.name for t in wl_tools}
        self.assertIn("mcp_chrome_devtools__list_pages", wl_names)
        self.assertIn("mcp_chrome_devtools__take_snapshot", wl_names)
        self.assertNotIn("mcp_chrome_devtools__close_page", wl_names)
        self.assertNotIn("mcp_chrome_devtools__evaluate_script", wl_names)

        svc_wl = AgentService(
            model_client=ScriptedCallModel("noop", {}),
            session_store=InMemorySessionStore(),
            tool_reviewer=PolicyToolReviewer(),
            user_id="u_wl",
        )
        svc_wl.register_tools(wl_tools)
        wl_report = await svc_wl.get_customization_usage()
        wl_mcp_cat = next(c for c in wl_report.categories if c.category == CustomizationCategory.MCP_TOOLS)
        self.assertEqual(wl_mcp_cat.count, len(CHROME_DEVTOOLS_ALLOWED_TOOLS) - 1)
        self.assertLess(wl_mcp_cat.tokens, full_mcp_tokens * 0.5)

        await full_mgr.shutdown()
        await wl_mgr.shutdown()

    async def test_3_risk_levels_reviewer_rejection_and_side_chat_isolation(self) -> None:
        """场景 3：验证 safe/moderate/dangerous 映射、PolicyToolReviewer 拦截 evaluate_script 与 /btw 物理隔离。"""
        catalog = _make_chrome_devtools_catalog()
        session = FakeMcpSession(catalog)

        async def _factory(_cfg: McpServerConfig, _stack: AsyncExitStack) -> FakeMcpSession:
            return session

        cfg = McpServerConfig(
            name="chrome_devtools",
            transport="stdio",
            command="npx",
            allowed_tools=[
                "list_pages",
                "take_snapshot",
                "click",
                "fill",
                "evaluate_script",
                "upload_file",
                "handle_dialog",
                "performance_analyze_insight",
            ],
            default_risk_level=ToolRiskLevel.MODERATE,
            tool_risk_overrides={
                **CHROME_DEVTOOLS_RISK_OVERRIDES,
                "performance_*": ToolRiskLevel.SAFE,  # 通配符覆盖验证
            },
        )
        mgr = McpClientManager([cfg], session_factory=_factory)
        tools = await mgr.startup()
        by_name = {t.spec.name: t for t in tools}

        self.assertEqual(by_name["mcp_chrome_devtools__list_pages"].spec.risk_level, ToolRiskLevel.SAFE)
        self.assertEqual(by_name["mcp_chrome_devtools__take_snapshot"].spec.risk_level, ToolRiskLevel.SAFE)
        self.assertEqual(by_name["mcp_chrome_devtools__click"].spec.risk_level, ToolRiskLevel.MODERATE)
        self.assertEqual(by_name["mcp_chrome_devtools__fill"].spec.risk_level, ToolRiskLevel.MODERATE)
        self.assertEqual(by_name["mcp_chrome_devtools__evaluate_script"].spec.risk_level, ToolRiskLevel.DANGEROUS)
        self.assertEqual(by_name["mcp_chrome_devtools__upload_file"].spec.risk_level, ToolRiskLevel.DANGEROUS)
        self.assertEqual(by_name["mcp_chrome_devtools__handle_dialog"].spec.risk_level, ToolRiskLevel.DANGEROUS)
        self.assertEqual(by_name["mcp_chrome_devtools__performance_analyze_insight"].spec.risk_level, ToolRiskLevel.SAFE)

        # 1. 主对话：模型请求调用 DANGEROUS 工具 mcp_chrome_devtools__evaluate_script -> 被 PolicyToolReviewer 拦截
        model = ScriptedCallModel("mcp_chrome_devtools__evaluate_script", {"function": "() => document.cookie"})
        service = AgentService(
            model_client=model,
            session_store=InMemorySessionStore(),
            side_chat_store=InMemorySideChatStore(user_id="sec_user"),
            tool_reviewer=PolicyToolReviewer(interactive=False),
            user_id="sec_user",
        )
        service.register_tools(tools)

        turn = await service.run_turn("执行一段页面脚本", session_id="sec_s1")
        self.assertEqual(turn.stopped_reason, "completed")
        self.assertEqual(len(turn.tool_events), 1)
        self.assertFalse(turn.tool_events[0].approved)
        self.assertFalse(turn.tool_events[0].success)
        self.assertIn("高危操作", turn.tool_events[0].summary)
        # 确认远端 session 从未被真正执行
        self.assertEqual(session.calls, [])

        # 2. /btw 侧边追问：物理排除所有 DANGEROUS 级 MCP 工具，保留 SAFE/MODERATE 工具
        side_allowed = service.side_chat_allowed_tools()
        self.assertIn("mcp_chrome_devtools__take_snapshot", side_allowed)
        self.assertIn("mcp_chrome_devtools__click", side_allowed)
        self.assertNotIn("mcp_chrome_devtools__evaluate_script", side_allowed)
        self.assertNotIn("mcp_chrome_devtools__upload_file", side_allowed)
        self.assertNotIn("mcp_chrome_devtools__handle_dialog", side_allowed)

        # 即使模型在侧边追问里强行请求 evaluate_script，也会被物理拦截且不会暴露在 context.tools 中
        side_model = ScriptedCallModel("mcp_chrome_devtools__evaluate_script", {"function": "() => document.cookie"})
        service.model_client = side_model
        side_turn = await service.run_side_turn("侧边执行 evaluate_script", parent_session_id=None)
        self.assertNotIn("mcp_chrome_devtools__evaluate_script", side_model.seen_tool_names[0])
        self.assertIn("mcp_chrome_devtools__take_snapshot", side_model.seen_tool_names[0])
        self.assertEqual(len(side_turn.tool_events), 1)
        self.assertFalse(side_turn.tool_events[0].approved)
        self.assertIn("只读讨论模式", side_turn.tool_events[0].summary)
        self.assertEqual(session.calls, [])

        await mgr.shutdown()

    async def test_4_customization_budget_tracks_and_excludes_mcp_tools(self) -> None:
        """场景 4：验证 MCP 工具归入 mcp_tools 分类，超预算时显式标记 excluded（绝不静默丢弃）。"""
        heavy_tools = [
            FakeRemoteTool(
                name=f"devtools_heavy_{i}",
                description="用于测试预算治理的超大描述文本 " * 40,
                inputSchema={"type": "object", "properties": {"payload": {"type": "string"}}},
            )
            for i in range(4)
        ]

        async def _factory(_cfg: McpServerConfig, _stack: AsyncExitStack) -> FakeMcpSession:
            return FakeMcpSession(heavy_tools)

        mgr = McpClientManager(
            [McpServerConfig(name="chrome_devtools", transport="stdio", command="npx")],
            session_factory=_factory,
        )
        tools = await mgr.startup()

        model = ScriptedCallModel("noop", {})
        service = AgentService(
            model_client=model,
            session_store=InMemorySessionStore(),
            tool_reviewer=PolicyToolReviewer(),
            user_id="budget_user",
            customization_token_budget=250,  # 故意设置极紧预算触发自动排除
        )
        service.register_tools(tools)

        report = await service.get_customization_usage()
        self.assertTrue(report.over_budget_initially)
        self.assertLessEqual(report.used_tokens, 250)
        mcp_cat = next(c for c in report.categories if c.category == CustomizationCategory.MCP_TOOLS)
        self.assertEqual(mcp_cat.count, 4)
        self.assertGreater(mcp_cat.excluded_count, 0)
        excluded_items = [item for item in mcp_cat.items if item.status == CustomizationStatus.EXCLUDED]
        self.assertEqual(len(excluded_items), mcp_cat.excluded_count)
        for item in excluded_items:
            self.assertEqual(item.tokens, 0)
            self.assertGreater(item.original_tokens, 0)
            self.assertTrue(item.reason)

        await mgr.shutdown()

    async def test_5_fault_tolerance_truncation_cleanup_and_fastapi_lifespan(self) -> None:
        """场景 5：单 Server 失败/缺依赖优雅降级、超长输出截断、调用异常不崩溃、shutdown 回收与 FastAPI 观测接口。"""
        closed_servers: list[str] = []

        async def _call_handler(name: str, _args: dict[str, Any]) -> FakeCallToolResult:
            if name == "take_snapshot":
                return FakeCallToolResult(content=[FakeContentBlock(type="text", text="X" * 1500)])
            if name == "broken_tool":
                raise RuntimeError("浏览器标签页意外崩溃")
            return FakeCallToolResult(content=[FakeContentBlock(type="text", text="ok")])

        healthy_session = FakeMcpSession(
            [
                FakeRemoteTool(name="take_snapshot", description="获取 DOM 快照"),
                FakeRemoteTool(name="broken_tool", description="模拟抛错工具"),
            ],
            call_handler=_call_handler,
        )

        async def _mixed_factory(cfg: McpServerConfig, stack: AsyncExitStack) -> FakeMcpSession:
            async def _on_close() -> None:
                closed_servers.append(cfg.name)

            stack.push_async_callback(_on_close)
            if cfg.name == "broken_srv":
                raise ConnectionError(f"无法连接远端服务 token={cfg.headers.get('Authorization', '')}")
            if cfg.name == "missing_sdk_srv":
                raise ImportError("No module named 'mcp'")
            return healthy_session

        secret_header = "Bearer super-secret-token-999"
        secret_env = "top-secret-env-777"
        configs = [
            McpServerConfig(
                name="broken_srv",
                transport="streamable_http",
                url="https://broken.example.com/mcp?key=url-secret-123",
                headers={"Authorization": secret_header},
            ),
            McpServerConfig(
                name="missing_sdk_srv",
                transport="stdio",
                command="npx",
                env={"API_SECRET": secret_env},
            ),
            McpServerConfig(
                name="chrome_devtools",
                transport="stdio",
                command="npx",
                max_output_chars=300,
                tool_risk_overrides={"take_snapshot": ToolRiskLevel.SAFE},
            ),
            McpServerConfig(
                name="disabled_srv",
                enabled=False,
                transport="stdio",
                command="npx",
            ),
        ]

        mgr = McpClientManager(configs, session_factory=_mixed_factory)
        tools = await mgr.startup()

        # 失败 Server 必须立即清理局部资源栈，且不阻断健康 Server 启动
        self.assertIn("broken_srv", closed_servers)
        self.assertIn("missing_sdk_srv", closed_servers)
        self.assertNotIn("chrome_devtools", closed_servers)
        self.assertEqual(
            {t.spec.name for t in tools},
            {"mcp_chrome_devtools__take_snapshot", "mcp_chrome_devtools__broken_tool"},
        )

        # 验证超长文本截断
        snap_tool = next(t for t in tools if t.spec.name == "mcp_chrome_devtools__take_snapshot")
        snap_out = await snap_tool.execute({})
        self.assertIn("输出已截断", snap_out)
        self.assertIn("原始长度 1500 字符", snap_out)
        self.assertLess(len(snap_out), 450)

        # 验证调用异常返回可读错误，不崩溃主循环
        broken_tool = next(t for t in tools if t.spec.name == "mcp_chrome_devtools__broken_tool")
        err_out = await broken_tool.execute({})
        self.assertIn("MCP 工具调用失败", err_out)
        self.assertIn("浏览器标签页意外崩溃", err_out)

        # 验证观测快照脱敏：绝不泄露 headers / env / query 密钥
        snapshots = mgr.status_snapshots()
        dumped = json.dumps(snapshots, ensure_ascii=False)
        self.assertNotIn(secret_header, dumped)
        self.assertNotIn(secret_env, dumped)
        self.assertNotIn("url-secret-123", dumped)
        by_srv = {s["name"]: s for s in snapshots}
        self.assertEqual(by_srv["broken_srv"]["status"], "error")
        self.assertEqual(by_srv["missing_sdk_srv"]["status"], "degraded")
        self.assertEqual(by_srv["chrome_devtools"]["status"], "connected")
        self.assertEqual(by_srv["disabled_srv"]["status"], "disabled")

        # 验证 shutdown 回收健康 Server 资源并幂等
        await mgr.shutdown()
        self.assertIn("chrome_devtools", closed_servers)
        self.assertEqual(mgr.get_tools(), [])
        await mgr.shutdown()  # 二次调用不报错

        # 验证 FastAPI lifespan 自动启停 + /api/mcp/servers 观测接口 + 配置文件静默缺省/加载
        with tempfile.TemporaryDirectory() as tmp_dir:
            # 1. 不存在配置文件 -> 静默返回空列表
            self.assertEqual(load_mcp_server_configs(base_dir=tmp_dir, user_id="alice"), [])

            # 2. 写入示例 Chrome DevTools 配置 -> 正常加载
            cfg_file = Path(tmp_dir) / "alice" / "mcp_servers.json"
            cfg_file.parent.mkdir(parents=True, exist_ok=True)
            cfg_file.write_text(
                json.dumps(build_chrome_devtools_mcp_example_payload(), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            loaded = load_mcp_server_configs(base_dir=tmp_dir, user_id="alice")
            self.assertEqual(len(loaded), 1)
            self.assertEqual(loaded[0].name, "chrome_devtools")
            self.assertEqual(loaded[0].allowed_tools, list(CHROME_DEVTOOLS_ALLOWED_TOOLS))

        # 3. FastAPI TestClient 验证 lifespan startup -> register_tools -> GET /api/mcp/servers -> shutdown
        lifespan_closed: list[str] = []

        async def _lifespan_factory(cfg: McpServerConfig, stack: AsyncExitStack) -> FakeMcpSession:
            async def _cleanup() -> None:
                lifespan_closed.append(cfg.name)

            stack.push_async_callback(_cleanup)
            return healthy_session

        life_mgr = McpClientManager(
            [McpServerConfig(name="chrome_devtools", transport="stdio", command="npx")],
            session_factory=_lifespan_factory,
        )
        service = AgentService(
            model_client=ScriptedCallModel("noop", {}),
            session_store=InMemorySessionStore(),
            tool_reviewer=PolicyToolReviewer(),
            user_id="web_user",
        )
        app = create_app(service, "mock/test", mcp_manager=life_mgr, offline=False)

        with TestClient(app) as client:
            self.assertIn("mcp_chrome_devtools__take_snapshot", service.registered_tools())
            resp = client.get("/api/mcp/servers")
            self.assertEqual(resp.status_code, 200)
            servers = resp.json()["servers"]
            cd = next(s for s in servers if s["name"] == "chrome_devtools")
            self.assertEqual(cd["status"], "connected")
            self.assertEqual(cd["tool_count"], 2)
            self.assertTrue(any(d["name"] == "mcp_chrome_devtools__take_snapshot" for d in cd["tool_details"]))

        # 退出 TestClient 后，lifespan 应已自动注销工具并关闭 MCP 连接
        self.assertNotIn("mcp_chrome_devtools__take_snapshot", service.registered_tools())
        self.assertEqual(lifespan_closed, ["chrome_devtools"])

        # 4. offline=True 模式默认不连接外部 MCP
        offline_mgr = McpClientManager(
            [McpServerConfig(name="chrome_devtools", transport="stdio", command="npx")],
            session_factory=_lifespan_factory,
        )
        offline_app = create_app(service, "mock/offline", mcp_manager=offline_mgr, offline=True)
        with TestClient(offline_app):
            self.assertFalse(offline_mgr.started)
            self.assertNotIn("mcp_chrome_devtools__take_snapshot", service.registered_tools())

    async def test_6_generic_mcp_eager_tools_and_side_chat_blocks_dangerous_lazy(self) -> None:
        """场景 6：验证通用 McpServerConfig.eager_tools 懒加载生效、无懒加载时不暴露 load_mcp_tools、侧边追问不激活 DANGEROUS 级工具。"""
        catalog = _make_chrome_devtools_catalog()
        session = FakeMcpSession(catalog)

        async def _factory(_cfg: McpServerConfig, _stack: AsyncExitStack) -> FakeMcpSession:
            return session

        # 1. eager_tools 为空 -> 全部常驻，且不暴露 load_mcp_tools
        cfg_all_eager = McpServerConfig(
            name="chrome_devtools",
            transport="stdio",
            command="npx",
            allowed_tools=["list_pages", "take_snapshot"],
            eager_tools=[],
        )
        mgr_eager = McpClientManager([cfg_all_eager], session_factory=_factory)
        eager_tools = await mgr_eager.startup()
        self.assertTrue(all(not getattr(t, "lazy", False) for t in eager_tools))
        svc_eager = AgentService(
            model_client=ScriptedCallModel("noop", {}),
            session_store=InMemorySessionStore(),
            tool_reviewer=PolicyToolReviewer(),
            user_id="eager_only",
        )
        svc_eager.register_tools(eager_tools)
        report_eager = await svc_eager.get_customization_usage()
        builtin_names = {
            i.name
            for c in report_eager.categories
            if c.category == CustomizationCategory.BUILTIN_TOOLS
            for i in c.items
        }
        self.assertNotIn("load_mcp_tools", builtin_names)

        # 2. eager_tools 非空（支持精确名与通配符）-> 匹配项常驻，其余自动标记 lazy=True
        cfg_mixed = McpServerConfig(
            name="chrome_devtools",
            transport="stdio",
            command="npx",
            allowed_tools=["list_pages", "take_snapshot", "click", "evaluate_script"],
            eager_tools=["list_pages", "take_*"],
            tool_risk_overrides=dict(CHROME_DEVTOOLS_RISK_OVERRIDES),
        )
        mgr_mixed = McpClientManager([cfg_mixed], session_factory=_factory)
        mixed_tools = await mgr_mixed.startup()
        by_name = {t.spec.name: t for t in mixed_tools}
        self.assertFalse(by_name["mcp_chrome_devtools__list_pages"].lazy)
        self.assertFalse(by_name["mcp_chrome_devtools__take_snapshot"].lazy)
        self.assertTrue(by_name["mcp_chrome_devtools__click"].lazy)
        self.assertTrue(by_name["mcp_chrome_devtools__evaluate_script"].lazy)

        snap = mgr_mixed.status_snapshots()[0]
        details_by_name = {d["name"]: d for d in snap["tool_details"]}
        self.assertFalse(details_by_name["mcp_chrome_devtools__list_pages"]["lazy"])
        self.assertTrue(details_by_name["mcp_chrome_devtools__click"]["lazy"])

        # 3. /btw 侧边追问中 load_mcp_tools 绝不检索或激活 DANGEROUS 级 evaluate_script
        class SideTryDangerousLoadModel:
            def __init__(self) -> None:
                self.seen_tool_names: list[list[str]] = []
                self.seen_instructions: list[str] = []

            async def generate(self, context: AgentContext) -> ModelResponse:
                self.seen_tool_names.append([t.name for t in context.tools])
                self.seen_instructions.append(context.instruction)
                tool_msgs = [m for m in context.messages if m.role.value == "tool"]
                if not tool_msgs:
                    return ModelResponse(
                        content="尝试在侧边加载高危工具。",
                        tool_calls=[
                            ToolCall(
                                name="load_mcp_tools",
                                arguments={"names": ["evaluate_script", "click"]},
                            )
                        ],
                    )
                return ModelResponse(content=tool_msgs[-1].content)

        side_model = SideTryDangerousLoadModel()
        svc_mixed = AgentService(
            model_client=side_model,
            session_store=InMemorySessionStore(),
            side_chat_store=InMemorySideChatStore(user_id="mixed_user"),
            tool_reviewer=PolicyToolReviewer(),
            user_id="mixed_user",
        )
        svc_mixed.register_tools(mixed_tools)

        side_res = await svc_mixed.run_side_turn("侧边激活工具测试", parent_session_id=None)
        # 侧边目录中绝不暴露 DANGEROUS 的 evaluate_script
        self.assertNotIn("evaluate_script", side_model.seen_instructions[0])
        self.assertIn("click", side_model.seen_instructions[0])
        # 第 2 轮中 click 被激活，evaluate_script 绝不被激活
        self.assertIn("mcp_chrome_devtools__click", side_model.seen_tool_names[1])
        self.assertNotIn("mcp_chrome_devtools__evaluate_script", side_model.seen_tool_names[1])
        self.assertNotIn("evaluate_script", side_res.reply)

        await mgr_eager.shutdown()
        await mgr_mixed.shutdown()


if __name__ == "__main__":
    unittest.main()
