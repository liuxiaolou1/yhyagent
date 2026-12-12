"""侧边问答分支存储适配器（按用户 + 日期单独落盘，与主会话 sessions/ 完全隔离）。

默认目录结构：
    .data/<user_id>/side_chats/YYYY/MM/DD/<side_id>.json
"""

from __future__ import annotations

from pathlib import Path

from app.domain import SideChat


def _sanitize_segment(raw: str, *, fallback: str = "") -> str:
    safe = "".join(ch for ch in raw if ch.isalnum() or ch in ("-", "_"))
    return safe or fallback


class InMemorySideChatStore:
    """内存侧边问答分支存储（适合单元测试与 --storage memory，支持多用户隔离）。"""

    def __init__(self, *, user_id: str = "default") -> None:
        self.user_id = _sanitize_segment(user_id, fallback="default")
        self._items: dict[tuple[str, str], SideChat] = {}

    def _resolve_owner(self, user_id: str | None = None) -> str:
        return _sanitize_segment(user_id or self.user_id, fallback=self.user_id)

    async def exists_for_other_user(self, side_id: str, *, user_id: str) -> bool:
        owner = self._resolve_owner(user_id)
        return any(sid == side_id and uid != owner for uid, sid in self._items)

    async def get(self, side_id: str, *, user_id: str | None = None) -> SideChat | None:
        if user_id is not None:
            owner = self._resolve_owner(user_id)
            item = self._items.get((owner, side_id))
            return item.model_copy(deep=True) if item else None

        default_hit = self._items.get((self.user_id, side_id))
        if default_hit is not None:
            return default_hit.model_copy(deep=True)
        matched = [item for (_, sid), item in self._items.items() if sid == side_id]
        if not matched:
            return None
        matched.sort(key=lambda s: s.updated_at, reverse=True)
        return matched[0].model_copy(deep=True)

    async def save(self, side_chat: SideChat) -> None:
        owner = self._resolve_owner(side_chat.user_id)
        if not side_chat.user_id:
            side_chat.user_id = owner
        self._items[(owner, side_chat.id)] = side_chat.model_copy(deep=True)

    async def list_by_parent(self, parent_session_id: str, *, user_id: str | None = None) -> list[SideChat]:
        owner = self._resolve_owner(user_id) if user_id is not None else None
        matched = [
            item.model_copy(deep=True)
            for (uid, _), item in self._items.items()
            if item.parent_session_id == parent_session_id and (owner is None or uid == owner)
        ]
        matched.sort(key=lambda s: s.updated_at, reverse=True)
        return matched

    async def delete(self, side_id: str, *, user_id: str | None = None) -> bool:
        if user_id is not None:
            owner = self._resolve_owner(user_id)
            return self._items.pop((owner, side_id), None) is not None
        for key in list(self._items.keys()):
            if key[1] == side_id:
                del self._items[key]
                return True
        return False


class JsonFileSideChatStore:
    """本地 JSON 文件侧边问答分支存储：.data/<user_id>/side_chats/YYYY/MM/DD/<side_id>.json。"""

    def __init__(self, base_dir: Path | str = Path(".data"), *, user_id: str = "default") -> None:
        self.base_dir = Path(base_dir)
        self.user_id = _sanitize_segment(user_id, fallback="default")
        self.side_chats_root.mkdir(parents=True, exist_ok=True)

    @property
    def side_chats_root(self) -> Path:
        return self._side_chats_root_for(self.user_id)

    def _resolve_owner(self, user_id: str | None = None) -> str:
        return _sanitize_segment(user_id or self.user_id, fallback=self.user_id)

    def _side_chats_root_for(self, owner: str) -> Path:
        return self.base_dir / owner / "side_chats"

    def _safe_side_id(self, side_id: str) -> str:
        safe = _sanitize_segment(side_id)
        if not safe:
            raise ValueError(f"非法 side_id: {side_id}")
        return safe

    def _path_for(self, side_chat: SideChat) -> Path:
        safe_id = self._safe_side_id(side_chat.id)
        owner = self._resolve_owner(side_chat.user_id)
        local_dt = side_chat.created_at.astimezone()
        dated_dir = (
            self.base_dir
            / owner
            / "side_chats"
            / f"{local_dt.year:04d}"
            / f"{local_dt.month:02d}"
            / f"{local_dt.day:02d}"
        )
        dated_dir.mkdir(parents=True, exist_ok=True)
        return dated_dir / f"{safe_id}.json"

    def _find_path(self, side_id: str, *, user_id: str | None = None) -> Path | None:
        safe_id = self._safe_side_id(side_id)
        owner = self._resolve_owner(user_id)
        root = self._side_chats_root_for(owner)
        if not root.exists():
            return None
        matches = list(root.rglob(f"{safe_id}.json"))
        if not matches:
            return None
        matches.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        return matches[0]

    async def exists_for_other_user(self, side_id: str, *, user_id: str) -> bool:
        safe_id = self._safe_side_id(side_id)
        owner = self._resolve_owner(user_id)
        if not self.base_dir.exists():
            return False
        for path in self.base_dir.glob(f"*/side_chats/*/*/*/{safe_id}.json"):
            try:
                path_owner = path.relative_to(self.base_dir).parts[0]
            except Exception:  # noqa: BLE001
                continue
            if path_owner != owner:
                return True
        return False

    async def get(self, side_id: str, *, user_id: str | None = None) -> SideChat | None:
        owner = self._resolve_owner(user_id)
        path = self._find_path(side_id, user_id=owner)
        if path is None or not path.exists():
            return None
        item = SideChat.model_validate_json(path.read_text(encoding="utf-8"))
        if user_id is not None and _sanitize_segment(item.user_id, fallback="default") != owner:
            return None
        return item

    async def save(self, side_chat: SideChat) -> None:
        if not side_chat.user_id:
            side_chat.user_id = self.user_id
        path = self._path_for(side_chat)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(side_chat.model_dump_json(indent=2), encoding="utf-8")
        tmp.replace(path)

    async def list_by_parent(self, parent_session_id: str, *, user_id: str | None = None) -> list[SideChat]:
        owner = self._resolve_owner(user_id)
        root = self._side_chats_root_for(owner)
        if not root.exists():
            return []
        by_id: dict[str, SideChat] = {}
        for file in root.rglob("*.json"):
            try:
                side = SideChat.model_validate_json(file.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                continue
            if side.parent_session_id != parent_session_id:
                continue
            if user_id is not None and _sanitize_segment(side.user_id, fallback="default") != owner:
                continue
            existing = by_id.get(side.id)
            if existing is None or side.updated_at > existing.updated_at:
                by_id[side.id] = side
        return sorted(by_id.values(), key=lambda s: s.updated_at, reverse=True)

    async def delete(self, side_id: str, *, user_id: str | None = None) -> bool:
        owner = self._resolve_owner(user_id)
        path = self._find_path(side_id, user_id=owner)
        if path is None or not path.exists():
            return False
        path.unlink()
        return True
