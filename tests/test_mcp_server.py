"""MyAgent 对外 Streamable HTTP MCP Server (`/mcp`) 单元测试。

全部使用离线 Mock 模型与临时本地目录，不依赖任何外部网络。
覆盖：
1. `/mcp`（无末尾斜杠，禁止 307 重定向）完整 initialize -> notifications/initialized -> tools/list -> tools/call；
2. `chat_with_agent` 多轮续聊落盘、`list_sessions`/`get_session` 查询与 `side_question` 隔离不污染主会话；
3. `remember` + `search_memory` + `myagent://memory/profile` 长期记忆互通；
4. `MYAGENT_MCP_TOKEN` 鉴权（缺/错 token 返回 401，正确 Bearer 放行）及 `/mcp` 跳过 Origin 但保留本机回环 Host 保护。
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from app.adapters.web.server import build_local_hosts, create_app
from app.bootstrap import build_agent_service
from app.config import Settings, ToolSettings


def _parse_mcp_response(resp: Any) -> dict[str, Any]:
    """解析 Streamable HTTP 返回的 application/json 或 text/event-stream JSON-RPC 负载。"""
    ctype = (resp.headers.get("content-type") or "").lower()
    if "text/event-stream" in ctype:
        for raw_line in resp.text.splitlines():
            line = raw_line.strip()
            if not line.startswith("data:"):
                continue
            data_str = line[5:].strip()
            if not data_str or data_str == "[DONE]":
                continue
            parsed = json.loads(data_str)
            if isinstance(parsed, dict) and ("result" in parsed or "error" in parsed):
                return parsed
        raise AssertionError(f"SSE 响应中未找到有效 JSON-RPC 结果: {resp.text!r}")
    return resp.json()


class _McpTestSession:
    """面向 TestClient 的轻量 Streamable HTTP MCP 会话辅助器（禁用自动重定向以严查 307）。"""

    def __init__(self, client: TestClient, *, headers: dict[str, str] | None = None) -> None:
        self.client = client
        self.extra_headers = dict(headers or {})
        self.session_id: str | None = None
        self._seq = 0

    def _next_id(self) -> int:
        self._seq += 1
        return self._seq

    def _headers(self) -> dict[str, str]:
        h = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            **self.extra_headers,
        }
        if self.session_id:
            h["Mcp-Session-Id"] = self.session_id
        return h

    def post_raw(self, payload: dict[str, Any]) -> Any:
        return self.client.post("/mcp", json=payload, headers=self._headers(), follow_redirects=False)

    def initialize(self) -> tuple[Any, dict[str, Any]]:
        req_id = self._next_id()
        resp = self.post_raw(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "muse-test", "version": "1.0.0"},
                },
            }
        )
        if resp.status_code == 200:
            self.session_id = resp.headers.get("mcp-session-id")
            parsed = _parse_mcp_response(resp)
            # 发送标准 notifications/initialized
            notif = self.post_raw({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
            assert notif.status_code in (200, 202, 204), f"unexpected initialized status: {notif.status_code}"
            return resp, parsed
        return resp, {}

    def rpc(self, method: str, params: dict[str, Any] | None = None) -> tuple[Any, dict[str, Any]]:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": self._next_id(), "method": method}
        if params is not None:
            payload["params"] = params
        resp = self.post_raw(payload)
        return resp, _parse_mcp_response(resp)

    def call_tool_json(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        resp, rpc = self.rpc("tools/call", {"name": name, "arguments": arguments})
        assert resp.status_code == 200, f"tools/call HTTP {resp.status_code}: {resp.text}"
        assert resp.headers.get("x-accel-buffering") == "no"
        result = rpc["result"]
        assert not result.get("isError"), f"tool returned isError: {result}"
        text = result["content"][0]["text"]
        return json.loads(text)


class TestMyAgentMcpServer(unittest.TestCase):
    def test_1_streamable_http_protocol_chat_side_question_and_memory_end_to_end(self) -> None:
        """覆盖场景 1/2/3：无 307 重定向、完整握手/发现/调用、多轮续聊、侧边追问零污染与长期记忆互通。"""
        with tempfile.TemporaryDirectory() as tmp_dir:
            settings = Settings()
            service, model_label = build_agent_service(
                settings,
                offline=True,
                storage="file",
                user_id="muse_user",
                data_dir=Path(tmp_dir),
            )
            app = create_app(
                service,
                model_label,
                allowed_hosts=build_local_hosts("127.0.0.1", 8000),
                offline=True,
            )

            # 模拟本机 Muse（localhost:8000 + 桌面客户端自定义 Origin）
            with TestClient(app, base_url="http://localhost:8000") as client:
                mcp = _McpTestSession(client, headers={"Origin": "app://muse.local"})

                # 1. initialize：严查返回 200（绝无 307 重定向）与 X-Accel-Buffering: no
                init_resp, init_rpc = mcp.initialize()
                self.assertEqual(init_resp.status_code, 200)
                self.assertEqual(init_resp.headers.get("x-accel-buffering"), "no")
                self.assertTrue(mcp.session_id)
                self.assertEqual(init_rpc["result"]["serverInfo"]["name"], "myagent")

                # 2. tools/list：确认 6 个精简工具全部就绪
                list_resp, list_rpc = mcp.rpc("tools/list", {})
                self.assertEqual(list_resp.status_code, 200)
                tool_names = {t["name"] for t in list_rpc["result"]["tools"]}
                self.assertEqual(
                    tool_names,
                    {
                        "chat_with_agent",
                        "side_question",
                        "search_memory",
                        "remember",
                        "list_sessions",
                        "get_session",
                    },
                )

                # 3. chat_with_agent 多轮续聊落盘
                turn1 = mcp.call_tool_json("chat_with_agent", {"prompt": "请帮我处理异常订单 ORD-1001"})
                self.assertTrue(turn1["session_id"])
                self.assertTrue(turn1["reply"])
                self.assertEqual(turn1["stopped_reason"], "completed")
                self.assertGreaterEqual(len(turn1["tool_events"]), 1)

                sid = turn1["session_id"]
                turn2 = mcp.call_tool_json("chat_with_agent", {"prompt": "请再简要总结一下上面的处理结论", "session_id": sid})
                self.assertEqual(turn2["session_id"], sid)
                self.assertTrue(turn2["reply"])

                # 校验 list_sessions 与 get_session 可见且与 Web API /api/sessions 互通
                sessions_res = mcp.call_tool_json("list_sessions", {"limit": 10})
                self.assertTrue(any(s["id"] == sid for s in sessions_res["sessions"]))

                detail_before = mcp.call_tool_json("get_session", {"session_id": sid})
                self.assertTrue(detail_before["found"])
                msg_count_before = len(detail_before["messages"])
                self.assertGreaterEqual(msg_count_before, 4)

                # 4. side_question 独立只读追问：绝不污染主会话消息数，也绝不写入长期记忆
                side_res = mcp.call_tool_json(
                    "side_question",
                    {
                        "question": "顺便解释一下这里为什么会先触发风控拦截？",
                        "parent_session_id": sid,
                        "quote": "异常订单 ORD-1001",
                    },
                )
                self.assertTrue(side_res["side_id"])
                self.assertEqual(side_res["parent_session_id"], sid)
                self.assertTrue(side_res["reply"])

                detail_after = mcp.call_tool_json("get_session", {"session_id": sid})
                self.assertEqual(len(detail_after["messages"]), msg_count_before)

                # 5. remember + search_memory + myagent://memory/profile 互通
                rem_profile = mcp.call_tool_json(
                    "remember",
                    {"content": "我偏好简洁的中文技术答复，默认使用 FastAPI 与三层架构。", "scope": "profile"},
                )
                self.assertTrue(rem_profile["saved"])
                self.assertEqual(rem_profile["scope"], "profile")

                rem_daily = mcp.call_tool_json(
                    "remember",
                    {"content": "今天验证了 Muse 通过 localhost:8000/mcp 连接 MyAgent。", "scope": "daily"},
                )
                self.assertTrue(rem_daily["saved"])
                self.assertEqual(rem_daily["scope"], "daily")

                search_res = mcp.call_tool_json("search_memory", {"query": "FastAPI", "limit": 5})
                self.assertGreaterEqual(search_res["count"], 1)
                self.assertTrue(any("FastAPI" in item["content"] for item in search_res["items"]))

                # 验证 resources/list 与 resources/read myagent://memory/profile
                res_list_resp, res_list_rpc = mcp.rpc("resources/list", {})
                self.assertEqual(res_list_resp.status_code, 200)
                uris = {r["uri"] for r in res_list_rpc["result"]["resources"]}
                self.assertIn("myagent://memory/profile", uris)

                res_read_resp, res_read_rpc = mcp.rpc("resources/read", {"uri": "myagent://memory/profile"})
                self.assertEqual(res_read_resp.status_code, 200)
                profile_text = res_read_rpc["result"]["contents"][0]["text"]
                self.assertIn("FastAPI", profile_text)

                # 6. 验证本机回环 Host 保护依然对 /mcp 生效（伪造外部 Host 返回 403）
                evil_resp = client.post(
                    "/mcp",
                    json={"jsonrpc": "2.0", "id": 999, "method": "initialize", "params": {}},
                    headers={
                        "Host": "evil.example.com",
                        "Content-Type": "application/json",
                        "Accept": "application/json, text/event-stream",
                    },
                    follow_redirects=False,
                )
                self.assertEqual(evil_resp.status_code, 403)

    def test_2_optional_bearer_token_auth_and_masked_config(self) -> None:
        """覆盖场景 4：配置 MYAGENT_MCP_TOKEN 时无/错 token 返回 401，正确 Bearer 正常放行，且脱敏摘要不泄露密钥。"""
        secret_token = "myagent-mcp-secret-token-2026"
        settings = Settings(tools=ToolSettings(myagent_mcp_token=secret_token))
        summary = settings.masked_summary()
        self.assertEqual(summary["tools"]["myagent_mcp_auth"], "bearer token configured")
        self.assertNotIn(secret_token, str(summary))

        with tempfile.TemporaryDirectory() as tmp_dir:
            service, model_label = build_agent_service(
                settings,
                offline=True,
                storage="file",
                user_id="auth_user",
                data_dir=Path(tmp_dir),
            )
            app = create_app(
                service,
                model_label,
                mcp_auth_token=secret_token,
                offline=True,
            )

            with TestClient(app) as client:
                # 1. 无 Authorization 头 -> 401
                no_auth = _McpTestSession(client)
                r1, _ = no_auth.initialize()
                self.assertEqual(r1.status_code, 401)
                self.assertEqual(r1.headers.get("x-accel-buffering"), "no")

                # 2. 错误 Bearer Token -> 401
                bad_auth = _McpTestSession(client, headers={"Authorization": "Bearer wrong-token"})
                r2, _ = bad_auth.initialize()
                self.assertEqual(r2.status_code, 401)

                # 3. 正确 Bearer Token -> 200 并成功完成 tools/list
                ok_auth = _McpTestSession(client, headers={"Authorization": f"Bearer {secret_token}"})
                r3, init_rpc = ok_auth.initialize()
                self.assertEqual(r3.status_code, 200)
                self.assertEqual(init_rpc["result"]["serverInfo"]["name"], "myagent")

                list_resp, list_rpc = ok_auth.rpc("tools/list", {})
                self.assertEqual(list_resp.status_code, 200)
                self.assertEqual(len(list_rpc["result"]["tools"]), 6)


if __name__ == "__main__":
    unittest.main()
