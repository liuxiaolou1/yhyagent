"""用户认证持久化适配层：PostgreSQL 生产实现 + 内存离线测试实现。

PostgreSQL 表结构：
- `myagent_users`：存储用户 ID、唯一用户名、唯一邮箱、加盐 scrypt 密码哈希、账号状态与 `token_version`；
- `myagent_email_codes`：存储注册/忘记密码邮箱验证码的哈希、过期时间、尝试次数与消费时间。
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from app.domain import EmailVerificationCode, InviteCode, UserAccount, VerificationPurpose

logger = logging.getLogger(__name__)

POSTGRES_AUTH_DDL: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS myagent_users (
        id TEXT PRIMARY KEY,
        username TEXT NOT NULL,
        username_lower TEXT NOT NULL UNIQUE,
        email TEXT NOT NULL UNIQUE,
        password_hash TEXT NOT NULL,
        is_active BOOLEAN NOT NULL DEFAULT TRUE,
        token_version INTEGER NOT NULL DEFAULT 1,
        invite_code_used TEXT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    """,
    """
    ALTER TABLE myagent_users
        ADD COLUMN IF NOT EXISTS invite_code_used TEXT NULL;
    """,
    """
    CREATE TABLE IF NOT EXISTS myagent_email_codes (
        id TEXT PRIMARY KEY,
        email TEXT NOT NULL,
        purpose TEXT NOT NULL,
        code_hash TEXT NOT NULL,
        attempts INTEGER NOT NULL DEFAULT 0,
        max_attempts INTEGER NOT NULL DEFAULT 5,
        expires_at TIMESTAMPTZ NOT NULL,
        used_at TIMESTAMPTZ NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_myagent_email_codes_lookup
        ON myagent_email_codes (email, purpose, created_at DESC);
    """,
    """
    CREATE TABLE IF NOT EXISTS myagent_invite_codes (
        id TEXT PRIMARY KEY,
        code TEXT NOT NULL UNIQUE,
        note TEXT NOT NULL DEFAULT '',
        max_uses INTEGER NOT NULL DEFAULT 1,
        used_count INTEGER NOT NULL DEFAULT 0,
        is_active BOOLEAN NOT NULL DEFAULT TRUE,
        created_by TEXT NOT NULL DEFAULT '',
        expires_at TIMESTAMPTZ NULL,
        last_used_at TIMESTAMPTZ NULL,
        last_used_by TEXT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_myagent_invite_codes_created
        ON myagent_invite_codes (created_at DESC);
    """,
)


def _normalize_pg_dsn(dsn: str) -> str:
    """兼容 SQLAlchemy 风格前缀 `postgresql+psycopg://` / `postgresql+asyncpg://`。"""
    cleaned = dsn.strip()
    if cleaned.startswith("postgresql+"):
        scheme_rest = cleaned.split("://", 1)
        if len(scheme_rest) == 2:
            return f"postgresql://{scheme_rest[1]}"
    if cleaned.startswith("postgres://"):
        return "postgresql://" + cleaned[len("postgres://") :]
    return cleaned


