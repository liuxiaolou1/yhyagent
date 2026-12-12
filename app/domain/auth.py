"""领域层用户认证与邮箱验证码模型（零外部依赖）。"""

from __future__ import annotations

import re
import uuid
from datetime import datetime, timezone
from enum import StrEnum

from pydantic import BaseModel, Field

USERNAME_RE = re.compile(r"^[a-zA-Z0-9_-]{3,32}$")
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
PHONE_LIKE_RE = re.compile(r"^\+?\d[\d\s-]{6,18}\d$")
INVITE_CODE_RE = re.compile(r"^[A-Z0-9_-]{4,32}$")


class VerificationPurpose(StrEnum):
    """邮箱验证码用途。"""

    REGISTER = "register"
    RESET_PASSWORD = "reset_password"


class UserAccount(BaseModel):
    """用户账号领域实体（密码仅以加盐 scrypt 摘要存储，严禁明文）。"""

    id: str = Field(default_factory=lambda: f"usr_{uuid.uuid4().hex[:16]}")
    username: str
    email: str
    password_hash: str
    is_active: bool = True
    token_version: int = 1
    invite_code_used: str | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class PublicUser(BaseModel):
    """对外安全返回的用户信息（不含 password_hash）。"""

    id: str
    username: str
    email: str
    is_admin: bool = False
    created_at: datetime

    @classmethod
    def from_account(cls, account: UserAccount, *, is_admin: bool = False) -> PublicUser:
        return cls(
            id=account.id,
            username=account.username,
            email=account.email,
            is_admin=bool(is_admin),
            created_at=account.created_at,
        )


class EmailVerificationCode(BaseModel):
    """邮箱验证码记录（验证码原文仅通过邮件发送，持久化层仅存哈希）。"""

    id: str = Field(default_factory=lambda: f"evc_{uuid.uuid4().hex[:16]}")
    email: str
    purpose: VerificationPurpose
    code_hash: str
    attempts: int = 0
    max_attempts: int = 5
    expires_at: datetime
    used_at: datetime | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class InviteCode(BaseModel):
    """注册邀请码记录（支持单次/多次使用、可选有效期与手动停用）。"""

    id: str = Field(default_factory=lambda: f"inv_{uuid.uuid4().hex[:16]}")
    code: str
    note: str = ""
    max_uses: int = 1
    used_count: int = 0
    is_active: bool = True
    created_by: str = ""
    expires_at: datetime | None = None
    last_used_at: datetime | None = None
    last_used_by: str | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    @property
    def remaining_uses(self) -> int:
        return max(0, self.max_uses - self.used_count)

    def status_at(self, now: datetime | None = None) -> str:
        ref = now or datetime.now(timezone.utc)
        if not self.is_active:
            return "revoked"
        if self.expires_at is not None and ref > self.expires_at:
            return "expired"
        if self.used_count >= self.max_uses:
            return "exhausted"
        return "active"


class AuthTokenPair(BaseModel):
    """登录/注册成功后颁发的 JWT 令牌结果。"""

    access_token: str
    token_type: str = "Bearer"
    expires_in: int
    user: PublicUser


def validate_username(username: str) -> str:
    cleaned = username.strip()
    if not USERNAME_RE.fullmatch(cleaned):
        raise ValueError("用户名需为 3~32 位字母、数字、下划线或连字符。")
    return cleaned


def validate_email(email: str) -> str:
    cleaned = email.strip()
    if PHONE_LIKE_RE.fullmatch(cleaned):
        raise ValueError("暂不支持手机号注册，请使用有效的电子邮箱地址。")
    if not EMAIL_RE.fullmatch(cleaned):
        raise ValueError("请输入有效的电子邮箱地址。")
    return cleaned.lower()


def validate_password(password: str) -> str:
    if len(password) < 8:
        raise ValueError("密码长度至少为 8 位。")
    if len(password) > 128:
        raise ValueError("密码长度不能超过 128 位。")
    return password


def validate_invite_code(code: str) -> str:
    cleaned = code.strip().upper()
    if not cleaned:
        raise ValueError("请输入注册邀请码。")
    if not INVITE_CODE_RE.fullmatch(cleaned):
        raise ValueError("邀请码格式无效（需为 4~32 位字母、数字、下划线或连字符）。")
    return cleaned
