"""FastAPI Web 后端测试：验证前端静态资源、会话对话、错误格式、同源校验、回滚与长期记忆 API。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from app.adapters.web.server import build_local_hosts, create_app
from app.bootstrap import build_agent_service
from app.config import Settings


class TestFastAPIWebBackend(unittest.TestCase):
    def _make_client(
        self,
        tmpdir: str,
        *,
        user_id: str = "alice",
        allowed_hosts: set[str] | None = None,
    ) -> TestClient:
        settings = Settings()
        service, model_label = build_agent_service(
            settings,
            offline=True,
            storage="file",
            user_id=user_id,
            data_dir=Path(tmpdir),
        )
        app = create_app(service, model_label, allowed_hosts=allowed_hosts)
        return TestClient(app)

    def test_static_assets_and_status_and_docs(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            client = self._make_client(tmpdir)

            root = client.get("/")
            self.assertEqual(root.status_code, 200)
            self.assertIn("text/html", root.headers["content-type"])
            self.assertIn("MyAgent", root.text)
            self.assertIn("Content-Security-Policy", root.headers)

            css = client.get("/styles.css")
            self.assertEqual(css.status_code, 200)
            self.assertIn("text/css", css.headers["content-type"])

            css_mod = client.get("/css/base.css")
            self.assertEqual(css_mod.status_code, 200)
            self.assertIn("text/css", css_mod.headers["content-type"])

            js = client.get("/chat.js")
            self.assertEqual(js.status_code, 200)
            self.assertIn("javascript", js.headers["content-type"])

            js_mod = client.get("/js/utils.js")
            self.assertEqual(js_mod.status_code, 200)
            self.assertIn("javascript", js_mod.headers["content-type"])

            traversal = client.get("/js/..%2Fserver.py")
            self.assertEqual(traversal.status_code, 404)
            bad_ext = client.get("/css/not_found.txt")
            self.assertEqual(bad_ext.status_code, 404)

            status = client.get("/api/status")
            self.assertEqual(status.status_code, 200)
            status_body = status.json()
            self.assertEqual(status_body["model"], "mock/offline")
            self.assertTrue(status_body["offline"])
            self.assertEqual(status_body["user_id"], "alice")
            self.assertEqual(len(status_body["models"]), 1)
            self.assertEqual(status_body["models"][0]["provider"], "offline")

            health = client.get("/api/health")
            self.assertEqual(health.status_code, 200)
            self.assertEqual(health.json(), {"status": "ok"})

            openapi = client.get("/openapi.json")
            self.assertEqual(openapi.status_code, 200)
            self.assertNotIn("Content-Security-Policy", openapi.headers)

    def test_chat_session_flow_and_rollback_and_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            client = self._make_client(tmpdir)

            # 1. 发送第一轮消息（触发离线 Mock 审核拒绝 + 安全查询完整闭环）
            resp1 = client.post(
                "/api/sessions/web_01/messages",
                json={"content": "帮我处理异常订单 ORD-1001"},
            )
            self.assertEqual(resp1.status_code, 200)
            data1 = resp1.json()
            self.assertEqual(data1["id"], "web_01")
            self.assertEqual(data1["user_id"], "alice")
            self.assertEqual(len(data1["snapshots"]), 1)
            roles = [m["role"] for m in data1["messages"]]
            self.assertIn("user", roles)
            self.assertIn("tool", roles)
            self.assertIn("assistant", roles)
            self.assertTrue(any(m["intermediate"] for m in data1["messages"]))

            # 2. 会话列表与详情读取
            listed = client.get("/api/sessions")
            self.assertEqual(listed.status_code, 200)
            self.assertEqual(len(listed.json()), 1)
            self.assertEqual(listed.json()[0]["id"], "web_01")

            detail = client.get("/api/sessions/web_01")
            self.assertEqual(detail.status_code, 200)
            self.assertEqual(len(detail.json()["messages"]), len(data1["messages"]))

            # 3. 发送第二轮消息，再回滚到第二轮之前
            resp2 = client.post(
                "/api/sessions/web_01/messages",
                json={"content": "继续总结一下"},
            )
            self.assertEqual(resp2.status_code, 200)
            data2 = resp2.json()
            self.assertEqual(len(data2["snapshots"]), 2)
            self.assertGreater(len(data2["messages"]), len(data1["messages"]))

            snap_id = data2["snapshots"][1]["id"]
            rolled = client.post(
                "/api/sessions/web_01/rollback",
                json={"snapshot_id": snap_id},
            )
            self.assertEqual(rolled.status_code, 200)
            self.assertEqual(len(rolled.json()["messages"]), len(data1["messages"]))

            # 4. 校验错误响应均使用前端约定的 {"error": "..."}
            missing = client.get("/api/sessions/not_exists")
            self.assertEqual(missing.status_code, 404)
            self.assertIn("error", missing.json())

            # 5. 验证会话上下文使用量接口（包含字符分布、估算 token 与压缩进度）
            usage_resp = client.get("/api/sessions/web_01/context-usage", params={"model": "gemini-4-neon"})
            self.assertEqual(usage_resp.status_code, 200)
            usage = usage_resp.json()
            self.assertEqual(usage["session_id"], "web_01")
            self.assertEqual(usage["total_messages"], len(data1["messages"]))
            self.assertGreater(usage["instruction_chars"], 0)
            self.assertGreater(usage["estimated_context_tokens"], 0)
            self.assertEqual(usage["context_window_tokens"], 1_000_000)
            self.assertIsNotNone(usage["context_window_ratio"])
            self.assertEqual(usage["usage_source"], "estimated")
            self.assertEqual(usage["compress_trigger_messages"], 24)
            self.assertFalse(usage["will_compress_next_turn"])

            missing_usage = client.get("/api/sessions/not_exists/context-usage")
            self.assertEqual(missing_usage.status_code, 404)
            self.assertIn("error", missing_usage.json())

            empty_msg = client.post("/api/sessions/web_01/messages", json={"content": "   "})
            self.assertEqual(empty_msg.status_code, 400)
            self.assertIn("error", empty_msg.json())

            bad_id = client.post("/api/sessions/bad%20id!/messages", json={"content": "hello"})
            self.assertEqual(bad_id.status_code, 400)
            self.assertIn("error", bad_id.json())

    def test_memory_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            client = self._make_client(tmpdir, user_id="yhy")

            created = client.post(
                "/api/memories",
                json={"content": "前端由 Codex 编写，后端已切换为 FastAPI", "scope": "profile"},
            )
            self.assertEqual(created.status_code, 201)
            self.assertEqual(created.json()["source"], "MEMORY.md")

            searched = client.get("/api/memories", params={"query": "FastAPI"})
            self.assertEqual(searched.status_code, 200)
            items = searched.json()["items"]
            self.assertEqual(len(items), 1)
            self.assertIn("FastAPI", items[0]["content"])

    def test_local_host_and_origin_protection(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            hosts = build_local_hosts("127.0.0.1", 8000)
            client = self._make_client(tmpdir, allowed_hosts=hosts)

            ok = client.get("/api/status", headers={"Host": "127.0.0.1:8000"})
            self.assertEqual(ok.status_code, 200)

            bad_host = client.get("/api/status", headers={"Host": "evil.example.com"})
            self.assertEqual(bad_host.status_code, 403)
            self.assertIn("error", bad_host.json())

            bad_origin = client.get(
                "/api/status",
                headers={"Host": "127.0.0.1:8000", "Origin": "http://evil.example.com"},
            )
            self.assertEqual(bad_origin.status_code, 403)

    def test_sse_stream_endpoint_offline_events_and_headers(self) -> None:
        """验证 SSE 流式接口返回标准事件序列、Nginx 防缓冲响应头与最终完整会话落盘。"""
        with tempfile.TemporaryDirectory() as tmpdir:
            client = self._make_client(tmpdir)
            with client.stream(
                "POST",
                "/api/sessions/sse_01/messages/stream",
                json={"content": "帮我处理异常订单 ORD-1001"},
            ) as resp:
                self.assertEqual(resp.status_code, 200)
                self.assertIn("text/event-stream", resp.headers["content-type"])
                self.assertEqual(resp.headers.get("x-accel-buffering"), "no")
                raw = "".join(resp.iter_text())

            frames = [f.strip() for f in raw.split("\n\n") if f.strip()]
            events: list[tuple[str, dict]] = []
            for frame in frames:
                ev_name = ""
                data_str = ""
                for line in frame.splitlines():
                    if line.startswith("event:"):
                        ev_name = line[6:].strip()
                    elif line.startswith("data:"):
                        data_str += line[5:].strip()
                events.append((ev_name, __import__("json").loads(data_str)))

            names = [e[0] for e in events]
            self.assertIn("session", names)
            self.assertIn("tool", names)
            self.assertIn("delta", names)
            self.assertEqual(names[-1], "done")

            streamed_text = "".join(d["content"] for n, d in events if n == "delta")
            done_session = events[-1][1]
            self.assertEqual(done_session["id"], "sse_01")
            self.assertEqual(done_session["messages"][-1]["content"], streamed_text)

    def test_side_chat_stream_does_not_pollute_main_session(self) -> None:
        """验证侧边追问 SSE 接口可独立流式回答，且绝不修改主会话消息数。"""
        with tempfile.TemporaryDirectory() as tmpdir:
            client = self._make_client(tmpdir)
            # 先建立一条主会话记录
            main_resp = client.post(
                "/api/sessions/main_s1/messages",
                json={"content": "帮我处理异常订单 ORD-1001"},
            )
            self.assertEqual(main_resp.status_code, 200)
            before_count = len(main_resp.json()["messages"])

            # 在侧边追问里引用主会话片段并发起追问
            with client.stream(
                "POST",
                "/api/side-chat/stream",
                json={
                    "question": "为什么高危操作要拦截？",
                    "quote": "删除操作因高危风险已被审核拦截",
                    "session_id": "main_s1",
                    "history": [{"role": "user", "content": "先问一句"}, {"role": "assistant", "content": "好的"}],
                },
            ) as resp:
                self.assertEqual(resp.status_code, 200)
                self.assertIn("text/event-stream", resp.headers["content-type"])
                self.assertEqual(resp.headers.get("x-accel-buffering"), "no")
                raw = "".join(resp.iter_text())

            self.assertIn("event: delta", raw)
            self.assertIn("event: done", raw)
            self.assertIn("为什么高危操作要拦截", raw)

            # 验证主会话消息数完全没有被污染
            after_main = client.get("/api/sessions/main_s1").json()
            self.assertEqual(len(after_main["messages"]), before_count)

            # 空问题返回 400
            bad = client.post("/api/side-chat/stream", json={"question": "   "})
            self.assertEqual(bad.status_code, 400)
            self.assertIn("error", bad.json())

    def test_sse_reasoning_event_and_persistence_main_and_side_chat(self) -> None:
        """验证开启 enable_thinking 时主对话与侧边追问均输出 event: reasoning 并落盘 reasoning 字段。"""
        import json

        def _parse_sse(raw: str) -> list[tuple[str, dict]]:
            events: list[tuple[str, dict]] = []
            for frame in raw.split("\n\n"):
                if not frame.strip():
                    continue
                ev_name = ""
                data_str = ""
                for line in frame.splitlines():
                    if line.startswith("event:"):
                        ev_name = line[6:].strip()
                    elif line.startswith("data:"):
                        data_str += line[5:].strip()
                events.append((ev_name, json.loads(data_str)))
            return events

        with tempfile.TemporaryDirectory() as tmpdir:
            client = self._make_client(tmpdir)

            # 1. 主对话开启 enable_thinking -> 输出 reasoning + delta + done，且 GET 详情包含持久化 reasoning
            with client.stream(
                "POST",
                "/api/sessions/think_main/messages/stream",
                json={"content": "帮我总结今天的工作要点", "enable_thinking": True},
            ) as resp:
                self.assertEqual(resp.status_code, 200)
                events = _parse_sse("".join(resp.iter_text()))

            reasoning_text = "".join(d["content"] for n, d in events if n == "reasoning")
            delta_text = "".join(d["content"] for n, d in events if n == "delta")
            self.assertTrue(reasoning_text.strip())
            self.assertTrue(delta_text.strip())
            self.assertEqual(events[-1][0], "done")

            detail = client.get("/api/sessions/think_main").json()
            self.assertEqual(detail["messages"][-1]["reasoning"], reasoning_text)
            self.assertEqual(detail["messages"][-1]["content"], delta_text)

            # 2. 关闭 enable_thinking -> 不产生 event: reasoning，reasoning 为空字符串
            with client.stream(
                "POST",
                "/api/sessions/think_off/messages/stream",
                json={"content": "直接回答即可", "enable_thinking": False},
            ) as resp_off:
                self.assertEqual(resp_off.status_code, 200)
                events_off = _parse_sse("".join(resp_off.iter_text()))
            self.assertFalse(any(n == "reasoning" for n, _ in events_off))
            detail_off = client.get("/api/sessions/think_off").json()
            self.assertEqual(detail_off["messages"][-1]["reasoning"], "")

            # 3. 侧边追问开启 enable_thinking -> 输出 event: reasoning 并落盘到侧边分支
            before_main_count = len(detail["messages"])
            with client.stream(
                "POST",
                "/api/side-chat/stream",
                json={
                    "question": "进一步解释第一点",
                    "session_id": "think_main",
                    "enable_thinking": True,
                },
            ) as side_resp:
                self.assertEqual(side_resp.status_code, 200)
                side_events = _parse_sse("".join(side_resp.iter_text()))

            side_reasoning = "".join(d["content"] for n, d in side_events if n == "reasoning")
            self.assertTrue(side_reasoning.strip())
            self.assertEqual(side_events[-1][0], "done")
            side_id = side_events[-1][1]["side_id"]
            side_detail = client.get(f"/api/side-chats/{side_id}").json()
            self.assertEqual(side_detail["messages"][-1]["reasoning"], side_reasoning)

            # 主会话未被侧边追问污染
            after_main = client.get("/api/sessions/think_main").json()
            self.assertEqual(len(after_main["messages"]), before_main_count)

    def test_stream_cancellation_saves_partial_and_rolls_back_empty_turn(self) -> None:
        """验证流式取消：已输出部分内容时落盘部分回复与思考链；尚未输出时自动回滚孤立用户消息。"""
        import asyncio
        from app.adapters.review import PolicyToolReviewer
        from app.adapters.storage import InMemorySessionStore
        from app.application import AgentService
        from app.domain import ModelResponse

        class _SlowStreamingClient:
            async def generate(self, context):
                return ModelResponse(content="sync")

            async def generate_stream(self, context, *, on_delta=None, on_reasoning=None):
                last_msg = context.messages[-1].content
                if "partial" in last_msg:
                    if on_reasoning:
                        await on_reasoning("先分析一半")
                    if on_delta:
                        await on_delta("已经生成了前半段")
                    await asyncio.sleep(10)
                else:
                    await asyncio.sleep(10)
                return ModelResponse(content="never reached")

        async def _run() -> None:
            store = InMemorySessionStore()
            service = AgentService(
                model_client=_SlowStreamingClient(),
                session_store=store,
                tool_reviewer=PolicyToolReviewer(),
                user_id="u1",
            )

            # 1. 已收到部分思考链和正文后中断 -> 落盘保留部分内容并标注（已停止生成）
            gen1 = service.run_turn_stream("请测试 partial 输出", session_id="cancel_s1", user_id="u1")
            seen_events: list[str] = []
            async for item in gen1:
                seen_events.append(item["event"])
                if item["event"] == "delta":
                    break
            await gen1.aclose()

            self.assertIn("reasoning", seen_events)
            self.assertIn("delta", seen_events)
            saved1 = await service.get_session("cancel_s1", user_id="u1")
            assert saved1 is not None
            self.assertEqual(len(saved1.messages), 2)
            self.assertEqual(saved1.messages[-1].reasoning, "先分析一半")
            self.assertIn("已经生成了前半段", saved1.messages[-1].content)
            self.assertIn("已停止生成", saved1.messages[-1].content)

            # 2. 尚未收到任何输出就取消 -> 自动回滚孤立用户消息，不留脏历史
            gen2 = service.run_turn_stream("马上取消", session_id="cancel_s1", user_id="u1")
            ev = await gen2.__anext__()
            self.assertEqual(ev["event"], "session")
            await gen2.aclose()

            saved2 = await service.get_session("cancel_s1", user_id="u1")
            assert saved2 is not None
            self.assertEqual(len(saved2.messages), 2)

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
