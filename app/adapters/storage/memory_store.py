"""内存会话存储适配器（适合单元测试或无状态临时运行，支持多用户隔离）。"""

from __future__ import annotations

from app.domain import Session


class InMemorySessionStore:
    """实现 application.ports.SessionStore 端口。"""

    def __init__(self, *, user_id: str = "default") -> None:
        self.user_id = user_id or "default"
        self._sessions: dict[tuple[str, str], Session] = {}

    async def exists_for_other_user(self, session_id: str, *, user_id: str) -> bool:
        owner = user_id.strip() or self.user_id
        return any(sid == session_id and uid != owner for uid, sid in self._sessions)

    async def get(self, session_id: str, *, user_id: str | None = None) -> Session | None:
        if user_id is not None:
            owner = user_id.strip() or self.user_id
            session = self._sessions.get((owner, session_id))
            return session.model_copy(deep=True) if session else None

        # 兼容未传 user_id 的旧调用：优先找默认用户，其次按最近更新时间返回
        default_hit = self._sessions.get((self.user_id, session_id))
        if default_hit is not None:
            return default_hit.model_copy(deep=True)
        matched = [s for (_, sid), s in self._sessions.items() if sid == session_id]
        if not matched:
            return None
        matched.sort(key=lambda s: s.updated_at, reverse=True)
        return matched[0].model_copy(deep=True)

    async def save(self, session: Session) -> None:
        owner = (session.user_id or self.user_id).strip() or self.user_id
        if not session.user_id:
            session.user_id = owner
        self._sessions[(owner, session.id)] = session.model_copy(deep=True)

    async def list_sessions(self, *, user_id: str | None = None) -> list[Session]:
        if user_id is not None:
            owner = user_id.strip() or self.user_id
            items = [s.model_copy(deep=True) for (uid, _), s in self._sessions.items() if uid == owner]
        else:
            items = [s.model_copy(deep=True) for s in self._sessions.values()]
        return sorted(items, key=lambda s: s.updated_at, reverse=True)
