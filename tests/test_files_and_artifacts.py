"""WorkBuddy 风格产物卡片、文件变更 Diff、多视图预览与多用户隔离单元测试（全离线 Mock）。"""

from __future__ import annotations

import asyncio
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
from app.adapters.tools import ReadUploadedFileTool, SaveArtifactFileTool
from app.adapters.web.server import create_app
from app.application import AgentService, AuthService
from app.domain import AgentContext, ModelResponse, Role, ToolCall

TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)


class _ArtifactScriptedModel:
    """按命令脚本触发 save_artifact_file / read_uploaded_file 并记录 AgentContext 的离线模型。"""

    def __init__(self) -> None:
        self.captured_contexts: list[AgentContext] = []

    async def generate(self, context: AgentContext) -> ModelResponse:
        self.captured_contexts.append(context.model_copy(deep=True))
        last_msg = context.messages[-1]
        if last_msg.role == Role.TOOL:
            return ModelResponse(content=f"执行结果：{last_msg.content}", model_name="mock/artifacts")

        last_user = next((m.content for m in reversed(context.messages) if m.role == Role.USER), "")
        first_line = last_user.splitlines()[0].strip() if last_user else ""

        if first_line == "CREATE_V1":
            return ModelResponse(
                content="首次生成架构文档",
                tool_calls=[
                    ToolCall(
                        id="tc_art_v1",
                        name="save_artifact_file",
                        arguments={
                            "filename": "design_spec.md",
                            "content": "# 设计文档\n版本：1.0\n模块：存储层\n结论：草案",
                            "mime_type": "text/markdown",
                        },
                    )
                ],
                model_name="mock/artifacts",
            )

        if first_line == "UPDATE_V2":
            return ModelResponse(
                content="更新架构文档至 v2",
                tool_calls=[
                    ToolCall(
                        id="tc_art_v2",
                        name="save_artifact_file",
                        arguments={
                            "filename": "design_spec.md",
                            "content": "# 设计文档\n版本：2.0\n模块：存储层\n新增：Diff 视图\n结论：定稿",
                            "mime_type": "text/markdown",
                        },
                    )
                ],
                model_name="mock/artifacts",
            )

        if first_line.startswith("READ_FILE:"):
            parts = first_line.split(":")
            fid = parts[1].strip()
            offset = int(parts[2]) if len(parts) > 2 else 0
            limit = int(parts[3]) if len(parts) > 3 else 4000
            return ModelResponse(
                content="分页读取文件",
                tool_calls=[
                    ToolCall(
                        id="tc_read",
                        name="read_uploaded_file",
                        arguments={"file_id": fid, "offset": offset, "limit": limit},
                    )
                ],
                model_name="mock/artifacts",
            )

        return ModelResponse(content=f"已收到：{first_line}", model_name="mock/artifacts")

    async def generate_stream(self, context: AgentContext, *, on_delta: Any = None) -> ModelResponse:
        resp = await self.generate(context)
        if on_delta is not None and resp.content and not resp.tool_calls:
            await on_delta(resp.content)
        return resp


def _build_auth() -> tuple[AuthService, InMemoryEmailSender]:
    store = InMemoryAuthStore()
    emailer = InMemoryEmailSender()
    return (
        AuthService(
            auth_store=store,
            email_sender=emailer,
            jwt_secret="artifacts-test-jwt-secret-0123456789abcdef",
            access_token_expire_minutes=60,
            code_expire_minutes=10,
            code_cooldown_seconds=1,
        ),
        emailer,
    )


