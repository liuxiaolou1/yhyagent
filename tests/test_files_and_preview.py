"""文件上传、按用户隔离防越权、安全下载、预览、上下文分流折叠与文件工具闭环测试（全离线 Mock）。"""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi.testclient import TestClient

from app.adapters.auth import InMemoryAuthStore, InMemoryEmailSender
from app.adapters.llm.openai_client import OpenAIModelClient
from app.adapters.review.policy_reviewer import PolicyToolReviewer
from app.adapters.storage import (
    InMemoryFileStorage,
    JsonFileSessionStore,
    JsonFileSideChatStore,
    LocalFileStorage,
)
from app.adapters.tools import ReadUploadedFileTool, SaveDownloadFileTool
from app.adapters.web.server import create_app
from app.application import AgentService, AuthService
from app.domain import AgentContext, ModelResponse, Role, ToolCall

# 1x1 透明 PNG 最小合法字节
TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)


class _FileAwareMockModel:
    """记录每轮收到的 AgentContext，并按指令触发 read_uploaded_file / save_download_file 的离线模型。"""

    def __init__(self) -> None:
        self.captured_contexts: list[AgentContext] = []

    async def generate(self, context: AgentContext) -> ModelResponse:
        self.captured_contexts.append(context.model_copy(deep=True))
        last_msg = context.messages[-1]
        if last_msg.role == Role.TOOL:
            return ModelResponse(
                content=f"工具已完成：{last_msg.content}",
                model_name="mock/files",
            )

        last_user = next((m.content for m in reversed(context.messages) if m.role == Role.USER), "")
        first_line = last_user.splitlines()[0].strip() if last_user else ""
        if first_line.startswith("READ_PAGE:"):
            parts = first_line.split(":")
            fid = parts[1].strip()
            offset = int(parts[2]) if len(parts) > 2 else 600
            limit = int(parts[3]) if len(parts) > 3 else 500
            return ModelResponse(
                content="正在分页读取文件",
                tool_calls=[
                    ToolCall(
                        id="tc_read_file",
                        name="read_uploaded_file",
                        arguments={"file_id": fid, "offset": offset, "limit": limit},
                    )
                ],
                model_name="mock/files",
            )

        if first_line.startswith("GEN_REPORT:"):
            fname = first_line.split(":", 1)[1].strip() or "分析结论.md"
            return ModelResponse(
                content="正在生成可下载报告",
                tool_calls=[
                    ToolCall(
                        id="tc_gen_file",
                        name="save_download_file",
                        arguments={
                            "filename": fname,
                            "content": "# 自动化分析报告\n\n核心结论：测试通过。",
                            "mime_type": "text/markdown",
                        },
                    )
                ],
                model_name="mock/files",
            )

        return ModelResponse(content=f"已收到：{last_user[:80]}", model_name="mock/files")

    async def generate_stream(self, context: AgentContext, *, on_delta: Any = None) -> ModelResponse:
        resp = await self.generate(context)
        if on_delta is not None and resp.content and not resp.tool_calls:
            await on_delta(resp.content)
        return resp


def _build_auth_service() -> tuple[AuthService, InMemoryEmailSender]:
    store = InMemoryAuthStore()
    emailer = InMemoryEmailSender()
    return (
        AuthService(
            auth_store=store,
            email_sender=emailer,
            jwt_secret="files-test-jwt-secret-0123456789abcdef",
            access_token_expire_minutes=60,
            code_expire_minutes=10,
            code_cooldown_seconds=1,
        ),
        emailer,
    )


def _register_user(client: TestClient, emailer: InMemoryEmailSender, *, username: str, email: str) -> dict[str, Any]:
    r1 = client.post("/api/auth/send-code", json={"email": email, "purpose": "register"})
    assert r1.status_code == 200, r1.text
    r2 = client.post(
        "/api/auth/register",
        json={
            "username": username,
            "email": email,
            "password": "StrongPassword123!",
            "code": emailer.sent[-1].code,
        },
    )
    assert r2.status_code == 201, r2.text
    return r2.json()


