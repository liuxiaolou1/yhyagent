"""应用层会话实时引导队列（SessionSteerBroker）。

参照 ApprovalBroker 的按 `(user_id, session_id)` 强隔离设计，
为运行中的流式会话提供轻量、线程安全的内存插话队列：
- 仅在会话处于活跃运行态（register_active）时允许入队；
- 严格绑定 user_id，防止跨用户注入或撤回；
- 会话结束/取消/异常退出时通过 unregister_active 原子清空，避免幽灵消息残留到下一轮。
"""

from __future__ import annotations

import threading
import uuid
from collections.abc import Iterable
from datetime import datetime, timezone

from pydantic import BaseModel, Field


class SteerMessage(BaseModel):
    """单条待注入的实时引导消息。"""

    id: str = Field(default_factory=lambda: f"str_{uuid.uuid4().hex[:12]}")
    user_id: str
    session_id: str
    message: str
    file_ids: list[str] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class SessionSteerBroker:
    """进程内多会话实时引导队列协调器（按 `(user_id, session_id)` 隔离）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active: set[tuple[str, str]] = set()
        self._queues: dict[tuple[str, str], list[SteerMessage]] = {}

    @staticmethod
    def _key(user_id: str, session_id: str) -> tuple[str, str]:
        clean_uid = (user_id or "default").strip() or "default"
        clean_sid = (session_id or "").strip()
        return clean_uid, clean_sid

    def is_active(self, user_id: str, session_id: str) -> bool:
        """判断指定用户的指定会话当前是否正处于流式运行态。"""
        key = self._key(user_id, session_id)
        if not key[1]:
            return False
        with self._lock:
            return key in self._active

    def register_active(self, user_id: str, session_id: str) -> None:
        """在流式任务开始时注册活跃态（幂等，不覆盖本次活跃期内已入队消息）。"""
        key = self._key(user_id, session_id)
        if not key[1]:
            return
        with self._lock:
            if key not in self._active:
                self._active.add(key)
                self._queues[key] = []

    def unregister_active(self, user_id: str, session_id: str) -> list[SteerMessage]:
        """在流式任务结束/取消/异常退出时注销活跃态，并返回未被消费的剩余消息。"""
        key = self._key(user_id, session_id)
        if not key[1]:
            return []
        with self._lock:
            self._active.discard(key)
            return self._queues.pop(key, [])

    def enqueue(
        self,
        user_id: str,
        session_id: str,
        message: str,
        file_ids: Iterable[str] = (),
    ) -> SteerMessage | None:
        """仅当目标会话处于活跃运行态时入队并返回 SteerMessage；否则返回 None。"""
        key = self._key(user_id, session_id)
        if not key[1]:
            return None
        clean_file_ids: list[str] = []
        seen: set[str] = set()
        for raw in file_ids:
            fid = str(raw or "").strip()
            if fid and fid not in seen:
                seen.add(fid)
                clean_file_ids.append(fid)

        with self._lock:
            if key not in self._active:
                return None
            item = SteerMessage(
                user_id=key[0],
                session_id=key[1],
                message=message,
                file_ids=clean_file_ids,
            )
            self._queues.setdefault(key, []).append(item)
            return item

    def cancel(self, user_id: str, session_id: str, steer_id: str) -> bool:
        """在消息被消费前允许撤回；仅匹配归属 user_id 与 session_id 的队列项。"""
        key = self._key(user_id, session_id)
        target_id = (steer_id or "").strip()
        if not key[1] or not target_id:
            return False
        with self._lock:
            queue = self._queues.get(key)
            if not queue:
                return False
            for idx, item in enumerate(queue):
                if item.id == target_id:
                    queue.pop(idx)
                    return True
            return False

    def drain(self, user_id: str, session_id: str) -> list[SteerMessage]:
        """原子取出并清空当前全部待注入引导消息（保持 FIFO 顺序）。"""
        key = self._key(user_id, session_id)
        if not key[1]:
            return []
        with self._lock:
            queue = self._queues.get(key)
            if not queue:
                return []
            drained = list(queue)
            queue.clear()
            return drained

    def list_pending(self, user_id: str, session_id: str) -> list[SteerMessage]:
        """查询当前排队列表快照（不消费，便于前端切回会话时恢复队列展示）。"""
        key = self._key(user_id, session_id)
        if not key[1]:
            return []
        with self._lock:
            return list(self._queues.get(key, ()))