def _register(client: TestClient, emailer: InMemoryEmailSender, *, username: str, email: str) -> dict[str, Any]:
    assert client.post("/api/auth/send-code", json={"email": email, "purpose": "register"}).status_code == 200
    resp = client.post(
        "/api/auth/register",
        json={
            "username": username,
            "email": email,
            "password": "StrongPassword123!",
            "code": emailer.sent[-1].code,
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


class TestFilesAndArtifacts(unittest.TestCase):
    def test_1_upload_isolation_chinese_rfc5987_and_xss_attachment(self) -> None:
        """验证多用户文件隔离（越权 404）、中文文件名 RFC 5987 下载头及 .html/.svg 防 XSS 强制 attachment。"""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            storage = LocalFileStorage(base_dir=base, user_id="default")
            service = AgentService(
                model_client=_ArtifactScriptedModel(),
                session_store=JsonFileSessionStore(base_dir=base, user_id="default"),
                file_storage=storage,
                tool_reviewer=PolicyToolReviewer(),
                user_id="default",
            )
            auth_svc, emailer = _build_auth()
            app = create_app(
                service,
                model_label="mock/artifacts",
                auth_service=auth_svc,
                auth_required=True,
                enable_mcp_server=False,
            )

            with TestClient(app) as client:
                alice = _register(client, emailer, username="alice_art", email="alice_art@example.com")
                bob = _register(client, emailer, username="bob_art", email="bob_art@example.com")
                ah = {"Authorization": f"Bearer {alice['access_token']}"}
                bh = {"Authorization": f"Bearer {bob['access_token']}"}

                cn_name = "需求评审_最终版.md"
                up = client.post(
                    "/api/files",
                    headers=ah,
                    files={"file": (cn_name, "# 评审结论\n通过".encode("utf-8"), "text/markdown")},
                )
                self.assertEqual(up.status_code, 201)
                fid = up.json()["id"]

                # Bob 越权访问一律 404
                self.assertEqual(client.get(f"/api/files/{fid}", headers=bh).status_code, 404)
                self.assertEqual(client.get(f"/api/files/{fid}/preview", headers=bh).status_code, 404)
                self.assertEqual(client.delete(f"/api/files/{fid}", headers=bh).status_code, 404)

                # RFC 5987 中文下载头 + nosniff
                dl = client.get(f"/api/files/{fid}", headers=ah)
                self.assertEqual(dl.status_code, 200)
                self.assertEqual(dl.headers.get("x-content-type-options"), "nosniff")
                cd = dl.headers.get("content-disposition", "")
                self.assertTrue(cd.startswith("attachment;"))
                self.assertIn(f"filename*=UTF-8''{quote(cn_name, safe='')}", cd)

                # .html / .svg 强制 attachment 防 XSS
                for fname, payload, mime in (
                    ("xss.html", b"<script>alert(1)</script>", "text/html"),
                    ("xss.svg", b"<svg onload='alert(1)'></svg>", "image/svg+xml"),
                ):
                    xss_id = client.post("/api/files", headers=ah, files={"file": (fname, payload, mime)}).json()["id"]
                    r = client.get(f"/api/files/{xss_id}?inline=1", headers=ah)
                    self.assertEqual(r.status_code, 200)
                    self.assertTrue(r.headers.get("content-disposition", "").startswith("attachment;"))
                    self.assertEqual(r.headers.get("content-type"), "application/octet-stream")

    def test_2_preview_csv_code_text_and_image(self) -> None:
        """验证 CSV 表格、代码（kind=code + language）、文档与图片的 /preview 接口结构。"""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            storage = LocalFileStorage(base_dir=base, user_id="default")
            service = AgentService(
                model_client=_ArtifactScriptedModel(),
                session_store=JsonFileSessionStore(base_dir=base, user_id="default"),
                file_storage=storage,
                tool_reviewer=PolicyToolReviewer(),
                user_id="default",
            )
            app = create_app(service, model_label="mock/artifacts", enable_mcp_server=False)

            with TestClient(app) as client:
                csv_id = client.post(
                    "/api/files",
                    files={"file": ("metrics.csv", "指标,数值\nQPS,1200\n延迟ms,18\n".encode("utf-8"), "text/csv")},
                ).json()["id"]
                csv_prev = client.get(f"/api/files/{csv_id}/preview").json()
                self.assertEqual(csv_prev["preview_type"], "table")
                self.assertEqual(csv_prev["columns"], ["指标", "数值"])
                self.assertEqual(csv_prev["rows"], [["QPS", "1200"], ["延迟ms", "18"]])

                py_up = client.post(
                    "/api/files",
                    files={"file": ("worker.py", b"def run():\n    return 42\n", "text/x-python")},
                ).json()
                self.assertEqual(py_up["kind"], "code")
                py_prev = client.get(f"/api/files/{py_up['id']}/preview").json()
                self.assertEqual(py_prev["preview_type"], "text")
                self.assertEqual(py_prev["language"], "python")
                self.assertIn("def run():", py_prev["text"])

                img_id = client.post("/api/files", files={"file": ("ui.png", TINY_PNG, "image/png")}).json()["id"]
                img_prev = client.get(f"/api/files/{img_id}/preview").json()
                self.assertEqual(img_prev["preview_type"], "image")
                self.assertEqual(img_prev["inline_url"], f"/api/files/{img_id}?inline=1")

    def test_3_save_artifact_file_versioning_difflib_and_artifacts_endpoint(self) -> None:
        """验证 save_artifact_file 首次创建(+N -0)、二次同名更新自动生成 difflib Diff 及 /artifacts 汇总与防越权。"""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            model = _ArtifactScriptedModel()
            storage = LocalFileStorage(base_dir=base, user_id="default")
            service = AgentService(
                model_client=model,
                session_store=JsonFileSessionStore(base_dir=base, user_id="default"),
                file_storage=storage,
                tools=[
                    ReadUploadedFileTool(storage, user_id="default"),
                    SaveArtifactFileTool(storage, user_id="default"),
                ],
                tool_reviewer=PolicyToolReviewer(),
                user_id="default",
            )
            auth_svc, emailer = _build_auth()
            app = create_app(
                service,
                model_label="mock/artifacts",
                auth_service=auth_svc,
                auth_required=True,
                enable_mcp_server=False,
            )

            with TestClient(app) as client:
                alice = _register(client, emailer, username="alice_diff", email="alice_diff@example.com")
                bob = _register(client, emailer, username="bob_diff", email="bob_diff@example.com")
                ah = {"Authorization": f"Bearer {alice['access_token']}"}
                bh = {"Authorization": f"Bearer {bob['access_token']}"}

                # 第 1 轮：创建 design_spec.md (v1, +4 -0)
                r1 = client.post("/api/sessions/sess_diff/messages", headers=ah, json={"content": "CREATE_V1"})
                self.assertEqual(r1.status_code, 200)
                s1 = r1.json()
                self.assertEqual(s1["artifact_count"], 1)
                self.assertEqual(s1["change_count"], 1)
                v1_att = s1["messages"][-1]["attachments"][0]
                self.assertEqual(v1_att["filename"], "design_spec.md")
                self.assertEqual(v1_att["version"], 1)

                # 第 2 轮：更新同名 design_spec.md (v2, 改 2 行 + 新增 1 行 => +3 -2)
                r2 = client.post("/api/sessions/sess_diff/messages", headers=ah, json={"content": "UPDATE_V2"})
                self.assertEqual(r2.status_code, 200)
                s2 = r2.json()
                self.assertEqual(s2["artifact_count"], 2)
                self.assertEqual(s2["change_count"], 2)
                v2_att = s2["messages"][-1]["attachments"][0]
                self.assertEqual(v2_att["version"], 2)

                # 校验 GET /api/sessions/sess_diff/artifacts 汇总与 difflib Diff
                art_resp = client.get("/api/sessions/sess_diff/artifacts", headers=ah)
                self.assertEqual(art_resp.status_code, 200)
                data = art_resp.json()
                self.assertEqual(data["artifact_count"], 2)
                self.assertEqual(data["change_count"], 2)

                c1, c2 = data["changes"][0], data["changes"][1]
                self.assertEqual(c1["action"], "created")
                self.assertEqual(c1["added_lines"], 4)
                self.assertEqual(c1["removed_lines"], 0)

                self.assertEqual(c2["action"], "updated")
                self.assertEqual(c2["added_lines"], 3)
                self.assertEqual(c2["removed_lines"], 2)
                self.assertIn("-版本：1.0", c2["diff_text"])
                self.assertIn("+版本：2.0", c2["diff_text"])
                self.assertIn("+新增：Diff 视图", c2["diff_text"])

                self.assertEqual(data["total_added"], 7)
                self.assertEqual(data["total_removed"], 2)

                # Bob 访问 Alice 会话的 /artifacts 返回 404
                self.assertEqual(client.get("/api/sessions/sess_diff/artifacts", headers=bh).status_code, 404)

    def test_4_context_folding_read_tool_and_side_chat_isolation(self) -> None:
        """验证图片/短文/长文模型分流与历史折叠、read_uploaded_file 分页及 /btw 禁用 save_artifact_file。"""

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                storage = InMemoryFileStorage(user_id="default")
                model = _ArtifactScriptedModel()
                service = AgentService(
                    model_client=model,
                    session_store=JsonFileSessionStore(base_dir=base, user_id="default"),
                    side_chat_store=JsonFileSideChatStore(base_dir=base, user_id="default"),
                    file_storage=storage,
                    tools=[
                        ReadUploadedFileTool(storage, user_id="default"),
                        SaveArtifactFileTool(storage, user_id="default"),
                    ],
                    tool_reviewer=PolicyToolReviewer(),
                    user_id="default",
                )

                short_att = await storage.save_bytes(
                    user_id="default",
                    filename="brief.txt",
                    content="SHORT_BODY_MARKER_99".encode("utf-8"),
                    mime_type="text/plain",
                )
                long_att = await storage.save_bytes(
                    user_id="default",
                    filename="big.txt",
                    content=(("X" * 600) + "DEEP_TAIL_MARKER_88" + ("Y" * 4500)).encode("utf-8"),
                    mime_type="text/plain",
                )
                img_att = await storage.save_bytes(
                    user_id="default",
                    filename="snap.png",
                    content=TINY_PNG,
                    mime_type="image/png",
                )

                # 第 1 轮：短文全文、大文件前 600 字预览、图片 base64
                await service.run_turn(
                    "查看附件",
                    session_id="s_ctx",
                    file_ids=[short_att.id, long_att.id, img_att.id],
                )
                ctx1 = model.captured_contexts[-1]
                u1 = ctx1.messages[-1]
                self.assertIn("SHORT_BODY_MARKER_99", u1.content)
                self.assertNotIn("DEEP_TAIL_MARKER_88", u1.content)
                payload1 = await OpenAIModelClient.serialize_messages_with_files(ctx1, storage)
                self.assertIsInstance([m for m in payload1 if m["role"] == "user"][-1]["content"], list)

                # 第 2、3 轮：历史非图片和超 2 轮图片自动折叠
                await service.run_turn("第二轮", session_id="s_ctx")
                await service.run_turn("第三轮", session_id="s_ctx")
                ctx3 = model.captured_contexts[-1]
                first_u = [m for m in ctx3.messages if m.role == Role.USER][0]
                self.assertNotIn("SHORT_BODY_MARKER_99", first_u.content)
                self.assertIn(f"[历史图片附件: snap.png (file_id={img_att.id})]", first_u.content)
                payload3 = await OpenAIModelClient.serialize_messages_with_files(ctx3, storage)
                self.assertIsInstance([m for m in payload3 if m["role"] == "user"][0]["content"], str)

                # /btw 侧边追问：可用 read_uploaded_file 分页读取大文件尾部，且物理禁用 save_artifact_file
                model.captured_contexts.clear()
                side_res = await service.run_side_turn(
                    f"READ_FILE:{long_att.id}:600:120",
                    parent_session_id="s_ctx",
                    quote="[来自 big.txt]\n某段内容",
                    file_ids=[long_att.id],
                )
                self.assertIn("DEEP_TAIL_MARKER_88", side_res.reply)
                side_tools = [t.name for t in model.captured_contexts[0].tools]
                self.assertIn("read_uploaded_file", side_tools)
                self.assertNotIn("save_artifact_file", side_tools)

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
