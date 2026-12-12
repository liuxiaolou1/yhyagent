"""轻量无外部依赖的滑动窗口 IP 限流器，保护认证与验证码接口防公网暴力刷屏。"""

from __future__ import annotations

import math
import time
from collections import deque

from fastapi import Request

TRUSTED_PROXY_HOSTS = frozenset({"127.0.0.1", "::1", "localhost", "testclient"})


def extract_client_ip(request: Request) -> str:
    """提取真实客户端 IP：仅当直连来自本机可信反代（如 cloudflared）时信任转发头，防止局域网伪造。"""
    direct_host = (request.client.host if request.client else "") or "unknown"
    if direct_host in TRUSTED_PROXY_HOSTS:
        cf_ip = (request.headers.get("cf-connecting-ip") or "").strip()
        if cf_ip:
            return cf_ip[:64]
        xff = (request.headers.get("x-forwarded-for") or "").strip()
        if xff:
            first_hop = xff.split(",", 1)[0].strip()
            if first_hop:
                return first_hop[:64]
    return direct_host[:64]


class SlidingWindowRateLimiter:
    """按 (bucket, client_ip) 统计滑动窗口请求次数，自带内存上限清理以防扫描耗尽内存。"""

    def __init__(
        self,
        *,
        window_seconds: int = 60,
        bucket_limits: dict[str, int] | None = None,
        max_keys: int = 4096,
    ) -> None:
        self.window_seconds = max(1, int(window_seconds))
        self.bucket_limits: dict[str, int] = dict(bucket_limits or {"code": 6, "submit": 20})
        self.max_keys = max(64, int(max_keys))
        self._hits: dict[tuple[str, str], deque[float]] = {}

    def check(self, *, bucket: str, client_ip: str, now: float | None = None) -> tuple[bool, int]:
        """校验并记录一次请求；返回 `(allowed, retry_after_seconds)`。"""
        limit = self.bucket_limits.get(bucket)
        if limit is None or limit <= 0:
            return True, 0

        ts = time.monotonic() if now is None else float(now)
        cutoff = ts - self.window_seconds
        key = (bucket, client_ip)

        if len(self._hits) >= self.max_keys and key not in self._hits:
            self._prune(cutoff)

        q = self._hits.get(key)
        if q is None:
            q = deque()
            self._hits[key] = q

        while q and q[0] <= cutoff:
            q.popleft()

        if len(q) >= limit:
            retry_after = max(1, int(math.ceil(q[0] + self.window_seconds - ts)))
            return False, retry_after

        q.append(ts)
        return True, 0

    def _prune(self, cutoff: float) -> None:
        stale_keys = []
        for key, q in self._hits.items():
            while q and q[0] <= cutoff:
                q.popleft()
            if not q:
                stale_keys.append(key)
        for key in stale_keys:
            self._hits.pop(key, None)
        # 极端分布式扫描场景下兜底淘汰最老的一批 key，避免内存无限增长
        if len(self._hits) >= self.max_keys:
            drop_count = max(1, len(self._hits) // 4)
            for key in list(self._hits.keys())[:drop_count]:
                self._hits.pop(key, None)