class InMemoryAuthStore:
    """内存用户与验证码存储（供离线单元测试与无 PostgreSQL 环境的本地调试使用）。"""

    def __init__(self) -> None:
        self._users_by_id: dict[str, UserAccount] = {}
        self._codes: list[EmailVerificationCode] = []
        self._invites_by_id: dict[str, InviteCode] = {}

    async def ensure_schema(self) -> None:
        return None

    async def get_user_by_id(self, user_id: str) -> UserAccount | None:
        user = self._users_by_id.get(user_id)
        return user.model_copy(deep=True) if user is not None else None

    async def get_user_by_username(self, username: str) -> UserAccount | None:
        target = username.strip().lower()
        for user in self._users_by_id.values():
            if user.username.lower() == target:
                return user.model_copy(deep=True)
        return None

    async def get_user_by_email(self, email: str) -> UserAccount | None:
        target = email.strip().lower()
        for user in self._users_by_id.values():
            if user.email.lower() == target:
                return user.model_copy(deep=True)
        return None

    async def create_user(self, user: UserAccount) -> UserAccount:
        if await self.get_user_by_username(user.username) is not None:
            raise ValueError(f"用户名已存在: {user.username}")
        if await self.get_user_by_email(user.email) is not None:
            raise ValueError(f"邮箱已存在: {user.email}")
        stored = user.model_copy(deep=True)
        self._users_by_id[stored.id] = stored
        return stored.model_copy(deep=True)

    async def update_password(self, user_id: str, new_password_hash: str) -> UserAccount | None:
        user = self._users_by_id.get(user_id)
        if user is None:
            return None
        updated = user.model_copy(
            update={
                "password_hash": new_password_hash,
                "token_version": user.token_version + 1,
                "updated_at": datetime.now(timezone.utc),
            }
        )
        self._users_by_id[user_id] = updated
        return updated.model_copy(deep=True)

    async def bump_token_version(self, user_id: str) -> int:
        user = self._users_by_id.get(user_id)
        if user is None:
            return 0
        new_version = user.token_version + 1
        self._users_by_id[user_id] = user.model_copy(
            update={
                "token_version": new_version,
                "updated_at": datetime.now(timezone.utc),
            }
        )
        return new_version

    async def save_verification_code(self, code: EmailVerificationCode) -> None:
        self._codes.append(code.model_copy(deep=True))

    async def get_latest_verification_code(
        self,
        email: str,
        purpose: VerificationPurpose,
    ) -> EmailVerificationCode | None:
        target_email = email.strip().lower()
        matched = [c for c in self._codes if c.email.lower() == target_email and c.purpose == purpose]
        if not matched:
            return None
        matched.sort(key=lambda c: c.created_at, reverse=True)
        return matched[0].model_copy(deep=True)

    async def increment_code_attempts(self, code_id: str) -> int:
        for idx, item in enumerate(self._codes):
            if item.id == code_id:
                new_attempts = item.attempts + 1
                self._codes[idx] = item.model_copy(update={"attempts": new_attempts})
                return new_attempts
        return 0

    async def mark_code_used(self, code_id: str, used_at: datetime) -> None:
        for idx, item in enumerate(self._codes):
            if item.id == code_id:
                self._codes[idx] = item.model_copy(update={"used_at": used_at})
                return

    async def create_invite_code(self, invite: InviteCode) -> InviteCode:
        normalized_code = invite.code.strip().upper()
        for existing in self._invites_by_id.values():
            if existing.code.upper() == normalized_code:
                raise ValueError(f"邀请码已存在: {normalized_code}")
        stored = invite.model_copy(update={"code": normalized_code}, deep=True)
        self._invites_by_id[stored.id] = stored
        return stored.model_copy(deep=True)

    async def get_invite_code(self, code: str) -> InviteCode | None:
        target = code.strip().upper()
        for item in self._invites_by_id.values():
            if item.code.upper() == target:
                return item.model_copy(deep=True)
        return None

    async def list_invite_codes(self, *, limit: int = 100) -> list[InviteCode]:
        items = sorted(self._invites_by_id.values(), key=lambda i: i.created_at, reverse=True)
        return [item.model_copy(deep=True) for item in items[: max(1, int(limit))]]

    async def consume_invite_code(
        self,
        code: str,
        *,
        used_at: datetime,
        used_by: str,
    ) -> InviteCode | None:
        target = code.strip().upper()
        for inv_id, item in self._invites_by_id.items():
            if item.code.upper() != target:
                continue
            if not item.is_active:
                return None
            if item.expires_at is not None and used_at > item.expires_at:
                return None
            if item.used_count >= item.max_uses:
                return None
            updated = item.model_copy(
                update={
                    "used_count": item.used_count + 1,
                    "last_used_at": used_at,
                    "last_used_by": used_by,
                }
            )
            self._invites_by_id[inv_id] = updated
            return updated.model_copy(deep=True)
        return None

    async def revoke_invite_code(self, invite_id: str) -> InviteCode | None:
        item = self._invites_by_id.get(invite_id)
        if item is None:
            return None
        updated = item.model_copy(update={"is_active": False})
        self._invites_by_id[invite_id] = updated
        return updated.model_copy(deep=True)


