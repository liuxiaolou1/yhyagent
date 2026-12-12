"""实时插话引导（Live Steering / Queued Message）离线单元测试。

覆盖：
1. SessionSteerBroker 活跃态生命周期、撤回、原子 drain 与跨用户隔离；
2. 工具执行期间调用 POST /api/sessions/{id}/steer，检查点 1 注入、LoopGuard 重置、
   SSE `steer_consumed` 与落盘顺序正确；
3. 模型即将结束（无 tool_calls）前收到引导消息，检查点 2 自动续跑（含 max_cycles 顺延）；
4. 消费前调用 DELETE /api/sessions/{id}/steer/{steer_id} 成功撤回且不被注入；
5. 空闲会话返回 queued=false、跨用户越权返回 404、取消生成后队列自动清空绝无残留。
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

import httpx

from app.adapters.review import PolicyToolReviewer
from app.adapters.storage import JsonFileSessionStore, LocalFileStorage
from app.adapters.web.server import create_app
from app.application import AgentService, AuthError, SessionSteerBroker
from app.domain import (
    AgentContext,
    ModelResponse,
    ToolCall,
    ToolRiskLevel,
    ToolSpec,
    UserAccount,
)


def _parse_sse(raw: str) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    for frame in raw.split("\n\n"):
        if not frame.strip() or frame.strip().startswith(":"):
            continue
        ev_name = ""
        data_parts: list[str] = []
        for line in frame.splitlines():
            if line.startswith("event:"):
                ev_name = line[6:].strip()
            elif line.startswith("data:"):
                data_parts.append(line[5:].strip())
        if ev_name and data_parts:
            events.append((ev_name, json.loads("".join(data_parts))))
    return events


class _GateTool:
    """可控暂停的安全只读工具，用于在测试中精确模拟“工具正在执行期间用户插话”。"""

    def __init__(self, *, started: asyncio.Event, release: asyncio.Event) -> None:
        self.spec = ToolSpec(
            name="slow_lookup",
            description="用于测试实时插话的模拟查询工具",
            parameters={
                "type": "object",
                "properties": {"topic": {"type": "string"}},
                "required": ["topic"],
            },
            risk_level=ToolRiskLevel.SAFE,
        )
        self.started = started
        self.release = release
        self.calls: list[dict[str, Any]] = []

    async def execute(self, arguments: dict[str, Any]) -> str:
        self.calls.append(dict(arguments))
        self.started.set()
        await self.release.wait()
        return f"lookup_ok:{arguments.get('topic', '')}"


class _ScriptedModelClient:
    """按轮次脚本化返回回复或工具调用的离线模型客户端。"""

    def __init__(self, handler) -> None:
        self._handler = handler
        self.seen_contexts: list[AgentContext] = []

    async def generate(self, context: AgentContext) -> ModelResponse:
        self.seen_contexts.append(context)
        return await self._handler(context, None)

    async def generate_stream(self, context: AgentContext, *, on_delta=None, on_reasoning=None) -> ModelResponse:
        self.seen_contexts.append(context)
        return await self._handler(context, on_delta)


class TestSessionSteerBrokerUnit(unittest.TestCase):
    def test_broker_lifecycle_isolation_and_cancel(self) -> None:
        broker = SessionSteerBroker()
        # 未注册活跃态时入队返回 None
        self.assertFalse(broker.is_active("u1", "s1"))
        self.assertIsNone(broker.enqueue("u1", "s1", "hello"))

        broker.register_active("u1", "s1")
        self.assertTrue(broker.is_active("u1", "s1"))

        # 跨用户不可入队、不可查看、不可撤回、不可消费
        self.assertIsNone(broker.enqueue("u2", "s1", "hijack"))
        m1 = broker.enqueue("u1", "s1", "第一条引导", file_ids=["f1", "f1"])
        m2 = broker.enqueue("u1", "s1", "第二条引导")
        assert m1 is not None and m2 is not None
        self.assertEqual(m1.file_ids, ["f1"])
        self.assertEqual(len(broker.list_pending("u1", "s1")), 2)
        self.assertEqual(broker.list_pending("u2", "s1"), [])

        # u2 撤回失败，u1 撤回成功
        self.assertFalse(broker.cancel("u2", "s1", m1.id))
        self.assertTrue(broker.cancel("u1", "s1", m1.id))
        self.assertFalse(broker.cancel("u1", "s1", m1.id))

        # 原子 drain 仅取出剩余的 m2
        drained = broker.drain("u1", "s1")
        self.assertEqual([m.id for m in drained], [m2.id])
        self.assertEqual(broker.drain("u1", "s1"), [])

        # unregister 返回剩余未消费项并彻底清空
        m3 = broker.enqueue("u1", "s1", "未消费的尾巴")
        assert m3 is not None
        leftover = broker.unregister_active("u1", "s1")
        self.assertEqual([m.id for m in leftover], [m3.id])
        self.assertFalse(broker.is_active("u1", "s1"))
        self.assertEqual(broker.list_pending("u1", "s1"), [])
        self.assertIsNone(broker.enqueue("u1", "s1", "已结束"))


class TestLiveSteeringEndToEnd(unittest.IsolatedAsyncioTestCase):
    async def test_steer_during_tool_execution_emits_event_persists_order_and_resets_loop_guard(self) -> None:
        """测试检查点 1：工具执行中 POST /steer -> 下一轮模型收到引导 + LoopGuard 重置 + 落盘顺序正确。"""
        with tempfile.TemporaryDirectory() as tmpdir:
            started = asyncio.Event()
            release = asyncio.Event()
            gate_tool = _GateTool(started=started, release=release)

            async def _handler(ctx: AgentContext, on_delta) -> ModelResponse:
                if ctx.cycle == 1:
                    return ModelResponse(
                        content="",
                        tool_calls=[ToolCall(id="tc_1", name="slow_lookup", arguments={"topic": "python"})],
                        model_name="script/model",
                    )
                if ctx.cycle == 2:
                    # 校验第 2 轮已收到用户插话引导，并故意再次调用相同参数工具验证 LoopGuard 已重置
                    user_texts = [m.content for m in ctx.messages if m.role.value == "user"]
                    assert any("请改为英文并再查一次" in t for t in user_texts), f"未收到引导消息: {user_texts}"
                    return ModelResponse(
                        content="",
                        tool_calls=[ToolCall(id="tc_2", name="slow_lookup", arguments={"topic": "python"})],
                        model_name="script/model",
                    )
                reply = "Adjusted in English after re-lookup."
                if on_delta is not None:
                    await on_delta(reply)
                return ModelResponse(content=reply, model_name="script/model")

            model_client = _ScriptedModelClient(_handler)
            store = JsonFileSessionStore(Path(tmpdir) / "sessions")
            file_storage = LocalFileStorage(Path(tmpdir) / "uploads")
            uploaded = await file_storage.save_bytes(
                user_id="alice",
                filename="note.txt",
                content=b"extra steer note",
                mime_type="text/plain",
            )
            service = AgentService(
                model_client=model_client,
                session_store=store,
                tool_reviewer=PolicyToolReviewer(),
                tools=[gate_tool],
                file_storage=file_storage,
                user_id="alice",
                max_repeat_calls=2,
            )
            app = create_app(service, "script/model", enable_mcp_server=False)

            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:

                async def _run_stream() -> str:
                    async with client.stream(
                        "POST",
                        "/api/sessions/steer_tool_01/messages/stream",
                        json={"content": "帮我查一下 Python"},
                    ) as resp:
                        self.assertEqual(resp.status_code, 200)
                        chunks: list[str] = []
                        async for chunk in resp.aiter_text():
                            chunks.append(chunk)
                        return "".join(chunks)

                stream_task = asyncio.create_task(_run_stream())
                await asyncio.wait_for(started.wait(), timeout=5.0)

                # 工具正在执行期间投递实时引导（含附件）——绝不阻塞 session_lock
                steer_resp = await client.post(
                    "/api/sessions/steer_tool_01/steer",
                    json={"message": "请改为英文并再查一次", "file_ids": [uploaded.id]},
                )
                self.assertEqual(steer_resp.status_code, 200)
                steer_body = steer_resp.json()
                self.assertTrue(steer_body["queued"])
                self.assertTrue(steer_body["steer_id"].startswith("str_"))
                self.assertEqual(steer_body["position"], 1)
                self.assertEqual(len(steer_body["attachments"]), 1)
                self.assertEqual(steer_body["attachments"][0]["id"], uploaded.id)

                # 放行工具（包括第 2 轮重复工具调用）
                release.set()
                raw_sse = await asyncio.wait_for(stream_task, timeout=5.0)

                events = _parse_sse(raw_sse)
                event_names = [name for name, _ in events]
                self.assertIn("steer_consumed", event_names)
                self.assertEqual(event_names[-1], "done")

                consumed = [data for name, data in events if name == "steer_consumed"]
                self.assertEqual(len(consumed), 1)
                self.assertEqual(consumed[0]["steer_id"], steer_body["steer_id"])
                self.assertEqual(consumed[0]["message"], "请改为英文并再查一次")
                self.assertEqual(len(consumed[0]["attachments"]), 1)

                # 验证第 2 次完全相同的工具调用未被 LoopGuard 误拦（两次均真实执行）
                self.assertEqual(len(gate_tool.calls), 2)

                # 验证落盘历史顺序：[user1, assistant(tool1), tool1, user_steer, assistant(tool2), tool2, assistant_final]
                detail = (await client.get("/api/sessions/steer_tool_01")).json()
                msgs = detail["messages"]
                roles = [(m["role"], m["intermediate"], m["content"]) for m in msgs]
                self.assertEqual(roles[0][0], "user")
                self.assertEqual(roles[1][0], "assistant")
                self.assertTrue(roles[1][1])
                self.assertEqual(roles[2][0], "tool")
                self.assertEqual(roles[3][0], "user")
                self.assertEqual(roles[3][2], "请改为英文并再查一次")
                self.assertEqual(len(msgs[3]["attachments"]), 1)
                self.assertEqual(roles[4][0], "assistant")
                self.assertEqual(roles[5][0], "tool")
                self.assertIn("lookup_ok:python", roles[5][2])
                self.assertEqual(roles[6][0], "assistant")
                self.assertIn("Adjusted in English", roles[6][2])

                # 验证完成后会话已空闲，再次 /steer 返回 queued=false
                idle_resp = await client.post(
                    "/api/sessions/steer_tool_01/steer",
                    json={"message": "已经结束了"},
                )
                self.assertEqual(idle_resp.status_code, 200)
                self.assertEqual(idle_resp.json()["queued"], False)
                self.assertEqual(idle_resp.json()["reason"], "idle")

    async def test_steer_before_done_continues_next_cycle_and_extends_max_cycles(self) -> None:
        """测试检查点 2：模型准备结束（无 tool_calls）前收到引导，自动续跑且顺延 max_cycles。"""
        with tempfile.TemporaryDirectory() as tmpdir:
            gen1_started = asyncio.Event()
            gen1_release = asyncio.Event()

            async def _handler(ctx: AgentContext, on_delta) -> ModelResponse:
                if ctx.cycle == 1:
                    gen1_started.set()
                    await gen1_release.wait()
                    text = "第一版初步结论"
                    if on_delta is not None:
                        await on_delta(text)
                    return ModelResponse(content=text, model_name="script/model")
                user_texts = [m.content for m in ctx.messages if m.role.value == "user"]
                self.assertIn("再补充三条可执行建议", user_texts)
                text = "补充后的三条可执行建议：1/2/3"
                if on_delta is not None:
                    await on_delta(text)
                return ModelResponse(content=text, model_name="script/model")

            service = AgentService(
                model_client=_ScriptedModelClient(_handler),
                session_store=JsonFileSessionStore(Path(tmpdir) / "sessions"),
                tool_reviewer=PolicyToolReviewer(),
                user_id="alice",
                max_cycles=1,  # 故意设为 1，验证插话触发顺延步数
            )
            app = create_app(service, "script/model", enable_mcp_server=False)
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:

                async def _run_stream() -> str:
                    async with client.stream(
                        "POST",
                        "/api/sessions/steer_done_01/messages/stream",
                        json={"content": "给我一个结论"},
                    ) as resp:
                        self.assertEqual(resp.status_code, 200)
                        return "".join([chunk async for chunk in resp.aiter_text()])

                stream_task = asyncio.create_task(_run_stream())
                await asyncio.wait_for(gen1_started.wait(), timeout=5.0)

                steer_resp = await client.post(
                    "/api/sessions/steer_done_01/steer",
                    json={"message": "再补充三条可执行建议"},
                )
                self.assertEqual(steer_resp.status_code, 200)
                self.assertTrue(steer_resp.json()["queued"])

                gen1_release.set()
                raw_sse = await asyncio.wait_for(stream_task, timeout=5.0)
                events = _parse_sse(raw_sse)

                names = [n for n, _ in events]
                self.assertIn("steer_consumed", names)
                self.assertEqual(names[-1], "done")

                done_session = events[-1][1]
                msgs = done_session["messages"]
                self.assertEqual(
                    [(m["role"], m["content"]) for m in msgs],
                    [
                        ("user", "给我一个结论"),
                        ("assistant", "第一版初步结论"),
                        ("user", "再补充三条可执行建议"),
                        ("assistant", "补充后的三条可执行建议：1/2/3"),
                    ],
                )

    async def test_cancel_queued_steer_before_consumption(self) -> None:
        """测试消费前通过 DELETE /api/sessions/{id}/steer/{steer_id} 撤回，绝不被注入。"""
        with tempfile.TemporaryDirectory() as tmpdir:
            started = asyncio.Event()
            release = asyncio.Event()
            gate_tool = _GateTool(started=started, release=release)

            async def _handler(ctx: AgentContext, on_delta) -> ModelResponse:
                if ctx.cycle == 1:
                    return ModelResponse(
                        content="",
                        tool_calls=[ToolCall(id="tc_1", name="slow_lookup", arguments={"topic": "rust"})],
                        model_name="script/model",
                    )
                user_texts = [m.content for m in ctx.messages if m.role.value == "user"]
                self.assertNotIn("这条要撤回", user_texts)
                self.assertIn("保留这条引导", user_texts)
                text = "只采纳了保留的引导"
                if on_delta is not None:
                    await on_delta(text)
                return ModelResponse(content=text, model_name="script/model")

            service = AgentService(
                model_client=_ScriptedModelClient(_handler),
                session_store=JsonFileSessionStore(Path(tmpdir) / "sessions"),
                tool_reviewer=PolicyToolReviewer(),
                tools=[gate_tool],
                user_id="alice",
            )
            app = create_app(service, "script/model", enable_mcp_server=False)
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                stream_task = asyncio.create_task(
                    client.post(
                        "/api/sessions/steer_cancel_01/messages/stream",
                        json={"content": "查一下 Rust"},
                    )
                )
                await asyncio.wait_for(started.wait(), timeout=5.0)

                s1 = (await client.post("/api/sessions/steer_cancel_01/steer", json={"message": "这条要撤回"})).json()
                # 同时兼容未携带 application/json 请求头的旧缓存前端客户端（text/plain JSON 字符串）
                s2_resp = await client.post(
                    "/api/sessions/steer_cancel_01/steer",
                    content='{"message":"保留这条引导","file_ids":[]}'.encode("utf-8"),
                    headers={"Content-Type": "text/plain;charset=UTF-8"},
                )
                self.assertEqual(s2_resp.status_code, 200)
                s2 = s2_resp.json()
                self.assertEqual(s1["position"], 1)
                self.assertEqual(s2["position"], 2)

                del_resp = await client.delete(f"/api/sessions/steer_cancel_01/steer/{s1['steer_id']}")
                self.assertEqual(del_resp.status_code, 200)
                self.assertEqual(del_resp.json(), {"cancelled": True, "steer_id": s1["steer_id"]})

                # 重复撤回返回 cancelled=false
                del_again = await client.delete(f"/api/sessions/steer_cancel_01/steer/{s1['steer_id']}")
                self.assertEqual(del_again.status_code, 200)
                self.assertEqual(del_again.json()["cancelled"], False)

                release.set()
                resp = await asyncio.wait_for(stream_task, timeout=5.0)
                events = _parse_sse(resp.text)
                consumed = [d for n, d in events if n == "steer_consumed"]
                self.assertEqual(len(consumed), 1)
                self.assertEqual(consumed[0]["steer_id"], s2["steer_id"])
                self.assertEqual(consumed[0]["message"], "保留这条引导")

    async def test_cross_user_isolation_and_cancel_cleanup_no_ghost_residue(self) -> None:
        """测试跨用户越权 /steer 返回 404，以及取消生成后队列清空绝不残留到下一次对话。"""
        with tempfile.TemporaryDirectory() as tmpdir:
            started = asyncio.Event()
            release = asyncio.Event()
            gate_tool = _GateTool(started=started, release=release)

            async def _handler(ctx: AgentContext, on_delta) -> ModelResponse:
                if ctx.cycle == 1 and any("第一轮" in m.content for m in ctx.messages):
                    return ModelResponse(
                        content="",
                        tool_calls=[ToolCall(id="tc_1", name="slow_lookup", arguments={"topic": "iso"})],
                        model_name="script/model",
                    )
                text = "clean second turn"
                if on_delta is not None:
                    await on_delta(text)
                return ModelResponse(content=text, model_name="script/model")

            service = AgentService(
                model_client=_ScriptedModelClient(_handler),
                session_store=JsonFileSessionStore(Path(tmpdir) / "sessions"),
                tool_reviewer=PolicyToolReviewer(),
                tools=[gate_tool],
                user_id="alice",
            )
            class _StubAuthService:
                async def startup(self) -> None:
                    return None

                async def verify_token(self, token: str) -> UserAccount:
                    uid = (token or "").strip()
                    if uid not in ("alice", "bob"):
                        raise AuthError("invalid token", status_code=401, code="INVALID_TOKEN")
                    return UserAccount(
                        id=uid,
                        username=uid,
                        email=f"{uid}@example.com",
                        password_hash="stub",
                    )

            app = create_app(
                service,
                "script/model",
                enable_mcp_server=False,
                auth_service=_StubAuthService(),  # type: ignore[arg-type]
                auth_required=True,
            )

            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                # 1. 不存在的会话 -> 404
                missing = await client.post(
                    "/api/sessions/nonexistent_sess/steer",
                    json={"message": "hello"},
                    headers={"Authorization": "Bearer alice"},
                )
                self.assertEqual(missing.status_code, 404)

                # 2. 直接通过 service.run_turn_stream 启动 alice 的流式任务并在工具中暂停
                gen = service.run_turn_stream("第一轮任务", session_id="iso_01", user_id="alice")

                async def _consume_gen() -> None:
                    async for _ in gen:
                        pass

                task = asyncio.create_task(_consume_gen())
                await asyncio.wait_for(started.wait(), timeout=5.0)

                # 3. bob 越权向 alice 的活跃会话投递与撤回 -> 均返回 404
                bob_steer = await client.post(
                    "/api/sessions/iso_01/steer",
                    json={"message": "bob 越权注入"},
                    headers={"Authorization": "Bearer bob"},
                )
                self.assertEqual(bob_steer.status_code, 404)

                alice_steer = await client.post(
                    "/api/sessions/iso_01/steer",
                    json={"message": "alice 的排队消息"},
                    headers={"Authorization": "Bearer alice"},
                )
                self.assertEqual(alice_steer.status_code, 200)
                self.assertTrue(alice_steer.json()["queued"])
                steer_id = alice_steer.json()["steer_id"]

                bob_del = await client.delete(
                    f"/api/sessions/iso_01/steer/{steer_id}",
                    headers={"Authorization": "Bearer bob"},
                )
                self.assertEqual(bob_del.status_code, 404)
                # alice 的队列仍完好
                self.assertEqual(len(service.steer_broker.list_pending("alice", "iso_01")), 1)

                # 4. 模拟用户点击“停止”取消流式任务 -> 队列自动清空、状态注销
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                self.assertFalse(service.steer_broker.is_active("alice", "iso_01"))
                self.assertEqual(service.steer_broker.list_pending("alice", "iso_01"), [])

                # 5. 开启下一次正常对话，验证绝不会意外收到上次被取消的排队引导消息
                second_events: list[dict[str, Any]] = []
                async for ev in service.run_turn_stream("全新的第二轮", session_id="iso_01", user_id="alice"):
                    second_events.append(ev)
                self.assertFalse(any(ev["event"] == "steer_consumed" for ev in second_events))
                self.assertEqual(second_events[-1]["event"], "done")
                saved = await service.get_session("iso_01", user_id="alice")
                assert saved is not None
                self.assertFalse(any("alice 的排队消息" in m.content for m in saved.messages))


if __name__ == "__main__":
    unittest.main()
