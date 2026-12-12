"""多用户数据隔离、ContextVar 工具上下文、细粒度并发锁与管理员权限边界测试（全离线 Mock）。"""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

import httpx
from fastapi.testclient import TestClient

from app.adapters.auth import InMemoryAuthStore, InMemoryEmailSender
from app.adapters.gateway import ModelGateway
from app.adapters.mcp import build_chrome_devtools_mcp_config
from app.adapters.review.policy_reviewer import PolicyToolReviewer
from app.adapters.storage import (
    JsonFileSessionStore,
    JsonFileSideChatStore,
    LocalFileMemoryStore,
)
from app.adapters.tools.builtin import RememberTool, SearchMemoryTool
from app.adapters.web.server import create_app
from app.application import AgentService, AuthService
from app.config import ProviderEndpoint, Settings
from app.domain import (
    AgentContext,
    ModelResponse,
    ToolCall,
    ToolResult,
    ToolRiskLevel,
    ToolSpec,
)


class _ScriptedMultiUserModel:
    """可记录每次模型调用收到的工具列表，并按提示词触发 remember / search_memory 工具的离线模型。"""

    def __init__(self) -> None:
        self.seen_tools_by_prompt: dict[str, list[str]] = {}

    async def generate(self, context: AgentContext, *, provider: str | None = None, model: str | None = None) -> ModelResponse:
        del provider, model
        last_user = next((m.content for m in reversed(context.messages) if m.role.value == "user"), "")
        self.seen_tools_by_prompt[last_user] = [t.name for t in context.tools]

        last_msg = context.messages[-1]
        if last_msg.role.value == "tool":
            return ModelResponse(
                content=f"工具结果已确认：{last_msg.content}",
                model_name="mock/multi-user",
            )

        if last_user.startswith("REMEMBER_PROFILE:"):
            fact = last_user.split(":", 1)[1].strip()
            return ModelResponse(
                content="准备写入长期偏好",
                tool_calls=[ToolCall(id="tc_mem_1", name="remember", arguments={"content": fact, "scope": "profile"})],
                model_name="mock/multi-user",
            )
        if last_user.startswith("REMEMBER_DAILY:"):
            fact = last_user.split(":", 1)[1].strip()
            return ModelResponse(
                content="准备写入日常记忆",
                tool_calls=[ToolCall(id="tc_mem_2", name="remember", arguments={"content": fact, "scope": "daily"})],
                model_name="mock/multi-user",
            )
        if last_user.startswith("SEARCH_MEM:"):
            query = last_user.split(":", 1)[1].strip()
            return ModelResponse(
                content="准备检索记忆",
                tool_calls=[ToolCall(id="tc_mem_3", name="search_memory", arguments={"query": query, "limit": 10})],
                model_name="mock/multi-user",
            )

        return ModelResponse(content=f"收到：{last_user}", model_name="mock/multi-user")

    async def generate_stream(
        self,
        context: AgentContext,
        *,
        on_delta: Any = None,
        provider: str | None = None,
        model: str | None = None,
    ) -> ModelResponse:
        resp = await self.generate(context, provider=provider, model=model)
        if on_delta is not None and resp.content:
            await on_delta(resp.content)
        return resp

    async def summarize(self, messages, previous_summary: str = "") -> str:
        del messages, previous_summary
        return "mock summary"