class PostgresAuthStore:
    """基于 PostgreSQL（psycopg v3 异步驱动）的用户与邮箱验证码持久化适配器。

    按需延迟导入 `psycopg`，本机未安装 PostgreSQL 驱动时不会影响离线模块导入与单元测试。
    部署到带 PostgreSQL 的服务器时安装 `pip install "psycopg[binary]>=3.2.0"` 并配置 `POSTGRES_URL` 即可启用。
    """

    def __init__(self, dsn: str) -> None:
        self.dsn = _normalize_pg_dsn(dsn)
        if not self.dsn:
            raise ValueError("PostgresAuthStore 需要配置有效的 PostgreSQL 连接串（POSTGRES_URL / AUTH_DATABASE_URL）。")

    async def _connect(self):
        try:
            import psycopg  # type: ignore[import-not-found]
            from psycopg.rows import dict_row  # type: ignore[import-not-found]
        except ImportError as exc:
            raise RuntimeError(
                "未安装 PostgreSQL 驱动 psycopg，请执行 `pip install \"psycopg[binary]>=3.2.0\"` 后重试。"
            ) from exc
        return await psycopg.AsyncConnection.connect(self.dsn, row_factory=dict_row)

    @staticmethod
    def _row_to_user(row: dict | None) -> UserAccount | None:
        if row is None:
            return None
        return UserAccount(
            id=row["id"],
            username=row["username"],
            email=row["email"],
            password_hash=row["password_hash"],
            is_active=bool(row["is_active"]),
            token_version=int(row["token_version"]),
            invite_code_used=row.get("invite_code_used"),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _row_to_code(row: dict | None) -> EmailVerificationCode | None:
        if row is None:
            return None
        return EmailVerificationCode(
            id=row["id"],
            email=row["email"],
            purpose=VerificationPurpose(row["purpose"]),
            code_hash=row["code_hash"],
            attempts=int(row["attempts"]),
            max_attempts=int(row["max_attempts"]),
            expires_at=row["expires_at"],
            used_at=row["used_at"],
            created_at=row["created_at"],
        )

    @staticmethod
    def _row_to_invite(row: dict | None) -> InviteCode | None:
        if row is None:
            return None
        return InviteCode(
            id=row["id"],
            code=row["code"],
            note=row.get("note") or "",
            max_uses=int(row["max_uses"]),
            used_count=int(row["used_count"]),
            is_active=bool(row["is_active"]),
            created_by=row.get("created_by") or "",
            expires_at=row["expires_at"],
            last_used_at=row["last_used_at"],
            last_used_by=row.get("last_used_by"),
            created_at=row["created_at"],
        )

    async def ensure_schema(self) -> None:
        async with await self._connect() as conn:
            async with conn.cursor() as cur:
                for stmt in POSTGRES_AUTH_DDL:
                    await cur.execute(stmt)
            await conn.commit()
        logger.info("[Auth:Postgres] 用户、验证码与邀请码表结构已就绪。")

    async def get_user_by_id(self, user_id: str) -> UserAccount | None:
        sql = """
            SELECT id, username, email, password_hash, is_active, token_version,
                   invite_code_used, created_at, updated_at
            FROM myagent_users
            WHERE id = %s
        """
        async with await self._connect() as conn:
            async with conn.cursor() as cur:
                await cur.execute(sql, (user_id,))
                return self._row_to_user(await cur.fetchone())

    async def get_user_by_username(self, username: str) -> UserAccount | None:
        sql = """
            SELECT id, username, email, password_hash, is_active, token_version,
                   invite_code_used, created_at, updated_at
            FROM myagent_users
            WHERE username_lower = %s
        """
        async with await self._connect() as conn:
            async with conn.cursor() as cur:
                await cur.execute(sql, (username.strip().lower(),))
                return self._row_to_user(await cur.fetchone())

    async def get_user_by_email(self, email: str) -> UserAccount | None:
        sql = """
            SELECT id, username, email, password_hash, is_active, token_version,
                   invite_code_used, created_at, updated_at
            FROM myagent_users
            WHERE email = %s
        """
        async with await self._connect() as conn:
            async with conn.cursor() as cur:
                await cur.execute(sql, (email.strip().lower(),))
                return self._row_to_user(await cur.fetchone())

    async def create_user(self, user: UserAccount) -> UserAccount:
        sql = """
            INSERT INTO myagent_users (
                id, username, username_lower, email, password_hash,
                is_active, token_version, invite_code_used, created_at, updated_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id, username, email, password_hash, is_active, token_version,
                      invite_code_used, created_at, updated_at
        """
        async with await self._connect() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    sql,
                    (
                        user.id,
                        user.username,
                        user.username.lower(),
                        user.email.lower(),
                        user.password_hash,
                        user.is_active,
                        user.token_version,
                        user.invite_code_used,
                        user.created_at,
                        user.updated_at,
                    ),
                )
                row = await cur.fetchone()
            await conn.commit()
        created = self._row_to_user(row)
        assert created is not None
        return created

    async def update_password(self, user_id: str, new_password_hash: str) -> UserAccount | None:
        sql = """
            UPDATE myagent_users
            SET password_hash = %s,
                token_version = token_version + 1,
                updated_at = NOW()
            WHERE id = %s
            RETURNING id, username, email, password_hash, is_active, token_version,
                      invite_code_used, created_at, updated_at
        """
        async with await self._connect() as conn:
            async with conn.cursor() as cur:
                await cur.execute(sql, (new_password_hash, user_id))
                row = await cur.fetchone()
            await conn.commit()
        return self._row_to_user(row)

    async def bump_token_version(self, user_id: str) -> int:
        sql = """
            UPDATE myagent_users
            SET token_version = token_version + 1,
                updated_at = NOW()
            WHERE id = %s
            RETURNING token_version
        """
        async with await self._connect() as conn:
            async with conn.cursor() as cur:
                await cur.execute(sql, (user_id,))
                row = await cur.fetchone()
            await conn.commit()
        return int(row["token_version"]) if row else 0

    async def save_verification_code(self, code: EmailVerificationCode) -> None:
        sql = """
            INSERT INTO myagent_email_codes (
                id, email, purpose, code_hash, attempts, max_attempts, expires_at, used_at, created_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        """
        async with await self._connect() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    sql,
                    (
                        code.id,
                        code.email.lower(),
                        code.purpose.value,
                        code.code_hash,
                        code.attempts,
                        code.max_attempts,
                        code.expires_at,
                        code.used_at,
                        code.created_at,
                    ),
                )
            await conn.commit()

    async def get_latest_verification_code(
        self,
        email: str,
        purpose: VerificationPurpose,
    ) -> EmailVerificationCode | None:
        sql = """
            SELECT id, email, purpose, code_hash, attempts, max_attempts, expires_at, used_at, created_at
            FROM myagent_email_codes
            WHERE email = %s AND purpose = %s
            ORDER BY created_at DESC
            LIMIT 1
        """
        async with await self._connect() as conn:
            async with conn.cursor() as cur:
                await cur.execute(sql, (email.strip().lower(), purpose.value))
                return self._row_to_code(await cur.fetchone())

    async def increment_code_attempts(self, code_id: str) -> int:
        sql = """
            UPDATE myagent_email_codes
            SET attempts = attempts + 1
            WHERE id = %s
            RETURNING attempts
        """
        async with await self._connect() as conn:
            async with conn.cursor() as cur:
                await cur.execute(sql, (code_id,))
                row = await cur.fetchone()
            await conn.commit()
        return int(row["attempts"]) if row else 0

    async def mark_code_used(self, code_id: str, used_at: datetime) -> None:
        sql = "UPDATE myagent_email_codes SET used_at = %s WHERE id = %s"
        async with await self._connect() as conn:
            async with conn.cursor() as cur:
                await cur.execute(sql, (used_at, code_id))
            await conn.commit()

    async def create_invite_code(self, invite: InviteCode) -> InviteCode:
        sql = """
            INSERT INTO myagent_invite_codes (
                id, code, note, max_uses, used_count, is_active,
                created_by, expires_at, last_used_at, last_used_by, created_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id, code, note, max_uses, used_count, is_active,
                      created_by, expires_at, last_used_at, last_used_by, created_at
        """
        async with await self._connect() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    sql,
                    (
                        invite.id,
                        invite.code.strip().upper(),
                        invite.note,
                        invite.max_uses,
                        invite.used_count,
                        invite.is_active,
                        invite.created_by,
                        invite.expires_at,
                        invite.last_used_at,
                        invite.last_used_by,
                        invite.created_at,
                    ),
                )
                row = await cur.fetchone()
            await conn.commit()
        created = self._row_to_invite(row)
        assert created is not None
        return created

    async def get_invite_code(self, code: str) -> InviteCode | None:
        sql = """
            SELECT id, code, note, max_uses, used_count, is_active,
                   created_by, expires_at, last_used_at, last_used_by, created_at
            FROM myagent_invite_codes
            WHERE code = %s
        """
        async with await self._connect() as conn:
            async with conn.cursor() as cur:
                await cur.execute(sql, (code.strip().upper(),))
                return self._row_to_invite(await cur.fetchone())

    async def list_invite_codes(self, *, limit: int = 100) -> list[InviteCode]:
        sql = """
            SELECT id, code, note, max_uses, used_count, is_active,
                   created_by, expires_at, last_used_at, last_used_by, created_at
            FROM myagent_invite_codes
            ORDER BY created_at DESC
            LIMIT %s
        """
        async with await self._connect() as conn:
            async with conn.cursor() as cur:
                await cur.execute(sql, (max(1, int(limit)),))
                rows = await cur.fetchall()
        result: list[InviteCode] = []
        for row in rows:
            item = self._row_to_invite(row)
            if item is not None:
                result.append(item)
        return result

    async def consume_invite_code(
        self,
        code: str,
        *,
        used_at: datetime,
        used_by: str,
    ) -> InviteCode | None:
        sql = """
            UPDATE myagent_invite_codes
            SET used_count = used_count + 1,
                last_used_at = %s,
                last_used_by = %s
            WHERE code = %s
              AND is_active = TRUE
              AND used_count < max_uses
              AND (expires_at IS NULL OR expires_at > %s)
            RETURNING id, code, note, max_uses, used_count, is_active,
                      created_by, expires_at, last_used_at, last_used_by, created_at
        """
        async with await self._connect() as conn:
            async with conn.cursor() as cur:
                await cur.execute(sql, (used_at, used_by, code.strip().upper(), used_at))
                row = await cur.fetchone()
            await conn.commit()
        return self._row_to_invite(row)

    async def revoke_invite_code(self, invite_id: str) -> InviteCode | None:
        sql = """
            UPDATE myagent_invite_codes
            SET is_active = FALSE
            WHERE id = %s
            RETURNING id, code, note, max_uses, used_count, is_active,
                      created_by, expires_at, last_used_at, last_used_by, created_at
        """
        async with await self._connect() as conn:
            async with conn.cursor() as cur:
                await cur.execute(sql, (invite_id,))
                row = await cur.fetchone()
            await conn.commit()
        return self._row_to_invite(row)
