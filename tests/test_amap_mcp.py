"""高德地图 MCP（Streamable HTTP）接入、密钥脱敏、预算归类与端到端调用单元测试。"""

from __future__ import annotations

import json
import unittest

import httpx
from fastapi.testclient import TestClient

from app.adapters.mcp import build_amap_mcp_provider, resolve_amap_eager_tools, resolve_amap_mcp_url
from app.adapters.review import PolicyToolReviewer
from app.adapters.storage import InMemorySessionStore, InMemorySideChatStore
from app.adapters.web.server import create_app
from app.application import AgentService
from app.config import Settings, ToolSettings
from app.domain import AgentContext, CustomizationCategory, CustomizationStatus, ModelResponse, ToolCall


class ScriptedAmapModel:
    """脚本化模型：第 1 轮调用高德天气 MCP 工具，第 2 轮基于返回结果总结回复。"""

    def __init__(self) -> None:
        self.seen_tool_names: list[list[str]] = []

    async def generate(self, context: AgentContext) -> ModelResponse:
        self.seen_tool_names.append([t.name for t in context.tools])
        tool_msgs = [m for m in context.messages if m.role.value == "tool"]
        if not tool_msgs:
            return ModelResponse(
                content="我先调用高德地图查询杭州天气。",
                tool_calls=[
                    ToolCall(
                        name="mcp_amap_maps_weather",
                        arguments={"city": "杭州"},
                    )
                ],
            )
        return ModelResponse(content=f"已通过高德地图查到天气：{tool_msgs[-1].content}")