class _SlowGateModel:
    """支持通过 asyncio.Event 控制特定提示词阻塞的流式模型，用于验证细粒度并发锁。"""

    def __init__(self, started_event: asyncio.Event, release_event: asyncio.Event) -> None:
        self._started = started_event
        self._release = release_event

    async def generate(self, context: AgentContext, *, provider: str | None = None, model: str | None = None) -> ModelResponse:
        del provider, model
        last_user = next((m.content for m in reversed(context.messages) if m.role.value == "user"), "")
        if "SLOW_HOLD" in last_user:
            self._started.set()
            await self._release.wait()
        return ModelResponse(content=f"DONE:{last_user}", model_name="mock/slow-gate")

    async def generate_stream(
        self,
        context: AgentContext,
        *,
        on_delta: Any = None,
        provider: str | None = None,
        model: str | None = None,
    ) -> ModelResponse:
        del provider, model
        last_user = next((m.content for m in reversed(context.messages) if m.role.value == "user"), "")
        if "SLOW_HOLD" in last_user:
            if on_delta is not None:
                await on_delta("PART1:")
            self._started.set()
            await self._release.wait()
            if on_delta is not None:
                await on_delta("PART2")
            return ModelResponse(content="PART1:PART2", model_name="mock/slow-gate")
        resp = await self.generate(context)
        if on_delta is not None and resp.content:
            await on_delta(resp.content)
        return resp

    async def summarize(self, messages, previous_summary: str = "") -> str:
        del messages, previous_summary
        return "mock summary"


class _FakeMcpTool:
    """模拟标准 MCP 工具（支持区分公共无状态工具 vs admin_only 浏览器工具）。"""

    def __init__(
        self,
        *,
        name: str,
        server_name: str,
        admin_only: bool,
        description: str,
    ) -> None:
        self.spec = ToolSpec(
            name=name,
            description=description,
            parameters={"type": "object", "properties": {}, "required": []},
            risk_level=ToolRiskLevel.SAFE,
        )
        self.mcp_server = server_name
        self.remote_name = name.split("__")[-1]
        self.lazy = False
        self.admin_only = admin_only

    async def execute(self, arguments: dict[str, Any]) -> ToolResult:
        del arguments
        return ToolResult(tool_name=self.spec.name, success=True, output=f"ok:{self.spec.name}")


def _build_auth_service(admin_emails: list[str] | None = None) -> tuple[AuthService, InMemoryEmailSender]:
    del admin_emails
    store = InMemoryAuthStore()
    emailer = InMemoryEmailSender()
    return (
        AuthService(
            auth_store=store,
            email_sender=emailer,
            jwt_secret="multi-user-test-jwt-secret-0123456789abcdef",
            access_token_expire_minutes=60,
            code_expire_minutes=10,
            code_cooldown_seconds=1,
        ),
        emailer,
    )


def _register_user(client: TestClient, emailer: InMemoryEmailSender, *, username: str, email: str) -> dict[str, Any]:
    send_resp = client.post("/api/auth/send-code", json={"email": email, "purpose": "register"})
    assert send_resp.status_code == 200, send_resp.text
    code = emailer.sent[-1].code
    reg_resp = client.post(
        "/api/auth/register",
        json={
            "username": username,
            "email": email,
            "password": "StrongPassword123!",
            "code": code,
        },
    )
    assert reg_resp.status_code == 201, reg_resp.text
    return reg_resp.json()


def _parse_mcp_payload(resp: httpx.Response) -> dict[str, Any]:
    content_type = resp.headers.get("content-type", "")
    if "application/json" in content_type:
        return resp.json()
    for line in resp.text.splitlines():
        if line.startswith("data:"):
            raw = line[len("data:") :].strip()
            if raw:
                return json.loads(raw)
    raise AssertionError(f"无法解析 MCP 响应: {resp.text!r}")


