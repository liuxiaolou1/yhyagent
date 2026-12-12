"""用户认证（邮箱验证码注册、用户名密码登录、忘记密码、JWT 吊销）与全量路由鉴权单元测试。

完全离线运行（使用 InMemoryAuthStore + InMemoryEmailSender），不依赖本机 PostgreSQL 或外网 SMTP。
"""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from app.adapters.auth import (
    POSTGRES_AUTH_DDL,
    InMemoryAuthStore,
    InMemoryEmailSender,
    PostgresAuthStore,
    build_verification_email_message,
)
from app.adapters.web.rate_limit import SlidingWindowRateLimiter
from app.adapters.web.server import create_app
from app.application import AuthService, hash_password, verify_password
from app.bootstrap import build_agent_service
from app.config import AuthSettings, Settings
from app.domain import InviteCode, UserAccount, VerificationPurpose


class TestAuthAndAuthorization(unittest.TestCase):
    def _build_app(
        self,
        tmp_dir: str,
        *,
        auth_required: bool = True,
        cooldown: int = 60,
        mcp_token: str = "",
    ) -> tuple[TestClient, InMemoryAuthStore, InMemoryEmailSender]:
        settings = Settings()
        service, model_label = build_agent_service(
            settings,
            offline=True,
            storage="file",
            user_id="auth_test",
            data_dir=Path(tmp_dir),
        )
        store = InMemoryAuthStore()
        emailer = InMemoryEmailSender()
        auth_service = AuthService(
            auth_store=store,
            email_sender=emailer,
            jwt_secret="unit-test-super-secret-jwt-key-32bytes",
            access_token_expire_minutes=60,
            code_expire_minutes=10,
            code_cooldown_seconds=cooldown,
        )
        app = create_app(
            service,
            model_label,
            auth_service=auth_service,
            auth_required=auth_required,
            mcp_auth_token=mcp_token,
            offline=True,
        )
        return TestClient(app), store, emailer

    def test_1_email_only_register_login_forgot_reset_and_token_revocation(self) -> None:
        """验证：拒绝手机号、邮箱验证码注册、用户名密码登录、忘记密码重置及旧 JWT 立即吊销。"""
        with tempfile.TemporaryDirectory() as tmp_dir:
            client, store, emailer = self._build_app(tmp_dir, auth_required=True, cooldown=60)
            with client:
                # 1. 显式拒绝手机号注册
                phone_resp = client.post(
                    "/api/auth/send-code",
                    json={"email": "13800138000", "purpose": "register"},
                )
                self.assertEqual(phone_resp.status_code, 400)
                self.assertIn("暂不支持手机号注册", phone_resp.json()["error"])

                # 2. 发送邮箱注册验证码 & 60s 冷却防刷
                code_resp = client.post(
                    "/api/auth/send-code",
                    json={"email": "Alice@Example.com", "purpose": "register"},
                )
                self.assertEqual(code_resp.status_code, 200)
                self.assertEqual(len(emailer.sent), 1)
                self.assertEqual(emailer.sent[0].to_email, "alice@example.com")
                self.assertEqual(emailer.sent[0].purpose, VerificationPurpose.REGISTER)
                reg_code = emailer.sent[0].code
                self.assertEqual(len(reg_code), 6)

                cooldown_resp = client.post(
                    "/api/auth/send-code",
                    json={"email": "alice@example.com", "purpose": "register"},
                )
                self.assertEqual(cooldown_resp.status_code, 429)

                # 3. 错误验证码注册失败，正确验证码注册成功并签发 JWT
                bad_reg = client.post(
                    "/api/auth/register",
                    json={
                        "username": "alice_01",
                        "email": "alice@example.com",
                        "password": "OldPassword123!",
                        "code": "000000" if reg_code != "000000" else "999999",
                    },
                )
                self.assertEqual(bad_reg.status_code, 400)

                ok_reg = client.post(
                    "/api/auth/register",
                    json={
                        "username": "alice_01",
                        "email": "alice@example.com",
                        "password": "OldPassword123!",
                        "code": reg_code,
                    },
                )
                self.assertEqual(ok_reg.status_code, 201)
                reg_data = ok_reg.json()
                token1 = reg_data["access_token"]
                self.assertTrue(token1)
                self.assertEqual(reg_data["user"]["username"], "alice_01")
                self.assertNotIn("password_hash", reg_data["user"])

                # 确认密码以 scrypt 哈希落盘而非明文
                stored_user = store._users_by_id[reg_data["user"]["id"]]
                self.assertTrue(stored_user.password_hash.startswith("scrypt$"))
                self.assertNotIn("OldPassword123!", stored_user.password_hash)
                self.assertTrue(verify_password("OldPassword123!", stored_user.password_hash))

                # 4. 用户名 + 密码登录
                bad_login = client.post(
                    "/api/auth/login",
                    json={"username": "alice_01", "password": "WrongPassword999"},
                )
                self.assertEqual(bad_login.status_code, 401)

                ok_login = client.post(
                    "/api/auth/login",
                    json={"username": "alice_01", "password": "OldPassword123!"},
                )
                self.assertEqual(ok_login.status_code, 200)
                token2 = ok_login.json()["access_token"]

                me_resp = client.get("/api/auth/me", headers={"Authorization": f"Bearer {token2}"})
                self.assertEqual(me_resp.status_code, 200)
                self.assertEqual(me_resp.json()["email"], "alice@example.com")

                # 5. 忘记密码：未注册邮箱不发真实邮件但返回统一提示；已注册邮箱发送重置码
                ghost_resp = client.post("/api/auth/forgot-password", json={"email": "nobody@example.com"})
                self.assertEqual(ghost_resp.status_code, 200)
                self.assertEqual(len(emailer.sent), 1)

                forgot_resp = client.post("/api/auth/forgot-password", json={"email": "alice@example.com"})
                self.assertEqual(forgot_resp.status_code, 200)
                self.assertEqual(len(emailer.sent), 2)
                self.assertEqual(emailer.sent[1].purpose, VerificationPurpose.RESET_PASSWORD)
                reset_code = emailer.sent[1].code

                reset_resp = client.post(
                    "/api/auth/reset-password",
                    json={
                        "email": "alice@example.com",
                        "code": reset_code,
                        "new_password": "NewPassword456!",
                    },
                )
                self.assertEqual(reset_resp.status_code, 200)
                self.assertTrue(reset_resp.json()["reset"])

                # 6. 重置密码后：旧 JWT 立即失效（token_version 已递增），旧密码不可登，新密码可登
                revoked_me = client.get("/api/auth/me", headers={"Authorization": f"Bearer {token2}"})
                self.assertEqual(revoked_me.status_code, 401)
                self.assertEqual(revoked_me.json()["code"], "TOKEN_REVOKED")

                old_pw_login = client.post(
                    "/api/auth/login",
                    json={"username": "alice_01", "password": "OldPassword123!"},
                )
                self.assertEqual(old_pw_login.status_code, 401)

                new_pw_login = client.post(
                    "/api/auth/login",
                    json={"username": "alice_01", "password": "NewPassword456!"},
                )
                self.assertEqual(new_pw_login.status_code, 200)
                token3 = new_pw_login.json()["access_token"]

                # 7. 修改密码与退出登录均吊销旧令牌
                ch_resp = client.post(
                    "/api/auth/change-password",
                    headers={"Authorization": f"Bearer {token3}"},
                    json={"old_password": "NewPassword456!", "new_password": "FinalPassword789!"},
                )
                self.assertEqual(ch_resp.status_code, 200)
                token4 = ch_resp.json()["access_token"]
                self.assertEqual(
                    client.get("/api/auth/me", headers={"Authorization": f"Bearer {token3}"}).status_code,
                    401,
                )

                logout_resp = client.post("/api/auth/logout", headers={"Authorization": f"Bearer {token4}"})
                self.assertEqual(logout_resp.status_code, 200)
                self.assertEqual(
                    client.get("/api/auth/me", headers={"Authorization": f"Bearer {token4}"}).status_code,
                    401,
                )

    def test_2_full_route_authorization_matrix_and_mcp_jwt(self) -> None:
        """验证 AUTH_ENABLED=true 时所有敏感业务端点与 /mcp 均受 JWT 鉴权保护。"""
        with tempfile.TemporaryDirectory() as tmp_dir:
            client, _store, emailer = self._build_app(tmp_dir, auth_required=True, cooldown=0)
            with client:
                # 公开接口无需 JWT
                self.assertEqual(client.get("/api/health").status_code, 200)
                self.assertEqual(client.get("/api/auth/config").status_code, 200)
                self.assertTrue(client.get("/api/auth/config").json()["auth_required"])
                self.assertEqual(client.get("/api/status").status_code, 200)

                # 未登录访问全部敏感业务接口 -> 全部 401
                protected_calls = [
                    ("GET", "/api/sessions", None),
                    ("POST", "/api/sessions/s1/messages", {"content": "hello"}),
                    ("POST", "/api/side-chat/stream", {"question": "hi"}),
                    ("GET", "/api/memories", None),
                    ("POST", "/api/memories", {"content": "secret", "scope": "daily"}),
                    ("GET", "/api/v1/models", None),
                    ("GET", "/api/v1/usage", None),
                    ("GET", "/api/customizations/usage", None),
                    ("GET", "/api/mcp/servers", None),
                    ("POST", "/api/mcp/reload", None),
                    ("GET", "/api/auth/me", None),
                ]
                for method, path, body in protected_calls:
                    resp = client.request(method, path, json=body)
                    self.assertEqual(resp.status_code, 401, f"{method} {path} 应返回 401，实际 {resp.status_code}")

                # 未登录访问 /mcp 也返回 401
                mcp_headers = {
                    "Content-Type": "application/json",
                    "Accept": "application/json, text/event-stream",
                }
                unauth_mcp = client.post(
                    "/mcp",
                    headers=mcp_headers,
                    json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                )
                self.assertEqual(unauth_mcp.status_code, 401)

                # 注册获取 JWT 后，所有业务接口与 /mcp 均正常放行
                client.post("/api/auth/send-code", json={"email": "bob@example.com", "purpose": "register"})
                reg_resp = client.post(
                    "/api/auth/register",
                    json={
                        "username": "bob_dev",
                        "email": "bob@example.com",
                        "password": "StrongPassword88!",
                        "code": emailer.sent[-1].code,
                    },
                )
                self.assertEqual(reg_resp.status_code, 201)
                jwt_token = reg_resp.json()["access_token"]
                auth_headers = {"Authorization": f"Bearer {jwt_token}"}

                self.assertEqual(client.get("/api/sessions", headers=auth_headers).status_code, 200)
                self.assertEqual(client.get("/api/memories", headers=auth_headers).status_code, 200)
                self.assertEqual(client.get("/api/v1/models", headers=auth_headers).status_code, 200)
                self.assertEqual(client.get("/api/customizations/usage", headers=auth_headers).status_code, 200)
                # 未加入 ADMIN_EMAILS 的普通用户访问管理员专属接口返回 403
                self.assertEqual(client.get("/api/mcp/servers", headers=auth_headers).status_code, 403)
                self.assertEqual(client.get("/api/v1/usage", headers=auth_headers).status_code, 403)
                self.assertEqual(
                    client.get("/api/status", headers=auth_headers).json()["current_user"]["username"],
                    "bob_dev",
                )

                # 携带用户 JWT 访问 /mcp 也可成功 initialize
                auth_mcp = client.post(
                    "/mcp",
                    headers={**mcp_headers, **auth_headers},
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {
                            "protocolVersion": "2025-03-26",
                            "capabilities": {},
                            "clientInfo": {"name": "muse", "version": "1.0"},
                        },
                    },
                )
                self.assertEqual(auth_mcp.status_code, 200)

    def test_3_email_template_postgres_ddl_and_masked_summary(self) -> None:
        """验证 Gmail 邮件模板、PostgreSQL DSN/DDL 定义与配置脱敏不泄露密码。"""
        msg = build_verification_email_message(
            from_email="yhy20050216@gmail.com",
            from_name="MyAgent",
            to_email="user@example.com",
            code="123456",
            purpose=VerificationPurpose.RESET_PASSWORD,
            expires_minutes=10,
        )
        self.assertEqual(msg["To"], "user@example.com")
        plain_body = msg.get_payload(0).get_payload(decode=True).decode("utf-8")
        html_body = msg.get_payload(1).get_payload(decode=True).decode("utf-8")
        self.assertIn("123456", plain_body)
        self.assertIn("123456", html_body)

        pg_store = PostgresAuthStore("postgresql+psycopg://postgres:secret@127.0.0.1:5432/myagent")
        self.assertEqual(pg_store.dsn, "postgresql://postgres:secret@127.0.0.1:5432/myagent")
        ddl_text = "\n".join(POSTGRES_AUTH_DDL)
        self.assertIn("myagent_users", ddl_text)
        self.assertIn("myagent_email_codes", ddl_text)
        self.assertIn("myagent_invite_codes", ddl_text)
        self.assertIn("invite_code_used", ddl_text)
        self.assertTrue(AuthSettings().invite_code_required)

        secret_jwt = "do-not-leak-jwt-secret"
        secret_gmail = "do-not-leak-gmail-app-pass"
        secret_pg = "postgresql://postgres:do-not-leak-pg@db.local:5432/myagent"
        settings = Settings(
            auth=AuthSettings(
                enabled=True,
                postgres_url=secret_pg,
                jwt_secret=secret_jwt,
                smtp_user="yhy20050216@gmail.com",
                smtp_password=secret_gmail,
            )
        )
        summary_str = str(settings.masked_summary())
        self.assertNotIn(secret_jwt, summary_str)
        self.assertNotIn(secret_gmail, summary_str)
        self.assertNotIn("do-not-leak-pg", summary_str)
        self.assertIn("yhy20050216@gmail.com", summary_str)

        # 确认 scrypt 哈希随机盐（同密码两次哈希结果不同但均可验证）
        h1 = hash_password("SamePass123!")
        h2 = hash_password("SamePass123!")
        self.assertNotEqual(h1, h2)
        self.assertTrue(verify_password("SamePass123!", h1))
        self.assertTrue(verify_password("SamePass123!", h2))

    def test_4_public_docs_toggle_and_auth_ip_rate_limiting(self) -> None:
        """验证 docs_enabled=False 时隐藏 Swagger/OpenAPI，且认证接口按真实客户端 IP 滑动窗口限流。"""
        with tempfile.TemporaryDirectory() as tmp_dir:
            settings = Settings()
            service, model_label = build_agent_service(
                settings,
                offline=True,
                storage="file",
                user_id="sec_test",
                data_dir=Path(tmp_dir),
            )
            store = InMemoryAuthStore()
            emailer = InMemoryEmailSender()
            auth_service = AuthService(
                auth_store=store,
                email_sender=emailer,
                jwt_secret="unit-test-super-secret-jwt-key-32bytes",
                access_token_expire_minutes=60,
                code_expire_minutes=10,
                code_cooldown_seconds=0,
            )
            limiter = SlidingWindowRateLimiter(window_seconds=60, bucket_limits={"code": 2, "submit": 3})
            app = create_app(
                service,
                model_label,
                auth_service=auth_service,
                auth_required=True,
                offline=True,
                docs_enabled=False,
                auth_rate_limiter=limiter,
            )
            with TestClient(app) as client:
                # 1. docs_enabled=False 时 /docs /redoc /openapi.json 全部返回 404
                for doc_path in ("/docs", "/redoc", "/openapi.json"):
                    resp = client.get(doc_path)
                    self.assertEqual(resp.status_code, 404, f"{doc_path} 应被隐藏为 404")

                # 2. 同一公网 IP（经 Cloudflare CF-Connecting-IP）发验证码超 2 次触发 429 + Retry-After
                ip_a = {"CF-Connecting-IP": "203.0.113.10"}
                ip_b = {"CF-Connecting-IP": "203.0.113.20"}
                for idx in range(2):
                    r = client.post(
                        "/api/auth/send-code",
                        json={"email": f"u{idx}@example.com", "purpose": "register"},
                        headers=ip_a,
                    )
                    self.assertEqual(r.status_code, 200)

                blocked = client.post(
                    "/api/auth/send-code",
                    json={"email": "u2@example.com", "purpose": "register"},
                    headers=ip_a,
                )
                self.assertEqual(blocked.status_code, 429)
                self.assertEqual(blocked.json()["code"], "RATE_LIMITED")
                self.assertTrue(int(blocked.headers.get("Retry-After", "0")) >= 1)

                # 不同公网 IP 互不影响
                other_ip_resp = client.post(
                    "/api/auth/send-code",
                    json={"email": "other@example.com", "purpose": "register"},
                    headers=ip_b,
                )
                self.assertEqual(other_ip_resp.status_code, 200)

                # 3. 登录/注册提交桶（submit）超 3 次触发 429
                for _ in range(3):
                    r = client.post(
                        "/api/auth/login",
                        json={"username": "nobody", "password": "wrong"},
                        headers=ip_a,
                    )
                    self.assertEqual(r.status_code, 401)
                blocked_login = client.post(
                    "/api/auth/login",
                    json={"username": "nobody", "password": "wrong"},
                    headers=ip_a,
                )
                self.assertEqual(blocked_login.status_code, 429)
                self.assertEqual(blocked_login.json()["code"], "RATE_LIMITED")

    def test_5_invite_code_registration_admin_management_and_existing_users(self) -> None:
        """验证邀请码注册：老用户不受影响、无码拦截发信/注册、管理员生成/列表/停用、单次/多次/过期校验。"""
        with tempfile.TemporaryDirectory() as tmp_dir:
            settings = Settings()
            service, model_label = build_agent_service(
                settings,
                offline=True,
                storage="file",
                user_id="invite_test",
                data_dir=Path(tmp_dir),
            )
            store = InMemoryAuthStore()
            emailer = InMemoryEmailSender()
            # 预先写入两位已注册老用户（管理员与普通老用户，invite_code_used=None）
            asyncio.run(
                store.create_user(
                    UserAccount(
                        username="legacy_admin",
                        email="admin@example.com",
                        password_hash=hash_password("AdminPass123!"),
                    )
                )
            )
            asyncio.run(
                store.create_user(
                    UserAccount(
                        username="legacy_member",
                        email="legacy@example.com",
                        password_hash=hash_password("LegacyPass123!"),
                    )
                )
            )

            auth_service = AuthService(
                auth_store=store,
                email_sender=emailer,
                jwt_secret="unit-test-invite-code-secret-key-32bytes",
                access_token_expire_minutes=60,
                code_expire_minutes=10,
                code_cooldown_seconds=0,
                invite_code_required=True,
            )
            app = create_app(
                service,
                model_label,
                auth_service=auth_service,
                auth_required=True,
                admin_emails=["admin@example.com"],
                offline=True,
                auth_rate_limiter=SlidingWindowRateLimiter(
                    window_seconds=60,
                    bucket_limits={"code": 50, "submit": 50},
                ),
            )
            with TestClient(app) as client:
                # 1. 配置与状态接口均正确返回 invite_code_required=True
                self.assertTrue(client.get("/api/auth/config").json()["invite_code_required"])
                self.assertTrue(client.get("/api/status").json()["invite_code_required"])

                # 2. 老用户登录与忘记密码完全不受邀请码影响
                admin_login = client.post(
                    "/api/auth/login",
                    json={"username": "legacy_admin", "password": "AdminPass123!"},
                )
                self.assertEqual(admin_login.status_code, 200)
                admin_headers = {"Authorization": f"Bearer {admin_login.json()['access_token']}"}

                legacy_login = client.post(
                    "/api/auth/login",
                    json={"username": "legacy_member", "password": "LegacyPass123!"},
                )
                self.assertEqual(legacy_login.status_code, 200)
                member_headers = {"Authorization": f"Bearer {legacy_login.json()['access_token']}"}

                forgot_resp = client.post("/api/auth/forgot-password", json={"email": "legacy@example.com"})
                self.assertEqual(forgot_resp.status_code, 200)
                self.assertEqual(len(emailer.sent), 1)

                # 3. 普通用户无权访问邀请码管理端点（403）
                self.assertEqual(client.get("/api/auth/invite-codes", headers=member_headers).status_code, 403)
                self.assertEqual(
                    client.post("/api/auth/invite-codes", headers=member_headers, json={"max_uses": 1}).status_code,
                    403,
                )

                # 4. 新用户无邀请码或错误邀请码均在发送验证码阶段即被拦截（不消耗发信额度）
                no_inv = client.post(
                    "/api/auth/send-code",
                    json={"email": "new1@example.com", "purpose": "register"},
                )
                self.assertEqual(no_inv.status_code, 400)
                self.assertEqual(no_inv.json()["code"], "INVITE_CODE_REQUIRED")
                self.assertEqual(len(emailer.sent), 1)

                bad_inv = client.post(
                    "/api/auth/send-code",
                    json={"email": "new1@example.com", "purpose": "register", "invite_code": "MYA-NOPE-0000"},
                )
                self.assertEqual(bad_inv.status_code, 400)
                self.assertEqual(bad_inv.json()["code"], "INVALID_INVITE_CODE")
                self.assertEqual(len(emailer.sent), 1)

                # 5. 管理员生成单次邀请码、多次邀请码与可停用邀请码
                single_resp = client.post(
                    "/api/auth/invite-codes",
                    headers=admin_headers,
                    json={"max_uses": 1, "expires_in_days": 7, "note": "给新用户1"},
                )
                self.assertEqual(single_resp.status_code, 201)
                single_code = single_resp.json()["code"]
                self.assertTrue(single_code.startswith("MYA-"))
                self.assertEqual(single_resp.json()["status"], "active")
                self.assertEqual(single_resp.json()["remaining_uses"], 1)

                multi_resp = client.post(
                    "/api/auth/invite-codes",
                    headers=admin_headers,
                    json={"max_uses": 2, "code": "team_beta_01", "note": "小团队通用码"},
                )
                self.assertEqual(multi_resp.status_code, 201)
                multi_code = multi_resp.json()["code"]
                self.assertEqual(multi_code, "TEAM_BETA_01")

                revokable_resp = client.post(
                    "/api/auth/invite-codes",
                    headers=admin_headers,
                    json={"max_uses": 5, "note": "待停用"},
                )
                self.assertEqual(revokable_resp.status_code, 201)
                revokable_id = revokable_resp.json()["id"]
                revokable_code = revokable_resp.json()["code"]

                # 6. 使用单次邀请码发送验证码（小写也兼容），填错邀请码不误消耗邮箱验证码，改对后成功注册
                send_ok = client.post(
                    "/api/auth/send-code",
                    json={"email": "new1@example.com", "purpose": "register", "invite_code": single_code.lower()},
                )
                self.assertEqual(send_ok.status_code, 200)
                email_code_1 = emailer.sent[-1].code

                wrong_inv_reg = client.post(
                    "/api/auth/register",
                    json={
                        "username": "new_user_1",
                        "email": "new1@example.com",
                        "password": "NewUserPass123!",
                        "code": email_code_1,
                        "invite_code": "WRONG-CODE",
                    },
                )
                self.assertEqual(wrong_inv_reg.status_code, 400)
                self.assertEqual(wrong_inv_reg.json()["code"], "INVALID_INVITE_CODE")

                ok_reg_1 = client.post(
                    "/api/auth/register",
                    json={
                        "username": "new_user_1",
                        "email": "new1@example.com",
                        "password": "NewUserPass123!",
                        "code": email_code_1,
                        "invite_code": single_code.lower(),
                    },
                )
                self.assertEqual(ok_reg_1.status_code, 201)
                created_user_1 = store._users_by_id[ok_reg_1.json()["user"]["id"]]
                self.assertEqual(created_user_1.invite_code_used, single_code)

                # 单次邀请码用尽后无法再次使用
                exhausted_send = client.post(
                    "/api/auth/send-code",
                    json={"email": "new2@example.com", "purpose": "register", "invite_code": single_code},
                )
                self.assertEqual(exhausted_send.status_code, 400)
                self.assertEqual(exhausted_send.json()["code"], "INVITE_CODE_EXHAUSTED")

                # 7. 管理员列表可看到已用尽状态及最近使用者
                listed = client.get("/api/auth/invite-codes", headers=admin_headers).json()["items"]
                single_item = next(i for i in listed if i["code"] == single_code)
                self.assertEqual(single_item["status"], "exhausted")
                self.assertEqual(single_item["used_count"], 1)
                self.assertEqual(single_item["remaining_uses"], 0)
                self.assertEqual(single_item["last_used_by"], "new_user_1")

                # 8. 管理员停用邀请码后立即失效
                revoke_res = client.post(
                    f"/api/auth/invite-codes/{revokable_id}/revoke",
                    headers=admin_headers,
                )
                self.assertEqual(revoke_res.status_code, 200)
                self.assertEqual(revoke_res.json()["status"], "revoked")
                revoked_send = client.post(
                    "/api/auth/send-code",
                    json={"email": "new2@example.com", "purpose": "register", "invite_code": revokable_code},
                )
                self.assertEqual(revoked_send.status_code, 400)
                self.assertEqual(revoked_send.json()["code"], "INVITE_CODE_REVOKED")

                # 9. 已过期邀请码被拒绝
                asyncio.run(
                    store.create_invite_code(
                        InviteCode(
                            code="EXPIRED-2020",
                            max_uses=3,
                            expires_at=datetime.now(timezone.utc) - timedelta(minutes=5),
                            created_by="legacy_admin",
                        )
                    )
                )
                expired_send = client.post(
                    "/api/auth/send-code",
                    json={"email": "new2@example.com", "purpose": "register", "invite_code": "EXPIRED-2020"},
                )
                self.assertEqual(expired_send.status_code, 400)
                self.assertEqual(expired_send.json()["code"], "INVITE_CODE_EXPIRED")

                # 10. 多次邀请码（max_uses=2）可注册 2 次，第 3 次拒绝
                for idx in (2, 3):
                    r_send = client.post(
                        "/api/auth/send-code",
                        json={"email": f"team{idx}@example.com", "purpose": "register", "invite_code": multi_code},
                    )
                    self.assertEqual(r_send.status_code, 200)
                    r_reg = client.post(
                        "/api/auth/register",
                        json={
                            "username": f"team_user_{idx}",
                            "email": f"team{idx}@example.com",
                            "password": "TeamUserPass123!",
                            "code": emailer.sent[-1].code,
                            "invite_code": multi_code,
                        },
                    )
                    self.assertEqual(r_reg.status_code, 201)

                third_try = client.post(
                    "/api/auth/send-code",
                    json={"email": "team4@example.com", "purpose": "register", "invite_code": multi_code},
                )
                self.assertEqual(third_try.status_code, 400)
                self.assertEqual(third_try.json()["code"], "INVITE_CODE_EXHAUSTED")


if __name__ == "__main__":
    unittest.main()