class TestFilesAndPreview(unittest.TestCase):
    def test_1_upload_user_isolation_anti_idor_and_path_traversal(self) -> None:
        """验证文件按用户物理隔离存储、防路径穿越，以及用户 B 越权预览/下载/删除/引用均返回 404。"""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            model = _FileAwareMockModel()
            file_storage = LocalFileStorage(base_dir=base, user_id="default")
            service = AgentService(
                model_client=model,
                session_store=JsonFileSessionStore(base_dir=base, user_id="default"),
                side_chat_store=JsonFileSideChatStore(base_dir=base, user_id="default"),
                file_storage=file_storage,
                tools=[
                    ReadUploadedFileTool(file_storage, user_id="default"),
                    SaveDownloadFileTool(file_storage, user_id="default"),
                ],
                tool_reviewer=PolicyToolReviewer(),
                user_id="default",
            )
            auth_service, emailer = _build_auth_service()
            app = create_app(
                service,
                model_label="mock/files",
                auth_service=auth_service,
                auth_required=True,
                enable_mcp_server=False,
            )

            with TestClient(app) as client:
                alice = _register_user(client, emailer, username="alice_file", email="alice_f@example.com")
                bob = _register_user(client, emailer, username="bob_file", email="bob_f@example.com")
                alice_uid = alice["user"]["id"]
                alice_headers = {"Authorization": f"Bearer {alice['access_token']}"}
                bob_headers = {"Authorization": f"Bearer {bob['access_token']}"}

                # 上传包含路径穿越字符的文件名，应清洗展示名并严格以内部 file_id 落盘到 <alice_uid>/files/
                up = client.post(
                    "/api/files",
                    headers=alice_headers,
                    files={"file": ("../../etc/机密笔记.txt", "Alice 的私密资料内容".encode("utf-8"), "text/plain")},
                )
                self.assertEqual(up.status_code, 201, up.text)
                meta = up.json()
                fid = meta["id"]
                self.assertEqual(meta["user_id"], alice_uid)
                self.assertEqual(meta["filename"], "机密笔记.txt")
                self.assertEqual(meta["kind"], "document")

                # 校验磁盘物理路径隔离（绝不含原始文件名，且位于 alice_uid 下）
                alice_bins = list((base / alice_uid / "files").rglob(f"{fid}.bin"))
                self.assertEqual(len(alice_bins), 1)
                self.assertFalse(any(base.rglob("*机密笔记*")))

                # Bob 访问 Alice 的文件：下载、预览、删除、在消息中挂载均返回 404
                self.assertEqual(client.get(f"/api/files/{fid}", headers=bob_headers).status_code, 404)
                self.assertEqual(client.get(f"/api/files/{fid}/preview", headers=bob_headers).status_code, 404)
                self.assertEqual(client.delete(f"/api/files/{fid}", headers=bob_headers).status_code, 404)
                self.assertEqual(
                    client.post(
                        "/api/sessions/bob_s1/messages",
                        headers=bob_headers,
                        json={"content": "偷看 Alice 文件", "file_ids": [fid]},
                    ).status_code,
                    404,
                )

                # Alice 自己可以正常预览、下载并删除
                self.assertEqual(client.get(f"/api/files/{fid}/preview", headers=alice_headers).status_code, 200)
                dl = client.get(f"/api/files/{fid}", headers=alice_headers)
                self.assertEqual(dl.status_code, 200)
                self.assertEqual(dl.content.decode("utf-8"), "Alice 的私密资料内容")

                del_resp = client.delete(f"/api/files/{fid}", headers=alice_headers)
                self.assertEqual(del_resp.status_code, 200)
                self.assertTrue(del_resp.json()["deleted"])
                self.assertEqual(client.get(f"/api/files/{fid}", headers=alice_headers).status_code, 404)

    def test_2_rfc5987_chinese_download_and_xss_inline_protection(self) -> None:
        """验证中文文件名 RFC 5987 下载头、X-Content-Type-Options: nosniff，以及 .html/.svg 强制 attachment 防 XSS。"""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            file_storage = LocalFileStorage(base_dir=base, user_id="default")
            service = AgentService(
                model_client=_FileAwareMockModel(),
                session_store=JsonFileSessionStore(base_dir=base, user_id="default"),
                file_storage=file_storage,
                tool_reviewer=PolicyToolReviewer(),
                user_id="default",
            )
            app = create_app(service, model_label="mock/files", enable_mcp_server=False)

            with TestClient(app) as client:
                # 1. 中文文件名 CSV 下载头检查
                cn_name = "参考文献_2026分析.csv"
                csv_up = client.post(
                    "/api/files",
                    files={"file": (cn_name, "作者,年份\n张三,2026\n".encode("utf-8"), "text/csv")},
                )
                self.assertEqual(csv_up.status_code, 201)
                csv_id = csv_up.json()["id"]
                csv_dl = client.get(f"/api/files/{csv_id}")
                self.assertEqual(csv_dl.status_code, 200)
                self.assertEqual(csv_dl.headers.get("x-content-type-options"), "nosniff")
                cd = csv_dl.headers.get("content-disposition", "")
                self.assertTrue(cd.startswith("attachment;"))
                self.assertIn(f"filename*=UTF-8''{quote(cn_name, safe='')}", cd)

                # 2. .html 与 .svg 即便携带 ?inline=1 也必须强制 attachment，绝不返回 inline/text/html/image/svg+xml
                html_id = client.post(
                    "/api/files",
                    files={"file": ("poc.html", b"<script>alert(1)</script>", "text/html")},
                ).json()["id"]
                svg_id = client.post(
                    "/api/files",
                    files={"file": ("icon.svg", b"<svg onload='alert(1)'></svg>", "image/svg+xml")},
                ).json()["id"]
                for xss_id in (html_id, svg_id):
                    r = client.get(f"/api/files/{xss_id}?inline=1")
                    self.assertEqual(r.status_code, 200)
                    self.assertEqual(r.headers.get("x-content-type-options"), "nosniff")
                    self.assertTrue(r.headers.get("content-disposition", "").startswith("attachment;"))
                    self.assertEqual(r.headers.get("content-type"), "application/octet-stream")

                # 3. 安全光栅 PNG 图片：?inline=1 返回 inline + image/png；默认返回 attachment
                png_id = client.post(
                    "/api/files",
                    files={"file": ("截图.png", TINY_PNG, "image/png")},
                ).json()["id"]
                r_inline = client.get(f"/api/files/{png_id}?inline=1")
                self.assertEqual(r_inline.status_code, 200)
                self.assertTrue(r_inline.headers.get("content-disposition", "").startswith("inline;"))
                self.assertEqual(r_inline.headers.get("content-type"), "image/png")

                r_attach = client.get(f"/api/files/{png_id}")
                self.assertTrue(r_attach.headers.get("content-disposition", "").startswith("attachment;"))

    def test_3_preview_structures_for_csv_text_image_and_optional_degradation(self) -> None:
        """验证 CSV 表格、文本、图片预览结构及未安装可选依赖（pdf/xlsx/docx）时的友好降级。"""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            file_storage = LocalFileStorage(base_dir=base, user_id="default")
            service = AgentService(
                model_client=_FileAwareMockModel(),
                session_store=JsonFileSessionStore(base_dir=base, user_id="default"),
                file_storage=file_storage,
                tool_reviewer=PolicyToolReviewer(),
                user_id="default",
            )
            app = create_app(service, model_label="mock/files", enable_mcp_server=False)

            with TestClient(app) as client:
                # CSV 表格预览
                csv_bytes = "作者,年份,核心发现\nAlice,2025,三层架构清晰\nBob,2026,懒加载省 Token\n".encode("utf-8")
                csv_meta = client.post("/api/files", files={"file": ("papers.csv", csv_bytes, "text/csv")}).json()
                self.assertEqual(csv_meta["kind"], "table")
                self.assertEqual(csv_meta["row_count"], 2)
                self.assertEqual(csv_meta["col_count"], 3)
                csv_prev = client.get(f"/api/files/{csv_meta['id']}/preview").json()
                self.assertEqual(csv_prev["preview_type"], "table")
                self.assertEqual(csv_prev["columns"], ["作者", "年份", "核心发现"])
                self.assertEqual(csv_prev["rows"], [["Alice", "2025", "三层架构清晰"], ["Bob", "2026", "懒加载省 Token"]])
                self.assertFalse(csv_prev["truncated"])

                # Markdown 文档预览
                md_meta = client.post(
                    "/api/files",
                    files={"file": ("notes.md", "# 标题\n正文内容".encode("utf-8"), "text/markdown")},
                ).json()
                md_prev = client.get(f"/api/files/{md_meta['id']}/preview").json()
                self.assertEqual(md_prev["preview_type"], "text")
                self.assertIn("# 标题", md_prev["text"])
                self.assertFalse(md_prev["truncated"])

                # 图片预览元数据
                img_meta = client.post("/api/files", files={"file": ("demo.png", TINY_PNG, "image/png")}).json()
                img_prev = client.get(f"/api/files/{img_meta['id']}/preview").json()
                self.assertEqual(img_prev["preview_type"], "image")
                self.assertEqual(img_prev["inline_url"], f"/api/files/{img_meta['id']}?inline=1")

                # 可选依赖文件（.pdf / .xlsx / .docx）上传不崩溃并友好返回预览
                for fname, mime in (
                    ("sample.pdf", "application/pdf"),
                    ("sheet.xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
                    ("doc.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
                ):
                    r = client.post("/api/files", files={"file": (fname, b"dummy-binary-payload", mime)})
                    self.assertEqual(r.status_code, 201)
                    prev = client.get(f"/api/files/{r.json()['id']}/preview")
                    self.assertEqual(prev.status_code, 200)

    def test_4_context_injection_large_file_preview_and_history_folding(self) -> None:
        """验证短文本全文注入、大文件（>4000字）前 600 字预览、历史轮次自动折叠与图片最近 2 轮 base64 编码。"""

        async def _run() -> None:
            storage = InMemoryFileStorage(user_id="default")
            model = _FileAwareMockModel()
            service = AgentService(
                model_client=model,
                session_store=JsonFileSessionStore(base_dir=Path(tempfile.mkdtemp()), user_id="default"),
                file_storage=storage,
                tools=[ReadUploadedFileTool(storage, user_id="default")],
                tool_reviewer=PolicyToolReviewer(),
                user_id="default",
            )

            short_att = await storage.save_bytes(
                user_id="default",
                filename="short.txt",
                content="短文本完整内容_UNIQUE_SHORT_TOKEN".encode("utf-8"),
                mime_type="text/plain",
            )
            large_text = ("A" * 600) + "TAIL_SHOULD_NOT_BE_INLINED_" + ("B" * 5000)
            large_att = await storage.save_bytes(
                user_id="default",
                filename="large_doc.txt",
                content=large_text.encode("utf-8"),
                mime_type="text/plain",
            )
            img_att = await storage.save_bytes(
                user_id="default",
                filename="chart.png",
                content=TINY_PNG,
                mime_type="image/png",
            )

            # 第 1 轮：同时上传短文、大文件、图片
            await service.run_turn(
                "请分析这三个附件",
                session_id="s_fold",
                file_ids=[short_att.id, large_att.id, img_att.id],
            )
            ctx1 = model.captured_contexts[-1]
            u1 = ctx1.messages[-1]
            # 短文全文注入
            self.assertIn("短文本完整内容_UNIQUE_SHORT_TOKEN", u1.content)
            # 大文件仅注入前 600 字预览，绝不硬塞 600 字之后的尾部
            self.assertIn("大文件附件: large_doc.txt", u1.content)
            self.assertIn("read_uploaded_file", u1.content)
            self.assertNotIn("TAIL_SHOULD_NOT_BE_INLINED_", u1.content)
            # 第 1 轮图片序列化为 OpenAI image_url (base64)
            serialized1 = await OpenAIModelClient.serialize_messages_with_files(ctx1, storage)
            user_payload1 = [m for m in serialized1 if m["role"] == "user"][-1]
            self.assertIsInstance(user_payload1["content"], list)
            image_parts1 = [p for p in user_payload1["content"] if p.get("type") == "image_url"]
            self.assertEqual(len(image_parts1), 1)
            self.assertTrue(image_parts1[0]["image_url"]["url"].startswith("data:image/png;base64,"))

            # 第 2 轮：无新附件 -> 第 1 轮非图片文本已折叠为占位；第 1 轮图片仍在最近 2 轮内，视觉模型仍可见
            await service.run_turn("继续追问一下", session_id="s_fold")
            ctx2 = model.captured_contexts[-1]
            user_msgs2 = [m for m in ctx2.messages if m.role == Role.USER]
            self.assertNotIn("短文本完整内容_UNIQUE_SHORT_TOKEN", user_msgs2[0].content)
            self.assertIn(f"[历史文件附件: short.txt (file_id={short_att.id}", user_msgs2[0].content)
            serialized2 = await OpenAIModelClient.serialize_messages_with_files(ctx2, storage)
            first_user_payload2 = [m for m in serialized2 if m["role"] == "user"][0]
            self.assertIsInstance(first_user_payload2["content"], list)

            # 第 3 轮：第 1 轮已超出最近 2 轮窗口 -> 第 1 轮图片也自动折叠为轻量文本占位，不再发 base64
            await service.run_turn("第三轮总结", session_id="s_fold")
            ctx3 = model.captured_contexts[-1]
            user_msgs3 = [m for m in ctx3.messages if m.role == Role.USER]
            self.assertIn(f"[历史图片附件: chart.png (file_id={img_att.id})]", user_msgs3[0].content)
            self.assertEqual(user_msgs3[0].attachments, [])
            serialized3 = await OpenAIModelClient.serialize_messages_with_files(ctx3, storage)
            first_user_payload3 = [m for m in serialized3 if m["role"] == "user"][0]
            self.assertIsInstance(first_user_payload3["content"], str)
            self.assertNotIn("data:image/png;base64,", first_user_payload3["content"])

        asyncio.run(_run())

    def test_5_read_and_save_download_tools_and_side_chat_isolation(self) -> None:
        """验证 read_uploaded_file 分页与跨用户隔离、save_download_file 自动挂载助手附件，以及 /btw 侧边隔离。"""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            model = _FileAwareMockModel()
            file_storage = LocalFileStorage(base_dir=base, user_id="default")
            service = AgentService(
                model_client=model,
                session_store=JsonFileSessionStore(base_dir=base, user_id="default"),
                side_chat_store=JsonFileSideChatStore(base_dir=base, user_id="default"),
                file_storage=file_storage,
                tools=[
                    ReadUploadedFileTool(file_storage, user_id="default"),
                    SaveDownloadFileTool(file_storage, user_id="default"),
                ],
                tool_reviewer=PolicyToolReviewer(),
                user_id="default",
            )
            auth_service, emailer = _build_auth_service()
            app = create_app(
                service,
                model_label="mock/files",
                auth_service=auth_service,
                auth_required=True,
                enable_mcp_server=False,
            )

            with TestClient(app) as client:
                alice = _register_user(client, emailer, username="alice_tool", email="alice_t@example.com")
                bob = _register_user(client, emailer, username="bob_tool", email="bob_t@example.com")
                alice_headers = {"Authorization": f"Bearer {alice['access_token']}"}
                bob_headers = {"Authorization": f"Bearer {bob['access_token']}"}

                # Alice 上传长文本
                long_body = ("P" * 600) + "SECOND_PAGE_SECRET_MARKER" + ("Q" * 1000)
                up = client.post(
                    "/api/files",
                    headers=alice_headers,
                    files={"file": ("long.txt", long_body.encode("utf-8"), "text/plain")},
                )
                self.assertEqual(up.status_code, 201)
                alice_fid = up.json()["id"]

                # 1. Alice 主对话调用 read_uploaded_file 分页读取第二页
                read_resp = client.post(
                    "/api/sessions/a_tool_s1/messages",
                    headers=alice_headers,
                    json={"content": f"READ_PAGE:{alice_fid}:600:100"},
                )
                self.assertEqual(read_resp.status_code, 200)
                self.assertIn("SECOND_PAGE_SECRET_MARKER", read_resp.json()["messages"][-1]["content"])

                # 2. Bob 通过 read_uploaded_file 尝试读 Alice 的 file_id -> found=False，零泄露
                bob_read = client.post(
                    "/api/sessions/b_tool_s1/messages",
                    headers=bob_headers,
                    json={"content": f"READ_PAGE:{alice_fid}:0:200"},
                )
                self.assertEqual(bob_read.status_code, 200)
                bob_reply = bob_read.json()["messages"][-1]["content"]
                self.assertIn('"found": false', bob_reply)
                self.assertNotIn("SECOND_PAGE_SECRET_MARKER", bob_reply)

                # 3. Alice 主对话调用 save_download_file -> 自动挂载到助手消息 attachments，并可预览和下载
                gen_resp = client.post(
                    "/api/sessions/a_tool_s1/messages",
                    headers=alice_headers,
                    json={"content": "GEN_REPORT:季度总结.md"},
                )
                self.assertEqual(gen_resp.status_code, 200)
                assistant_msg = gen_resp.json()["messages"][-1]
                self.assertEqual(assistant_msg["role"], "assistant")
                self.assertEqual(len(assistant_msg["attachments"]), 1)
                gen_att = assistant_msg["attachments"][0]
                self.assertEqual(gen_att["filename"], "季度总结.md")
                self.assertEqual(gen_att["kind"], "generated")

                # Alice 可预览与下载刚生成的附件，Bob 访问仍为 404
                gen_prev = client.get(f"/api/files/{gen_att['id']}/preview", headers=alice_headers)
                self.assertEqual(gen_prev.status_code, 200)
                self.assertIn("自动化分析报告", gen_prev.json()["text"])
                gen_dl = client.get(f"/api/files/{gen_att['id']}", headers=alice_headers)
                self.assertEqual(gen_dl.status_code, 200)
                self.assertIn("核心结论：测试通过", gen_dl.content.decode("utf-8"))
                self.assertEqual(client.get(f"/api/files/{gen_att['id']}", headers=bob_headers).status_code, 404)

                # 4. /btw 侧边追问：允许 read_uploaded_file，但物理禁用 save_download_file
                model.captured_contexts.clear()
                side_resp = client.post(
                    "/api/side-chat/stream",
                    headers=alice_headers,
                    json={
                        "question": f"READ_PAGE:{alice_fid}:600:80",
                        "quote": "[来自 long.txt]\n某段引用",
                        "session_id": "a_tool_s1",
                        "file_ids": [alice_fid],
                    },
                )
                self.assertEqual(side_resp.status_code, 200)
                self.assertIn("SECOND_PAGE_SECRET_MARKER", side_resp.text)
                side_tool_names = [t.name for t in model.captured_contexts[0].tools]
                self.assertIn("read_uploaded_file", side_tool_names)
                self.assertNotIn("save_download_file", side_tool_names)


if __name__ == "__main__":
    unittest.main()