class TestAmapMcpIntegration(unittest.IsolatedAsyncioTestCase):
    async def test_amap_streamable_http_json_and_sse_and_customizations_and_api(self) -> None:
        """验证高德 MCP Streamable HTTP 握手、JSON/SSE 响应、密钥脱敏、MCP Tools 预算统计与主/侧边调用。"""
        secret_key = "amap-secret-key-do-not-leak-888"
        seen_methods: list[tuple[str, str | None]] = []

        def mock_amap_handler(request: httpx.Request) -> httpx.Response:
            self.assertIn(f"key={secret_key}", str(request.url))
            self.assertIn("text/event-stream", request.headers.get("accept", ""))
            body = json.loads(request.content.decode("utf-8"))
            method = body.get("method", "")
            req_id = body.get("id")
            seen_methods.append((method, request.headers.get("mcp-session-id")))

            if method == "initialize":
                return httpx.Response(
                    200,
                    headers={"Content-Type": "application/json", "Mcp-Session-Id": "sess-amap-01"},
                    json={
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "protocolVersion": "2025-03-26",
                            "serverInfo": {"name": "amap-maps", "version": "1.0.0"},
                            "capabilities": {"tools": {}},
                        },
                    },
                )
            if method == "notifications/initialized":
                return httpx.Response(202)
            if method == "tools/list":
                # 模拟 Streamable HTTP 返回 SSE 格式的 tools/list
                sse_payload = (
                    "event: message\n"
                    "data: "
                    + json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": {
                                "tools": [
                                    {
                                        "name": "maps_weather",
                                        "description": "根据城市名称查询高德实时与预报天气",
                                        "inputSchema": {
                                            "type": "object",
                                            "properties": {"city": {"type": "string", "description": "城市名"}},
                                            "required": ["city"],
                                        },
                                    },
                                    {
                                        "name": "maps_geo",
                                        "description": "将结构化地址转换为高德经纬度坐标",
                                        "inputSchema": {
                                            "type": "object",
                                            "properties": {"address": {"type": "string"}},
                                            "required": ["address"],
                                        },
                                    },
                                ]
                            },
                        },
                        ensure_ascii=False,
                    )
                    + "\n\n"
                )
                return httpx.Response(
                    200,
                    headers={"Content-Type": "text/event-stream; charset=utf-8"},
                    content=sse_payload.encode("utf-8"),
                )
            if method == "tools/call":
                params = body.get("params") or {}
                self.assertEqual(params.get("name"), "maps_weather")
                city = (params.get("arguments") or {}).get("city", "")
                return httpx.Response(
                    200,
                    headers={"Content-Type": "application/json"},
                    json={
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [{"type": "text", "text": f"{city}：晴，18°C，微风"}],
                            "isError": False,
                        },
                    },
                )
            return httpx.Response(404)

        settings = Settings(tools=ToolSettings(amap_api_key=secret_key))
        self.assertEqual(resolve_amap_mcp_url(settings), f"https://mcp.amap.com/mcp?key={secret_key}")
        # 确认脱敏体检绝不泄露高德 Key
        summary_str = str(settings.masked_summary())
        self.assertIn("amap_mcp", summary_str)
        self.assertNotIn(secret_key, summary_str)

        amap_provider = build_amap_mcp_provider(
            settings,
            enabled=True,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(mock_amap_handler)),
        )
        model = ScriptedAmapModel()
        service = AgentService(
            model_client=model,
            session_store=InMemorySessionStore(),
            side_chat_store=InMemorySideChatStore(user_id="yhy"),
            tool_reviewer=PolicyToolReviewer(),
            user_id="yhy",
            mcp_providers=[amap_provider],
        )

        # 1. 主对话调用高德天气 MCP 工具
        turn = await service.run_turn("杭州今天天气怎么样？", session_id="amap_s1")
        self.assertEqual(turn.stopped_reason, "completed")
        self.assertIn("晴，18°C", turn.reply)
        self.assertEqual(len(turn.tool_events), 1)
        self.assertEqual(turn.tool_events[0].tool_name, "mcp_amap_maps_weather")
        self.assertTrue(turn.tool_events[0].success)
        # 确认握手后携带了 Mcp-Session-Id
        self.assertTrue(any(m == "tools/list" and sid == "sess-amap-01" for m, sid in seen_methods))

        # 2. 侧边追问只读模式也允许调用高德地图只读工具
        side_turn = await service.run_side_turn("侧边再查一下杭州天气", parent_session_id="amap_s1")
        self.assertEqual(side_turn.stopped_reason, "completed")
        self.assertIn("晴，18°C", side_turn.reply)

        # 3. 验证 Customizations 预算报告自动将高德工具归入 mcp_tools 分类
        usage_report = await service.get_customization_usage()
        mcp_cat = next(c for c in usage_report.categories if c.category == CustomizationCategory.MCP_TOOLS)
        self.assertEqual(mcp_cat.count, 2)
        self.assertGreater(mcp_cat.tokens, 0)
        self.assertEqual({i.name for i in mcp_cat.items}, {"mcp_amap_maps_weather", "mcp_amap_maps_geo"})

        # 4. 验证 FastAPI /api/mcp/servers 与 /api/mcp/reload 脱敏不泄露 Key
        client = TestClient(create_app(service, "mock/test"))
        srv_resp = client.get("/api/mcp/servers")
        self.assertEqual(srv_resp.status_code, 200)
        self.assertNotIn(secret_key, srv_resp.text)
        servers = srv_resp.json()["servers"]
        self.assertEqual(len(servers), 1)
        self.assertEqual(servers[0]["name"], "amap")
        self.assertEqual(servers[0]["status"], "ready")
        self.assertEqual(servers[0]["tool_count"], 2)
        self.assertEqual(servers[0]["endpoint"], "https://mcp.amap.com/mcp")

        reload_resp = client.post("/api/mcp/reload")
        self.assertEqual(reload_resp.status_code, 200)
        self.assertEqual(reload_resp.json()["servers"][0]["tool_count"], 2)

    async def test_unconfigured_amap_degrades_gracefully(self) -> None:
        """验证未配置 AMAP_API_KEY 时零报错降级。"""
        settings = Settings()
        provider = build_amap_mcp_provider(settings, enabled=True)
        self.assertFalse(provider.configured)
        self.assertEqual(await provider.list_tools(), [])
        self.assertEqual(provider.status_snapshot()["status"], "unconfigured")

    async def test_amap_eager_lazy_progressive_disclosure_and_dynamic_activation(self) -> None:
        """验证高德 15 个工具在默认 AMAP_EAGER_TOOLS=maps_weather 下按需懒加载、大幅降 Token、动态激活及侧边隔离。"""
        amap_15_tools = [
            ("maps_weather", "根据城市名称或者标准adcode查询指定城市的天气"),
            ("maps_direction_driving", "驾车路径规划 API 可以根据用户起终点经纬度坐标规划小客车通勤出行方案"),
            ("maps_direction_transit_integrated", "根据起终点经纬度规划公交地铁火车综合公共交通方案"),
            ("maps_direction_walking", "规划100km以内的步行通勤方案并返回路径数据"),
            ("maps_direction_bicycling", "骑行路径规划用于规划骑行通勤方案，最大支持500km"),
            ("maps_distance", "测量两个经纬度坐标之间的驾车步行以及球面距离"),
            ("maps_geo", "将详细的结构化地址转换为高德经纬度坐标"),
            ("maps_regeocode", "将一个高德经纬度坐标转换为行政区划地址信息"),
            ("maps_ip_location", "根据用户输入的IP地址定位IP所在地理位置"),
            ("maps_around_search", "周边搜，根据关键词以及坐标location搜索radius半径范围的POI"),
            ("maps_text_search", "关键字搜索API根据用户输入关键字进行POI搜索"),
            ("maps_search_detail", "查询关键词搜或者周边搜获取到的POI ID详细信息"),
            ("maps_schema_personal_map", "用于行程规划结果在高德地图展示并生成个人地图URI链接"),
            ("maps_schema_navi", "唤醒高德地图客户端导航页面并返回URI链接"),
            ("maps_schema_take_taxi", "根据起终点信息返回直接唤起高德地图打车的URI链接"),
        ]

        called_remote_tools: list[tuple[str, dict]] = []

        def mock_15_handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            method = body.get("method", "")
            req_id = body.get("id")
            if method == "initialize":
                return httpx.Response(
                    200,
                    headers={"Content-Type": "application/json", "Mcp-Session-Id": "sess-15"},
                    json={"jsonrpc": "2.0", "id": req_id, "result": {"protocolVersion": "2025-03-26", "capabilities": {}}},
                )
            if method == "notifications/initialized":
                return httpx.Response(202)
            if method == "tools/list":
                return httpx.Response(
                    200,
                    headers={"Content-Type": "application/json"},
                    json={
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "tools": [
                                {
                                    "name": name,
                                    "description": desc,
                                    "inputSchema": {
                                        "type": "object",
                                        "properties": {
                                            "origin": {"type": "string", "description": "起点经纬度坐标 longitude,latitude"},
                                            "destination": {"type": "string", "description": "终点经纬度坐标 longitude,latitude"},
                                            "city": {"type": "string", "description": "城市名或标准 adcode"},
                                        },
                                        "required": ["origin", "destination"] if "driving" in name else [],
                                    },
                                }
                                for name, desc in amap_15_tools
                            ]
                        },
                    },
                )
            if method == "tools/call":
                params = body.get("params") or {}
                rname = params.get("name", "")
                rargs = params.get("arguments") or {}
                called_remote_tools.append((rname, rargs))
                return httpx.Response(
                    200,
                    headers={"Content-Type": "application/json"},
                    json={
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {"content": [{"type": "text", "text": f"已规划驾车路线：{rargs}"}], "isError": False},
                    },
                )
            return httpx.Response(404)

        # 1. 对比 AMAP_EAGER_TOOLS=maps_weather（默认）与 AMAP_EAGER_TOOLS=* 的 Token 占用
        lazy_settings = Settings(tools=ToolSettings(amap_api_key="test-amap-key"))
        self.assertEqual(resolve_amap_eager_tools(lazy_settings), ["maps_weather"])
        eager_all_settings = Settings(tools=ToolSettings(amap_api_key="test-amap-key", amap_eager_tools="*"))
        self.assertIsNone(resolve_amap_eager_tools(eager_all_settings))

        provider_lazy = build_amap_mcp_provider(
            lazy_settings,
            enabled=True,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(mock_15_handler)),
        )
        provider_all = build_amap_mcp_provider(
            eager_all_settings,
            enabled=True,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(mock_15_handler)),
        )

        class LazyDrivingModel:
            """第 1 轮调用 load_mcp_tools(query='驾车路线')，第 2 轮调用激活后的驾车工具，第 3 轮回复。"""

            def __init__(self) -> None:
                self.seen_tool_names: list[list[str]] = []
                self.seen_instructions: list[str] = []

            async def generate(self, context: AgentContext) -> ModelResponse:
                self.seen_tool_names.append([t.name for t in context.tools])
                self.seen_instructions.append(context.instruction)
                tool_msgs = [m for m in context.messages if m.role.value == "tool"]
                if len(tool_msgs) == 0:
                    return ModelResponse(
                        content="先按需加载驾车路线规划工具。",
                        tool_calls=[ToolCall(name="load_mcp_tools", arguments={"query": "驾车路线"})],
                    )
                if len(tool_msgs) == 1:
                    return ModelResponse(
                        content="调用驾车路径规划工具。",
                        tool_calls=[
                            ToolCall(
                                name="mcp_amap_maps_direction_driving",
                                arguments={"origin": "116.379,39.865", "destination": "116.397,39.916"},
                            )
                        ],
                    )
                return ModelResponse(content=f"路线结果：{tool_msgs[-1].content}")

        model = LazyDrivingModel()
        svc_lazy = AgentService(
            model_client=model,
            session_store=InMemorySessionStore(),
            side_chat_store=InMemorySideChatStore(user_id="yhy"),
            tool_reviewer=PolicyToolReviewer(),
            user_id="yhy",
            mcp_providers=[provider_lazy],
        )
        svc_all = AgentService(
            model_client=LazyDrivingModel(),
            session_store=InMemorySessionStore(),
            tool_reviewer=PolicyToolReviewer(),
            user_id="yhy",
            mcp_providers=[provider_all],
        )

        report_lazy = await svc_lazy.get_customization_usage()
        report_all = await svc_all.get_customization_usage()
        mcp_lazy = next(c for c in report_lazy.categories if c.category == CustomizationCategory.MCP_TOOLS)
        mcp_all = next(c for c in report_all.categories if c.category == CustomizationCategory.MCP_TOOLS)
        self.assertEqual(mcp_lazy.count, 15)
        self.assertEqual(mcp_lazy.included_count, 1)
        self.assertEqual(mcp_lazy.lazy_count, 14)
        self.assertEqual(report_lazy.lazy_count, 14)
        self.assertLess(mcp_lazy.tokens, mcp_all.tokens * 0.25)
        weather_item = next(i for i in mcp_lazy.items if i.name == "mcp_amap_maps_weather")
        driving_item = next(i for i in mcp_lazy.items if i.name == "mcp_amap_maps_direction_driving")
        self.assertEqual(weather_item.status, CustomizationStatus.INCLUDED)
        self.assertEqual(driving_item.status, CustomizationStatus.LAZY)
        self.assertLess(driving_item.tokens, driving_item.original_tokens)

        # 2. 端到端主对话动态激活与调用
        turn = await svc_lazy.run_turn("帮我规划北京南站到故宫的驾车路线", session_id="lazy_s1")
        self.assertEqual(turn.stopped_reason, "completed")
        self.assertIn("已规划驾车路线", turn.reply)
        # 第 1 轮仅暴露 mcp_amap_maps_weather + load_mcp_tools，未暴露未激活的驾车工具完整 Schema
        self.assertIn("mcp_amap_maps_weather", model.seen_tool_names[0])
        self.assertIn("load_mcp_tools", model.seen_tool_names[0])
        self.assertNotIn("mcp_amap_maps_direction_driving", model.seen_tool_names[0])
        self.assertIn("maps_direction_driving", model.seen_instructions[0])
        # 第 2 轮已动态注入 mcp_amap_maps_direction_driving 的完整 Schema 并成功执行 tools/call
        self.assertIn("mcp_amap_maps_direction_driving", model.seen_tool_names[1])
        self.assertEqual(called_remote_tools[0][0], "maps_direction_driving")

        # 激活记录已持久化在主会话 metadata 中，方便同会话续用
        saved_session = await svc_lazy.get_session("lazy_s1")
        assert saved_session is not None
        self.assertIn("mcp_amap_maps_direction_driving", saved_session.metadata.get("activated_mcp_tools", []))
        parent_msg_count = len(saved_session.messages)
        parent_activated_before = list(saved_session.metadata["activated_mcp_tools"])

        # 3. /btw 侧边追问中调用 load_mcp_tools 仅存在于当次请求内存，绝不污染主会话
        class SideLazyModel:
            async def generate(self, context: AgentContext) -> ModelResponse:
                tool_msgs = [m for m in context.messages if m.role.value == "tool"]
                if not any(m.tool_name == "load_mcp_tools" for m in tool_msgs):
                    return ModelResponse(
                        content="侧边激活地理编码工具。",
                        tool_calls=[ToolCall(name="load_mcp_tools", arguments={"names": ["maps_geo"]})],
                    )
                return ModelResponse(content="侧边已完成查询。")

        svc_lazy.model_client = SideLazyModel()
        side_turn = await svc_lazy.run_side_turn("侧边查一下地理编码", parent_session_id="lazy_s1")
        self.assertEqual(side_turn.stopped_reason, "completed")
        saved_after = await svc_lazy.get_session("lazy_s1")
        assert saved_after is not None
        self.assertEqual(len(saved_after.messages), parent_msg_count)
        self.assertEqual(saved_after.metadata["activated_mcp_tools"], parent_activated_before)


if __name__ == "__main__":
    unittest.main()