class TestMultiUserIsolation(unittest.TestCase):
    def test_1_anti_idor_across_sessions_side_chats_memories_and_mcp(self) -> None:
        """验证用户 A 与用户 B 的会话、侧边分支、长期记忆及 /mcp 完全隔离，越权一律 404。"""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            model = _ScriptedMultiUserModel()
            mem_store = LocalFileMemoryStore(base_dir=base)
            session_store = JsonFileSessionStore(base_dir=base, user_id="default")
            side_store = JsonFileSideChatStore(base_dir=base, user_id="default")
            service = AgentService(
                model_client=model,
                session_store=session_store,
                tools=[RememberTool(mem_store, user_id="default"), SearchMemoryTool(mem_store, user_id="default")],
                tool_reviewer=PolicyToolReviewer(),
                memory_store=mem_store,
                side_chat_store=side_store,
                user_id="default",
            )
            auth_service, emailer = _build_auth_service()
            app = create_app(
                service,
                model_label="mock/multi-user",
                auth_service=auth_service,
                auth_required=True,
                enable_mcp_server=True,
            )

            with TestClient(app) as client:
                alice = _register_user(client, emailer, username="alice_iso", email="alice@example.com")
                bob = _register_user(client, emailer, username="bob_iso", email="bob@example.com")
                alice_uid = alice["user"]["id"]
                bob_uid = bob["user"]["id"]
                alice_headers = {"Authorization": f"Bearer {alice['access_token']}"}
                bob_headers = {"Authorization": f"Bearer {bob['access_token']}"}

                # Alice 创建主会话、侧边追问和长期记忆
                msg_resp = client.post(
                    "/api/sessions/s_alice_secret/messages",
                    headers=alice_headers,
                    json={"content": "这是 Alice 的私密计划"},
                )
                self.assertEqual(msg_resp.status_code, 200)
                alice_sess = msg_resp.json()
                self.assertEqual(alice_sess["user_id"], alice_uid)
                snap_id = alice_sess["snapshots"][0]["id"]

                side_resp = client.post(
                    "/api/side-chat/stream",
                    headers=alice_headers,
                    json={"question": "Alice 侧边追问", "session_id": "s_alice_secret"},
                )
                self.assertEqual(side_resp.status_code, 200)
                alice_sides = client.get("/api/sessions/s_alice_secret/side-chats", headers=alice_headers)
                self.assertEqual(alice_sides.status_code, 200)
                self.assertEqual(len(alice_sides.json()), 1)
                alice_side_id = alice_sides.json()[0]["id"]

                mem_resp = client.post(
                    "/api/memories",
                    headers=alice_headers,
                    json={"content": "Alice 绝密偏好：只喝拿铁", "scope": "profile"},
                )
                self.assertEqual(mem_resp.status_code, 201)
                self.assertEqual(mem_resp.json()["user_id"], alice_uid)

                # Bob 不能列出、读取、发送、流式写入或回滚 Alice 的会话（全部 404）
                bob_list = client.get("/api/sessions", headers=bob_headers)
                self.assertEqual(bob_list.status_code, 200)
                self.assertEqual(bob_list.json(), [])

                self.assertEqual(client.get("/api/sessions/s_alice_secret", headers=bob_headers).status_code, 404)
                self.assertEqual(
                    client.get("/api/sessions/s_alice_secret/context-usage", headers=bob_headers).status_code, 404
                )
                self.assertEqual(
                    client.post(
                        "/api/sessions/s_alice_secret/messages",
                        headers=bob_headers,
                        json={"content": "Bob 越权写入"},
                    ).status_code,
                    404,
                )
                self.assertEqual(
                    client.post(
                        "/api/sessions/s_alice_secret/messages/stream",
                        headers=bob_headers,
                        json={"content": "Bob 越权流式写入"},
                    ).status_code,
                    404,
                )
                self.assertEqual(
                    client.post(
                        "/api/sessions/s_alice_secret/rollback",
                        headers=bob_headers,
                        json={"snapshot_id": snap_id},
                    ).status_code,
                    404,
                )

                # Bob 不能查看、追问或删除 Alice 的侧边分支（全部 404）
                self.assertEqual(
                    client.get("/api/sessions/s_alice_secret/side-chats", headers=bob_headers).status_code, 404
                )
                self.assertEqual(client.get(f"/api/side-chats/{alice_side_id}", headers=bob_headers).status_code, 404)
                self.assertEqual(
                    client.delete(f"/api/side-chats/{alice_side_id}", headers=bob_headers).status_code, 404
                )
                self.assertEqual(
                    client.post(
                        "/api/side-chat/stream",
                        headers=bob_headers,
                        json={"question": "越权追问父会话", "session_id": "s_alice_secret"},
                    ).status_code,
                    404,
                )
                self.assertEqual(
                    client.post(
                        "/api/side-chat/stream",
                        headers=bob_headers,
                        json={"question": "越权追问侧边分支", "side_id": alice_side_id},
                    ).status_code,
                    404,
                )

                # Bob 看不到 Alice 的长期记忆
                bob_mem = client.get("/api/memories", headers=bob_headers)
                self.assertEqual(bob_mem.status_code, 200)
                self.assertEqual(bob_mem.json()["user_id"], bob_uid)
                self.assertEqual(bob_mem.json()["items"], [])

                # 验证 /mcp 使用 Bob 的 JWT 时严格隔离到 Bob 租户，无法窥探或写入 Alice 数据
                mcp_base_headers = {
                    "Content-Type": "application/json",
                    "Accept": "application/json, text/event-stream",
                    **bob_headers,
                }
                init_resp = client.post(
                    "/mcp",
                    headers=mcp_base_headers,
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {
                            "protocolVersion": "2025-03-26",
                            "capabilities": {},
                            "clientInfo": {"name": "bob-muse", "version": "1.0"},
                        },
                    },
                )
                self.assertEqual(init_resp.status_code, 200)
                mcp_sid = init_resp.headers.get("mcp-session-id")
                self.assertTrue(mcp_sid)
                mcp_headers = {**mcp_base_headers, "mcp-session-id": mcp_sid}

                client.post(
                    "/mcp",
                    headers=mcp_headers,
                    json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                )

                # Bob 通过 /mcp list_sessions -> 空
                list_call = _parse_mcp_payload(
                    client.post(
                        "/mcp",
                        headers=mcp_headers,
                        json={
                            "jsonrpc": "2.0",
                            "id": 2,
                            "method": "tools/call",
                            "params": {"name": "list_sessions", "arguments": {}},
                        },
                    )
                )
                list_data = json.loads(list_call["result"]["content"][0]["text"])
                self.assertEqual(list_data["user_id"], bob_uid)
                self.assertEqual(list_data["count"], 0)

                # Bob 通过 /mcp get_session 读取 Alice 会话 -> found=False
                get_call = _parse_mcp_payload(
                    client.post(
                        "/mcp",
                        headers=mcp_headers,
                        json={
                            "jsonrpc": "2.0",
                            "id": 3,
                            "method": "tools/call",
                            "params": {"name": "get_session", "arguments": {"session_id": "s_alice_secret"}},
                        },
                    )
                )
                get_data = json.loads(get_call["result"]["content"][0]["text"])
                self.assertFalse(get_data["found"])

                # Bob 通过 /mcp chat_with_agent 尝试写入 Alice 会话 -> 拒绝
                hijack_call = _parse_mcp_payload(
                    client.post(
                        "/mcp",
                        headers=mcp_headers,
                        json={
                            "jsonrpc": "2.0",
                            "id": 4,
                            "method": "tools/call",
                            "params": {
                                "name": "chat_with_agent",
                                "arguments": {"prompt": "hijack", "session_id": "s_alice_secret"},
                            },
                        },
                    )
                )
                hijack_data = json.loads(hijack_call["result"]["content"][0]["text"])
                self.assertIn("error", hijack_data)

                # Bob 通过 /mcp 读取 myagent://memory/profile -> 不含 Alice 偏好
                res_call = _parse_mcp_payload(
                    client.post(
                        "/mcp",
                        headers=mcp_headers,
                        json={
                            "jsonrpc": "2.0",
                            "id": 5,
                            "method": "resources/read",
                            "params": {"uri": "myagent://memory/profile"},
                        },
                    )
                )
                profile_text = res_call["result"]["contents"][0]["text"]
                self.assertNotIn("只喝拿铁", profile_text)

                # 确认 Alice 原会话和侧边分支完全未被污染
                alice_check = client.get("/api/sessions/s_alice_secret", headers=alice_headers)
                self.assertEqual(alice_check.status_code, 200)
                self.assertEqual(len(alice_check.json()["messages"]), 2)
                self.assertEqual(client.get(f"/api/side-chats/{alice_side_id}", headers=alice_headers).status_code, 200)

    def test_2_contextvar_tool_memory_physical_isolation(self) -> None:
        """验证 RememberTool / SearchMemoryTool 通过 ContextVar 按当前用户物理隔离落盘到 .data/<uid>/memory/。"""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            model = _ScriptedMultiUserModel()
            mem_store = LocalFileMemoryStore(base_dir=base)
            session_store = JsonFileSessionStore(base_dir=base, user_id="default")
            service = AgentService(
                model_client=model,
                session_store=session_store,
                tools=[RememberTool(mem_store, user_id="default"), SearchMemoryTool(mem_store, user_id="default")],
                tool_reviewer=PolicyToolReviewer(),
                memory_store=mem_store,
                user_id="default",
            )
            auth_service, emailer = _build_auth_service()
            app = create_app(
                service,
                model_label="mock/multi-user",
                auth_service=auth_service,
                auth_required=True,
                enable_mcp_server=False,
            )

            with TestClient(app) as client:
                alice = _register_user(client, emailer, username="alice_mem", email="alice_mem@example.com")
                bob = _register_user(client, emailer, username="bob_mem", email="bob_mem@example.com")
                alice_uid = alice["user"]["id"]
                bob_uid = bob["user"]["id"]
                alice_headers = {"Authorization": f"Bearer {alice['access_token']}"}
                bob_headers = {"Authorization": f"Bearer {bob['access_token']}"}

                # Alice 通过 Agent 内置 remember 工具写入长期记忆
                r1 = client.post(
                    "/api/sessions/a_mem_1/messages",
                    headers=alice_headers,
                    json={"content": "REMEMBER_PROFILE:Alice 偏好手冲黑咖啡"},
                )
                self.assertEqual(r1.status_code, 200)
                r2 = client.post(
                    "/api/sessions/a_mem_1/messages",
                    headers=alice_headers,
                    json={"content": "REMEMBER_DAILY:Alice 今天在西湖边写代码"},
                )
                self.assertEqual(r2.status_code, 200)

                # Bob 通过 Agent 内置 remember 工具写入自己的记忆
                r3 = client.post(
                    "/api/sessions/b_mem_1/messages",
                    headers=bob_headers,
                    json={"content": "REMEMBER_PROFILE:Bob 偏好凤凰单丛乌龙茶"},
                )
                self.assertEqual(r3.status_code, 200)

                # 校验物理目录隔离：分别落在 <base>/<alice_uid>/memory 与 <base>/<bob_uid>/memory，且 default 未被污染
                alice_profile = base / alice_uid / "memory" / "MEMORY.md"
                bob_profile = base / bob_uid / "memory" / "MEMORY.md"
                default_profile = base / "default" / "memory" / "MEMORY.md"
                self.assertTrue(alice_profile.exists())
                self.assertTrue(bob_profile.exists())
                self.assertFalse(default_profile.exists())
                self.assertIn("手冲黑咖啡", alice_profile.read_text(encoding="utf-8"))
                self.assertNotIn("乌龙茶", alice_profile.read_text(encoding="utf-8"))
                self.assertIn("凤凰单丛乌龙茶", bob_profile.read_text(encoding="utf-8"))
                self.assertNotIn("手冲黑咖啡", bob_profile.read_text(encoding="utf-8"))

                # Bob 通过内置 search_memory 搜 Alice 关键词搜不到，搜自己关键词可命中
                b_search_alice = client.post(
                    "/api/sessions/b_mem_1/messages",
                    headers=bob_headers,
                    json={"content": "SEARCH_MEM:黑咖啡"},
                )
                self.assertEqual(b_search_alice.status_code, 200)
                last_reply_1 = b_search_alice.json()["messages"][-1]["content"]
                self.assertNotIn("手冲黑咖啡", last_reply_1)

                b_search_self = client.post(
                    "/api/sessions/b_mem_1/messages",
                    headers=bob_headers,
                    json={"content": "SEARCH_MEM:乌龙茶"},
                )
                self.assertEqual(b_search_self.status_code, 200)
                last_reply_2 = b_search_self.json()["messages"][-1]["content"]
                self.assertIn("凤凰单丛乌龙茶", last_reply_2)

    def test_3_fine_grained_session_locks_concurrency(self) -> None:
        """验证用户 A 流式阻塞期间：用户 B 正常并发返回 200，用户 A 同会话并发返回 409，用户 A 另一会话返回 200。"""

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                started = asyncio.Event()
                release = asyncio.Event()
                model = _SlowGateModel(started, release)
                service = AgentService(
                    model_client=model,
                    session_store=JsonFileSessionStore(base_dir=base, user_id="default"),
                    tool_reviewer=PolicyToolReviewer(),
                    user_id="default",
                )
                auth_service, emailer = _build_auth_service()
                app = create_app(
                    service,
                    model_label="mock/slow-gate",
                    auth_service=auth_service,
                    auth_required=True,
                    enable_mcp_server=False,
                )

                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                    # 注册 Alice 与 Bob
                    async def _reg(username: str, email: str) -> dict[str, str]:
                        r = await client.post("/api/auth/send-code", json={"email": email, "purpose": "register"})
                        self.assertEqual(r.status_code, 200)
                        code = emailer.sent[-1].code
                        reg = await client.post(
                            "/api/auth/register",
                            json={"username": username, "email": email, "password": "StrongPassword123!", "code": code},
                        )
                        self.assertEqual(reg.status_code, 201)
                        return {"Authorization": f"Bearer {reg.json()['access_token']}"}

                    alice_headers = await _reg("alice_lock", "alice_lock@example.com")
                    bob_headers = await _reg("bob_lock", "bob_lock@example.com")

                    # 启动 Alice 在 s_a1 的慢流式请求（在 model 内阻塞等待 release）
                    stream_body: list[str] = []

                    async def _run_alice_stream() -> int:
                        async with client.stream(
                            "POST",
                            "/api/sessions/s_a1/messages/stream",
                            headers=alice_headers,
                            json={"content": "SLOW_HOLD"},
                        ) as resp:
                            async for chunk in resp.aiter_text():
                                stream_body.append(chunk)
                            return resp.status_code

                    alice_task = asyncio.create_task(_run_alice_stream())
                    await asyncio.wait_for(started.wait(), timeout=3.0)

                    # 1) Alice 同一会话并发 -> 409
                    same_session_resp = await client.post(
                        "/api/sessions/s_a1/messages",
                        headers=alice_headers,
                        json={"content": "同会话并发"},
                    )
                    self.assertEqual(same_session_resp.status_code, 409)

                    same_session_stream = await client.post(
                        "/api/sessions/s_a1/messages/stream",
                        headers=alice_headers,
                        json={"content": "同会话流式并发"},
                    )
                    self.assertEqual(same_session_stream.status_code, 409)

                    # 2) Bob 并发发送 -> 200（完全不被 Alice 阻塞）
                    bob_resp = await client.post(
                        "/api/sessions/s_b1/messages",
                        headers=bob_headers,
                        json={"content": "Bob 正常并发请求"},
                    )
                    self.assertEqual(bob_resp.status_code, 200)
                    self.assertIn("DONE:Bob 正常并发请求", bob_resp.json()["messages"][-1]["content"])

                    # 3) Alice 另一会话 s_a2 并发 -> 200（细粒度按 session 隔离）
                    alice_other_resp = await client.post(
                        "/api/sessions/s_a2/messages",
                        headers=alice_headers,
                        json={"content": "Alice 另一会话"},
                    )
                    self.assertEqual(alice_other_resp.status_code, 200)

                    # 放行 Alice 的慢流式请求，确认正常结束并释放锁
                    release.set()
                    alice_status = await asyncio.wait_for(alice_task, timeout=3.0)
                    self.assertEqual(alice_status, 200)
                    joined_sse = "".join(stream_body)
                    self.assertIn("event: done", joined_sse)
                    self.assertIn("PART1:PART2", joined_sse)

                    # 锁释放后，Alice 可继续在 s_a1 发送新消息
                    after_resp = await client.post(
                        "/api/sessions/s_a1/messages",
                        headers=alice_headers,
                        json={"content": "锁释放后续聊"},
                    )
                    self.assertEqual(after_resp.status_code, 200)

        asyncio.run(_run())

    def test_4_admin_permissions_and_admin_only_browser_mcp_isolation(self) -> None:
        """验证管理员路由 403/200 边界、/api/auth/me is_admin 与 admin_only 浏览器 MCP 工具过滤。"""
        # 同时验证 Chrome DevTools 预设默认标记 admin_only=True
        chrome_cfg = build_chrome_devtools_mcp_config()
        self.assertTrue(chrome_cfg.admin_only)

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            model = _ScriptedMultiUserModel()
            public_tool = _FakeMcpTool(
                name="mcp__amap__maps_weather",
                server_name="amap",
                admin_only=False,
                description="公共无状态天气工具",
            )
            browser_tool = _FakeMcpTool(
                name="mcp__chrome_devtools__take_screenshot",
                server_name="chrome_devtools",
                admin_only=True,
                description="仅管理员可用的宿主机浏览器截图工具",
            )
            settings = Settings(
                default_provider="default",
                providers={
                    "default": ProviderEndpoint(
                        name="default",
                        api_key="dummy-key",
                        base_url="https://example.invalid/v1",
                        default_model="mock-model",
                    )
                },
            )
            gateway = ModelGateway(
                settings,
                offline=True,
            )
            service = AgentService(
                model_client=model,
                session_store=JsonFileSessionStore(base_dir=base, user_id="default"),
                tools=[public_tool, browser_tool],
                tool_reviewer=PolicyToolReviewer(),
                user_id="default",
            )
            auth_service, emailer = _build_auth_service(admin_emails=["Admin@Example.com"])
            app = create_app(
                service,
                model_label="mock/multi-user",
                gateway=gateway,
                auth_service=auth_service,
                auth_required=True,
                admin_emails=["Admin@Example.com"],
                enable_mcp_server=False,
            )

            with TestClient(app) as client:
                admin = _register_user(client, emailer, username="boss_admin", email="admin@example.com")
                member = _register_user(client, emailer, username="plain_user", email="member@example.com")
                admin_headers = {"Authorization": f"Bearer {admin['access_token']}"}
                member_headers = {"Authorization": f"Bearer {member['access_token']}"}

                # /api/auth/me 与 /api/status 准确返回 is_admin
                self.assertTrue(admin["user"]["is_admin"])
                self.assertFalse(member["user"]["is_admin"])
                self.assertTrue(client.get("/api/auth/me", headers=admin_headers).json()["is_admin"])
                self.assertFalse(client.get("/api/auth/me", headers=member_headers).json()["is_admin"])
                self.assertTrue(client.get("/api/status", headers=admin_headers).json()["is_admin"])
                self.assertFalse(client.get("/api/status", headers=member_headers).json()["is_admin"])

                # 普通用户仍可 GET /api/v1/models 选择模型，但所有管理端点均返回 403
                self.assertEqual(client.get("/api/v1/models", headers=member_headers).status_code, 200)
                self.assertEqual(
                    client.post(
                        "/api/v1/models",
                        headers=member_headers,
                        json={
                            "provider": "openai",
                            "model": "gpt-4o-mini",
                            "name": "Hack Model",
                            "base_url": "https://api.openai.com/v1",
                            "api_key": "sk-test",
                        },
                    ).status_code,
                    403,
                )
                self.assertEqual(
                    client.delete("/api/v1/models/openai/gpt-4o-mini", headers=member_headers).status_code,
                    403,
                )
                self.assertEqual(client.get("/api/v1/usage", headers=member_headers).status_code, 403)
                self.assertEqual(client.get("/api/mcp/servers", headers=member_headers).status_code, 403)
                self.assertEqual(client.post("/api/mcp/reload", headers=member_headers).status_code, 403)

                # 管理员访问全部管理端点正常 200/201
                self.assertEqual(client.get("/api/v1/usage", headers=admin_headers).status_code, 200)
                self.assertEqual(client.get("/api/mcp/servers", headers=admin_headers).status_code, 200)
                self.assertEqual(client.post("/api/mcp/reload", headers=admin_headers).status_code, 200)
                created = client.post(
                    "/api/v1/models",
                    headers=admin_headers,
                    json={
                        "provider": "custom_team",
                        "model": "team-model-v1",
                        "name": "Team Model",
                        "base_url": "https://example.invalid/v1",
                        "api_key": "sk-team-secret",
                    },
                )
                self.assertEqual(created.status_code, 201)
                created_id = created.json()["id"]
                self.assertEqual(
                    client.delete(f"/api/v1/models/{created_id}", headers=admin_headers).status_code,
                    200,
                )

                # 普通用户对话时，admin_only=True 浏览器 MCP 工具自动过滤隐藏，公共无状态工具保留
                m_turn = client.post(
                    "/api/sessions/m_tool_check/messages",
                    headers=member_headers,
                    json={"content": "MEMBER_TOOL_CHECK"},
                )
                self.assertEqual(m_turn.status_code, 200)
                member_tools = model.seen_tools_by_prompt["MEMBER_TOOL_CHECK"]
                self.assertIn("mcp__amap__maps_weather", member_tools)
                self.assertNotIn("mcp__chrome_devtools__take_screenshot", member_tools)

                # 普通用户的 Customizations 面板也不暴露 admin_only 工具
                m_usage = client.get("/api/customizations/usage", headers=member_headers).json()
                m_mcp_items = [
                    item["name"]
                    for cat in m_usage["categories"]
                    if cat["category"] == "mcp_tools"
                    for item in cat["items"]
                ]
                self.assertIn("mcp__amap__maps_weather", m_mcp_items)
                self.assertNotIn("mcp__chrome_devtools__take_screenshot", m_mcp_items)

                # 管理员对话与 Customizations 面板均可正常看到并使用 admin_only 浏览器 MCP 工具
                a_turn = client.post(
                    "/api/sessions/a_tool_check/messages",
                    headers=admin_headers,
                    json={"content": "ADMIN_TOOL_CHECK"},
                )
                self.assertEqual(a_turn.status_code, 200)
                admin_tools = model.seen_tools_by_prompt["ADMIN_TOOL_CHECK"]
                self.assertIn("mcp__amap__maps_weather", admin_tools)
                self.assertIn("mcp__chrome_devtools__take_screenshot", admin_tools)

                a_usage = client.get("/api/customizations/usage", headers=admin_headers).json()
                a_mcp_items = [
                    item["name"]
                    for cat in a_usage["categories"]
                    if cat["category"] == "mcp_tools"
                    for item in cat["items"]
                ]
                self.assertIn("mcp__chrome_devtools__take_screenshot", a_mcp_items)


if __name__ == "__main__":
    unittest.main()
