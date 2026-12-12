"""本地 JSON 文件会话存储适配器（按用户 + 日期分层落盘，仿 Codex 目录风格）。

默认目录结构：
    .data/<user_id>/sessions/YYYY/MM/DD/<session_id>.json

仅当 `user_id == "default"` 时兼容读取旧版平铺目录（.data/sessions/<session_id>.json）。
"""

from __future__ import annotations

from pathlib import Path

from app.domain import Session


def _sanitize_segment(raw: str, *, fallback: str = "") -> str:
    safe = "".join(ch for ch in raw if ch.isalnum() or ch in ("-", "_"))
    return safe or fallback


class JsonFileSessionStore:
    """实现 application.ports.SessionStore 端口，按用户和日期持久化会话 JSON。"""

    def __init__(self, base_dir: Path | str = Path(".data"), *, user_id: str = "default") -> None:
        self.base_dir = Path(base_dir)
        self.user_id = _sanitize_segment(user_id, fallback="default")
        self.sessions_root.mkdir(parents=True, exist_ok=True)

    @property
    def sessions_root(self) -> Path:
        return self._sessions_root_for(self.user_id)

    def _resolve_owner(self, user_id: str | None = None) -> str:
        return _sanitize_segment(user_id or self.user_id, fallback=self.user_id)

    def _sessions_root_for(self, owner: str) -> Path:
        return self.base_dir / owner / "sessions"

    def _safe_session_id(self, session_id: str) -> str:
        safe_id = _sanitize_segment(session_id)
        if not safe_id:
            raise ValueError(f"非法 session_id: {session_id}")
        return safe_id

    def _path_for_session(self, session: Session) -> Path:
        safe_id = self._safe_session_id(session.id)
        owner = self._resolve_owner(session.user_id)
        local_dt = session.created_at.astimezone()
        dated_dir = (
            self.base_dir
            / owner
            / "sessions"
            / f"{local_dt.year:04d}"
            / f"{local_dt.month:02d}"
            / f"{local_dt.day:02d}"
        )
        dated_dir.mkdir(parents=True, exist_ok=True)
        return dated_dir / f"{safe_id}.json"

    def _find_existing_path(self, session_id: str, *, user_id: str | None = None) -> Path | None:
        safe_id = self._safe_session_id(session_id)
        owner = self._resolve_owner(user_id)
        filename = f"{safe_id}.json"
        root = self._sessions_root_for(owner)

        # 1. 优先在目标用户的 YYYY/MM/DD 分层目录查找
        matches = list(root.rglob(filename)) if root.exists() else []
        if matches:
            matches.sort(key=lambda p: p.stat().st_mtime, reverse=True)
            return matches[0]

        # 2. 仅 default 用户兼容旧版平铺路径（.data/sessions/<id>.json 或 .data/<id>.json）
        if owner == "default":
            for legacy in (self.base_dir / "sessions" / filename, self.base_dir / filename):
                if legacy.exists():
                    return legacy
        return None

    async def exists_for_other_user(self, session_id: str, *, user_id: str) -> bool:
        """检查指定 session_id 是否已被其他用户占用（用于防水平越权返回 404）。"""
        safe_id = self._safe_session_id(session_id)
        owner = self._resolve_owner(user_id)
        if not self.base_dir.exists():
            return False
        for path in self.base_dir.glob(f"*/sessions/*/*/*/{safe_id}.json"):
            try:
                path_owner = path.relative_to(self.base_dir).parts[0]
            except Exception:  # noqa: BLE001
                continue
            if path_owner != owner:
                return True
        if owner != "default":
            for legacy in (self.base_dir / "sessions" / f"{safe_id}.json", self.base_dir / f"{safe_id}.json"):
                if legacy.exists():
                    return True
        return False

    async def get(self, session_id: str, *, user_id: str | None = None) -> Session | None:
        owner = self._resolve_owner(user_id)
        path = self._find_existing_path(session_id, user_id=owner)
        if path is None or not path.exists():
            return None
        session = Session.model_validate_json(path.read_text(encoding="utf-8"))
        if user_id is not None and _sanitize_segment(session.user_id, fallback="default") != owner:
            return None
        return session

    async def save(self, session: Session) -> None:
        if not session.user_id:
            session.user_id = self.user_id
        path = self._path_for_session(session)
        tmp_path = path.with_suffix(".json.tmp")
        tmp_path.write_text(session.model_dump_json(indent=2), encoding="utf-8")
        tmp_path.replace(path)

    async def list_sessions(self, *, user_id: str | None = None) -> list[Session]:
        owner = self._resolve_owner(user_id)
        root = self._sessions_root_for(owner)
        candidates: list[Path] = []
        if root.exists():
            candidates.extend(root.rglob("*.json"))

        if owner == "default":
            legacy_dir = self.base_dir / "sessions"
            if legacy_dir.exists():
                candidates.extend(legacy_dir.glob("*.json"))
            if self.base_dir.exists():
                candidates.extend(self.base_dir.glob("*.json"))

        by_id: dict[str, Session] = {}
        for file in candidates:
            try:
                session = Session.model_validate_json(file.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                continue
            if user_id is not None and _sanitize_segment(session.user_id, fallback="default") != owner:
                continue
            existing = by_id.get(session.id)
            if existing is None or session.updated_at > existing.updated_at:
                by_id[session.id] = session

        return sorted(by_id.values(), key=lambda s: s.updated_at, reverse=True)
