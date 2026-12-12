"""应用层认证与鉴权编排服务：AuthService。

核心职责：
1. 仅支持邮箱注册（显式拒绝手机号），发送 6 位加密随机验证码并落盘哈希（60s 防刷冷却、10 分钟有效、最多 5 次尝试、一次性消费）；
2. 用户名 + 密码登录（加盐 scrypt 密码哈希 + 常量时间比对），签发 PyJWT HS256 令牌（携带 sub / username / email / tv / jti / exp）；
3. 忘记密码 / 重置密码 / 修改密码 / 退出登录：全部通过递增 `token_version` 立即吊销历史 JWT；
4. JWT 校验：验签 + 过期检查 + 核对账号启用状态与最新 `token_version`。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import secrets
import uuid
from datetime import datetime, timedelta, timezone

import jwt

from app.domain import (
    AuthTokenPair,
    EmailVerificationCode,
    InviteCode,
    PublicUser,
    UserAccount,
    VerificationPurpose,
    validate_email,
    validate_invite_code,
    validate_password,
    validate_username,
)

from .ports import AuthStore, EmailSender

logger = logging.getLogger(__name__)

SCRYPT_N = 16384
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_DKLEN = 32
INVITE_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


class AuthError(Exception):
    """认证/鉴权业务异常，映射到明确的 HTTP 状态码与错误码。"""

    def __init__(self, status_code: int, message: str, *, code: str = "AUTH_ERROR") -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.code = code


def hash_password(password: str) -> str:
    """使用标准库 memory-hard `scrypt` 生成带随机盐的密码哈希。"""
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=SCRYPT_DKLEN,
    )
    salt_b64 = base64.urlsafe_b64encode(salt).decode("ascii")
    digest_b64 = base64.urlsafe_b64encode(digest).decode("ascii")
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${salt_b64}${digest_b64}"


def verify_password(password: str, stored_hash: str) -> bool:
    """常量时间校验明文密码与已存储的 scrypt 摘要。"""
    try:
        parts = stored_hash.split("$")
        if len(parts) != 6 or parts[0] != "scrypt":
            return False
        n = int(parts[1])
        r = int(parts[2])
        p = int(parts[3])
        salt = base64.urlsafe_b64decode(parts[4].encode("ascii"))
        expected = base64.urlsafe_b64decode(parts[5].encode("ascii"))
        actual = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=n,
            r=r,
            p=p,
            dklen=len(expected),
        )
        return hmac.compare_digest(actual, expected)
    except Exception:  # noqa: BLE001
        return False


def _hash_verification_code(email: str, purpose: VerificationPurpose, code: str, pepper: str) -> str:
    raw = f"{email.lower()}:{purpose.value}:{code.strip()}:{pepper}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


class AuthService:
    """认证与 JWT 签发校验服务。"""

    def __init__(
        self,
        *,
        auth_store: AuthStore,
        email_sender: EmailSender,
        jwt_secret: str,
        jwt_algorithm: str = "HS256",
        access_token_expire_minutes: int = 1440,
        code_expire_minutes: int = 10,
        code_cooldown_seconds: int = 60,
        max_code_attempts: int = 5,
        invite_code_required: bool = False,
    ) -> None:
        self.auth_store = auth_store
        self.email_sender = email_sender
        self.jwt_secret = jwt_secret.strip() or secrets.token_urlsafe(32)
        self.jwt_algorithm = jwt_algorithm
        self.access_token_expire_minutes = max(5, int(access_token_expire_minutes))
        self.code_expire_minutes = max(1, int(code_expire_minutes))
        self.code_cooldown_seconds = max(0, int(code_cooldown_seconds))
        self.max_code_attempts = max(1, int(max_code_attempts))
        self.invite_code_required = bool(invite_code_required)

    async def startup(self) -> None:
        await self.auth_store.ensure_schema()

    def _issue_token_pair(self, user: UserAccount) -> AuthTokenPair:
        now = datetime.now(timezone.utc)
        expires_in = self.access_token_expire_minutes * 60
        exp = now + timedelta(seconds=expires_in)
        payload = {
            "sub": user.id,
            "username": user.username,
            "email": user.email,
            "tv": user.token_version,
            "type": "access",
            "jti": uuid.uuid4().hex,
            "iat": int(now.timestamp()),
            "exp": int(exp.timestamp()),
        }
        token = jwt.encode(payload, self.jwt_secret, algorithm=self.jwt_algorithm)
        return AuthTokenPair(
            access_token=token,
            token_type="Bearer",
            expires_in=expires_in,
            user=PublicUser.from_account(user),
        )

    @staticmethod
    def _build_random_invite_code() -> str:
        part1 = "".join(secrets.choice(INVITE_CODE_ALPHABET) for _ in range(4))
        part2 = "".join(secrets.choice(INVITE_CODE_ALPHABET) for _ in range(4))
        return f"MYA-{part1}-{part2}"

    async def _validate_invite_code_usable(self, invite_code: str) -> InviteCode:
        raw = (invite_code or "").strip()
        if not raw:
            raise AuthError(
                400,
                "新用户注册需要填写邀请码，请联系管理员获取。",
                code="INVITE_CODE_REQUIRED",
            )
        try:
            normalized = validate_invite_code(raw)
        except ValueError as exc:
            raise AuthError(400, str(exc), code="INVALID_INVITE_CODE") from exc

        record = await self.auth_store.get_invite_code(normalized)
        if record is None:
            raise AuthError(400, "邀请码无效，请检查后重试。", code="INVALID_INVITE_CODE")

        status = record.status_at(datetime.now(timezone.utc))
        if status == "revoked":
            raise AuthError(400, "该邀请码已停用，请联系管理员获取新邀请码。", code="INVITE_CODE_REVOKED")
        if status == "expired":
            raise AuthError(400, "该邀请码已过期，请联系管理员获取新邀请码。", code="INVITE_CODE_EXPIRED")
        if status == "exhausted":
            raise AuthError(400, "该邀请码已达到使用次数上限。", code="INVITE_CODE_EXHAUSTED")
        return record

    async def generate_invite_code(
        self,
        *,
        created_by: str,
        max_uses: int = 1,
        expires_in_days: int | None = None,
        note: str = "",
        custom_code: str = "",
    ) -> InviteCode:
        """管理员生成新邀请码（支持单次/多次、可选有效天数与自定义码）。"""
        if max_uses < 1 or max_uses > 1000:
            raise AuthError(400, "邀请码最大使用次数需在 1~1000 之间。", code="INVALID_INPUT")
        if expires_in_days is not None and (expires_in_days < 1 or expires_in_days > 3650):
            raise AuthError(400, "邀请码有效天数需在 1~3650 之间。", code="INVALID_INPUT")
        clean_note = note.strip()
        if len(clean_note) > 120:
            raise AuthError(400, "邀请码备注不能超过 120 个字符。", code="INVALID_INPUT")

        now = datetime.now(timezone.utc)
        expires_at = now + timedelta(days=expires_in_days) if expires_in_days is not None else None

        clean_custom = custom_code.strip()
        if clean_custom:
            try:
                normalized_code = validate_invite_code(clean_custom)
            except ValueError as exc:
                raise AuthError(400, str(exc), code="INVALID_INVITE_CODE") from exc
            if await self.auth_store.get_invite_code(normalized_code) is not None:
                raise AuthError(409, f"邀请码 {normalized_code} 已存在，请更换。", code="INVITE_CODE_EXISTS")
            invite = InviteCode(
                code=normalized_code,
                note=clean_note,
                max_uses=max_uses,
                created_by=created_by.strip(),
                expires_at=expires_at,
                created_at=now,
            )
            return await self.auth_store.create_invite_code(invite)

        for _ in range(8):
            candidate = self._build_random_invite_code()
            if await self.auth_store.get_invite_code(candidate) is None:
                invite = InviteCode(
                    code=candidate,
                    note=clean_note,
                    max_uses=max_uses,
                    created_by=created_by.strip(),
                    expires_at=expires_at,
                    created_at=now,
                )
                return await self.auth_store.create_invite_code(invite)
        raise AuthError(500, "生成邀请码失败，请稍后重试。", code="INVITE_CODE_GEN_FAILED")

    async def list_invite_codes(self, *, limit: int = 100) -> list[InviteCode]:
        return await self.auth_store.list_invite_codes(limit=limit)

    async def revoke_invite_code(self, invite_id: str) -> InviteCode:
        revoked = await self.auth_store.revoke_invite_code(invite_id.strip())
        if revoked is None:
            raise AuthError(404, "邀请码不存在。", code="INVITE_CODE_NOT_FOUND")
        return revoked

    async def send_verification_code(
        self,
        *,
        email: str,
        purpose: VerificationPurpose,
        invite_code: str = "",
    ) -> dict[str, object]:
        """发送注册或重置密码邮箱验证码（60 秒冷却、10 分钟有效、仅支持邮箱）。"""
        try:
            normalized_email = validate_email(email)
        except ValueError as exc:
            raise AuthError(400, str(exc), code="INVALID_EMAIL") from exc

        if purpose == VerificationPurpose.REGISTER and self.invite_code_required:
            await self._validate_invite_code_usable(invite_code)

        existing = await self.auth_store.get_user_by_email(normalized_email)
        if purpose == VerificationPurpose.REGISTER and existing is not None:
            raise AuthError(409, "该邮箱已被注册，请直接登录或使用忘记密码功能。", code="EMAIL_EXISTS")

        # 冷却期防刷检查
        latest = await self.auth_store.get_latest_verification_code(normalized_email, purpose)
        now = datetime.now(timezone.utc)
        if latest is not None and self.code_cooldown_seconds > 0:
            elapsed = (now - latest.created_at).total_seconds()
            if elapsed < self.code_cooldown_seconds:
                wait_sec = max(1, int(self.code_cooldown_seconds - elapsed))
                raise AuthError(
                    429,
                    f"验证码发送过于频繁，请在 {wait_sec} 秒后重试。",
                    code="CODE_COOLDOWN",
                )

        # 忘记密码防枚举：未注册邮箱不发邮件，但返回统一成功提示
        if purpose == VerificationPurpose.RESET_PASSWORD and existing is None:
            return {
                "sent": True,
                "email": normalized_email,
                "purpose": purpose.value,
                "expires_in": self.code_expire_minutes * 60,
                "message": "若该邮箱已注册，重置密码验证码已发送至邮箱，请查收。",
            }

        code = f"{secrets.randbelow(1_000_000):06d}"
        code_record = EmailVerificationCode(
            email=normalized_email,
            purpose=purpose,
            code_hash=_hash_verification_code(normalized_email, purpose, code, self.jwt_secret),
            max_attempts=self.max_code_attempts,
            expires_at=now + timedelta(minutes=self.code_expire_minutes),
            created_at=now,
        )
        await self.auth_store.save_verification_code(code_record)
        try:
            await self.email_sender.send_verification_email(
                to_email=normalized_email,
                code=code,
                purpose=purpose,
                expires_minutes=self.code_expire_minutes,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("[Auth] 发送邮箱验证码失败 (to=%s, purpose=%s)", normalized_email, purpose.value)
            raise AuthError(502, f"验证码邮件发送失败，请检查 Gmail SMTP 配置: {exc}", code="EMAIL_SEND_FAILED") from exc

        return {
            "sent": True,
            "email": normalized_email,
            "purpose": purpose.value,
            "expires_in": self.code_expire_minutes * 60,
            "message": "验证码已发送至邮箱，请在 10 分钟内完成验证。",
        }

    async def _verify_and_consume_code(
        self,
        *,
        email: str,
        purpose: VerificationPurpose,
        code: str,
    ) -> None:
        clean_code = code.strip()
        if not clean_code or len(clean_code) != 6 or not clean_code.isdigit():
            raise AuthError(400, "请输入 6 位数字邮箱验证码。", code="INVALID_CODE")

        record = await self.auth_store.get_latest_verification_code(email, purpose)
        if record is None or record.used_at is not None:
            raise AuthError(400, "验证码不存在或已使用，请重新获取。", code="CODE_NOT_FOUND")

        now = datetime.now(timezone.utc)
        if now > record.expires_at:
            raise AuthError(400, "验证码已过期，请重新获取。", code="CODE_EXPIRED")

        if record.attempts >= record.max_attempts:
            raise AuthError(429, "验证码错误次数过多，请重新获取新验证码。", code="CODE_MAX_ATTEMPTS")

        expected_hash = _hash_verification_code(email, purpose, clean_code, self.jwt_secret)
        if not hmac.compare_digest(expected_hash, record.code_hash):
            await self.auth_store.increment_code_attempts(record.id)
            raise AuthError(400, "邮箱验证码错误，请检查后重试。", code="CODE_MISMATCH")

        await self.auth_store.mark_code_used(record.id, now)

    async def register(
        self,
        *,
        username: str,
        email: str,
        password: str,
        code: str,
        invite_code: str = "",
    ) -> AuthTokenPair:
        """邮箱验证码（及可选邀请码）注册（不支持手机号）并直接签发 JWT。"""
        try:
            clean_username = validate_username(username)
            clean_email = validate_email(email)
            clean_password = validate_password(password)
        except ValueError as exc:
            raise AuthError(400, str(exc), code="INVALID_INPUT") from exc

        if await self.auth_store.get_user_by_username(clean_username) is not None:
            raise AuthError(409, "该用户名已被占用，请更换用户名。", code="USERNAME_EXISTS")
        if await self.auth_store.get_user_by_email(clean_email) is not None:
            raise AuthError(409, "该邮箱已被注册，请直接登录。", code="EMAIL_EXISTS")

        validated_invite: InviteCode | None = None
        if self.invite_code_required:
            validated_invite = await self._validate_invite_code_usable(invite_code)

        await self._verify_and_consume_code(
            email=clean_email,
            purpose=VerificationPurpose.REGISTER,
            code=code,
        )

        consumed_code: str | None = None
        if validated_invite is not None:
            consumed = await self.auth_store.consume_invite_code(
                validated_invite.code,
                used_at=datetime.now(timezone.utc),
                used_by=clean_username,
            )
            if consumed is None:
                raise AuthError(
                    400,
                    "该邀请码已失效或已被使用，请联系管理员获取新邀请码。",
                    code="INVITE_CODE_EXHAUSTED",
                )
            consumed_code = consumed.code

        account = UserAccount(
            username=clean_username,
            email=clean_email,
            password_hash=hash_password(clean_password),
            invite_code_used=consumed_code,
        )
        created = await self.auth_store.create_user(account)
        return self._issue_token_pair(created)

    async def login(
        self,
        *,
        username: str,
        password: str,
    ) -> AuthTokenPair:
        """用户名 + 密码登录，校验通过后颁发 JWT 令牌。"""
        clean_username = username.strip()
        if not clean_username or not password:
            raise AuthError(400, "请输入用户名和密码。", code="INVALID_CREDENTIALS")

        user = await self.auth_store.get_user_by_username(clean_username)
        if user is None or not verify_password(password, user.password_hash):
            raise AuthError(401, "用户名或密码错误。", code="INVALID_CREDENTIALS")
        if not user.is_active:
            raise AuthError(403, "当前账号已被禁用。", code="ACCOUNT_DISABLED")

        return self._issue_token_pair(user)

    async def reset_password(
        self,
        *,
        email: str,
        code: str,
        new_password: str,
    ) -> dict[str, object]:
        """忘记密码：凭邮箱重置验证码设置新密码，并吊销所有历史 JWT。"""
        try:
            clean_email = validate_email(email)
            clean_password = validate_password(new_password)
        except ValueError as exc:
            raise AuthError(400, str(exc), code="INVALID_INPUT") from exc

        user = await self.auth_store.get_user_by_email(clean_email)
        if user is None:
            raise AuthError(400, "验证码不存在或已失效，请重新获取。", code="CODE_NOT_FOUND")

        await self._verify_and_consume_code(
            email=clean_email,
            purpose=VerificationPurpose.RESET_PASSWORD,
            code=code,
        )
        updated = await self.auth_store.update_password(user.id, hash_password(clean_password))
        if updated is None:
            raise AuthError(404, "用户不存在。", code="USER_NOT_FOUND")
        return {"reset": True, "username": updated.username, "message": "密码已重置，请使用新密码重新登录。"}

    async def change_password(
        self,
        *,
        user_id: str,
        old_password: str,
        new_password: str,
    ) -> AuthTokenPair:
        """已登录用户修改密码，吊销旧令牌并颁发新 JWT。"""
        try:
            clean_new = validate_password(new_password)
        except ValueError as exc:
            raise AuthError(400, str(exc), code="INVALID_INPUT") from exc

        user = await self.auth_store.get_user_by_id(user_id)
        if user is None:
            raise AuthError(404, "用户不存在。", code="USER_NOT_FOUND")
        if not verify_password(old_password, user.password_hash):
            raise AuthError(400, "原密码不正确。", code="INVALID_PASSWORD")

        updated = await self.auth_store.update_password(user.id, hash_password(clean_new))
        if updated is None:
            raise AuthError(404, "用户不存在。", code="USER_NOT_FOUND")
        return self._issue_token_pair(updated)

    async def logout(self, *, user_id: str) -> dict[str, object]:
        """递增 token_version 使当前用户历史 JWT 立即失效。"""
        await self.auth_store.bump_token_version(user_id)
        return {"logged_out": True}

    async def verify_token(self, token: str) -> UserAccount:
        """校验 JWT 签名、有效期、账号状态及 token_version。"""
        raw = token.strip()
        if not raw:
            raise AuthError(401, "未提供登录令牌，请先登录。", code="TOKEN_MISSING")
        try:
            claims = jwt.decode(
                raw,
                self.jwt_secret,
                algorithms=[self.jwt_algorithm],
                options={"require": ["sub", "exp", "tv"]},
            )
        except jwt.ExpiredSignatureError as exc:
            raise AuthError(401, "登录令牌已过期，请重新登录。", code="TOKEN_EXPIRED") from exc
        except jwt.InvalidTokenError as exc:
            raise AuthError(401, "登录令牌无效，请重新登录。", code="TOKEN_INVALID") from exc

        user_id = str(claims.get("sub") or "").strip()
        token_version = int(claims.get("tv", -1))
        user = await self.auth_store.get_user_by_id(user_id)
        if user is None or not user.is_active:
            raise AuthError(401, "用户不存在或已禁用。", code="USER_INVALID")
        if user.token_version != token_version:
            raise AuthError(401, "登录态已失效（密码已变更或已退出登录），请重新登录。", code="TOKEN_REVOKED")
        return user
