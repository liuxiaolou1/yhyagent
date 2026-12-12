"""统一多源联网搜索工具（SearXNG 优先 -> Tavily 降级 -> 免费兜底）与安全网页全文阅读工具。"""

from __future__ import annotations

import asyncio
import html
import ipaddress
import json
import logging
import re
import socket
import time
from collections.abc import Callable
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx

from app.domain import Tool, ToolRiskLevel, ToolSpec

logger = logging.getLogger(__name__)

_DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36 MyAgent/1.0"
)
_CGNAT_NETWORK = ipaddress.ip_network("100.64.0.0/10")
_BLOCKED_HOSTNAMES = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "metadata.google.internal",
        "metadata",
    }
)
_BLOCKED_HOST_SUFFIXES = (".localhost", ".local", ".internal", ".home.arpa")
_REDIRECT_STATUS_CODES = frozenset({301, 302, 303, 307, 308})
_MAX_REDIRECTS = 5
_MIN_DIRECT_CONTENT_CHARS = 120
_SNIPPET_MAX_CHARS = 600
_FETCH_CACHE_TTL_SECONDS = 600


class _TTLCache:
    """轻量进程内 TTL 缓存，带容量上限防止内存无限增长。"""

    def __init__(self, ttl_seconds: float, *, max_entries: int = 256) -> None:
        self._ttl_seconds = max(0.0, float(ttl_seconds))
        self._max_entries = max(16, int(max_entries))
        self._store: dict[Any, tuple[float, Any]] = {}

    def get(self, key: Any) -> Any | None:
        if self._ttl_seconds <= 0:
            return None
        entry = self._store.get(key)
        if entry is None:
            return None
        expires_at, value = entry
        if time.monotonic() >= expires_at:
            self._store.pop(key, None)
            return None
        return value

    def set(self, key: Any, value: Any) -> None:
        if self._ttl_seconds <= 0:
            return
        now = time.monotonic()
        if len(self._store) >= self._max_entries:
            expired = [k for k, (exp, _) in self._store.items() if now >= exp]
            for k in expired:
                self._store.pop(k, None)
            if len(self._store) >= self._max_entries:
                oldest_key = min(self._store.items(), key=lambda item: item[1][0])[0]
                self._store.pop(oldest_key, None)
        self._store[key] = (now + self._ttl_seconds, value)

    def clear(self) -> None:
        self._store.clear()


def _clean_whitespace(text: str) -> str:
    if not text:
        return ""
    lines = [re.sub(r"[ \t\r\f\v]+", " ", line).strip() for line in text.splitlines()]
    cleaned: list[str] = []
    blank_streak = 0
    for line in lines:
        if not line:
            blank_streak += 1
            if blank_streak <= 1 and cleaned:
                cleaned.append("")
        else:
            blank_streak = 0
            cleaned.append(line)
    return "\n".join(cleaned).strip()


def _assert_public_ip(ip_str: str) -> None:
    """校验单个 IP 是否为公网可路由地址，拒绝回环/私网/链路本地/元数据等敏感地址。"""
    ip_obj = ipaddress.ip_address(ip_str)
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        _assert_public_ip(str(ip_obj.ipv4_mapped))
        return

    if ip_obj.is_loopback:
        raise ValueError(f"SSRF 防护拦截：禁止访问回环地址 ({ip_str})")
    if ip_obj.is_private:
        raise ValueError(f"SSRF 防护拦截：禁止访问私有内网地址 ({ip_str})")
    if ip_obj.is_link_local:
        raise ValueError(f"SSRF 防护拦截：禁止访问链路本地/元数据地址 ({ip_str})")
    if ip_obj.is_unspecified or ip_obj.is_multicast or ip_obj.is_reserved:
        raise ValueError(f"SSRF 防护拦截：禁止访问保留或不可路由地址 ({ip_str})")
    if isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in _CGNAT_NETWORK:
        raise ValueError(f"SSRF 防护拦截：禁止访问内网共享地址段 ({ip_str})")
    if not ip_obj.is_global:
        raise ValueError(f"SSRF 防护拦截：禁止访问非公网地址 ({ip_str})")


def _resolve_host_ips_sync(hostname: str, port: int) -> list[str]:
    infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    ips: list[str] = []
    for _, _, _, _, sockaddr in infos:
        addr = sockaddr[0]
        if addr and addr not in ips:
            ips.append(addr)
    return ips


async def validate_public_url_async(
    url: str,
    *,
    resolver: Callable[[str, int], list[str]] | None = None,
) -> str:
    """严格校验 URL 协议与目标 IP，阻断 SSRF（含内网、回环、元数据及非 HTTP 协议）。"""
    raw = (url or "").strip()
    if not raw:
        raise ValueError("URL 不能为空")

    parsed = urlsplit(raw)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"SSRF 防护拦截：仅允许 http/https 协议，拒绝 `{scheme or 'unknown'}://`")
    if parsed.username or parsed.password:
        raise ValueError("SSRF 防护拦截：禁止在 URL 中内嵌认证信息")

    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        raise ValueError("URL 缺少有效主机名")

    if hostname in _BLOCKED_HOSTNAMES or any(hostname.endswith(sfx) for sfx in _BLOCKED_HOST_SUFFIXES):
        raise ValueError(f"SSRF 防护拦截：禁止访问本地或内网主机 ({hostname})")

    port = parsed.port or (443 if scheme == "https" else 80)

    # 1. 若 hostname 本身是 IP 字面量，直接校验
    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        # 2. 否则执行 DNS 解析，校验全部解析到的 IP
        try:
            if resolver is not None:
                ips = resolver(hostname, port)
            else:
                ips = await asyncio.to_thread(_resolve_host_ips_sync, hostname, port)
        except Exception as exc:  # noqa: BLE001
            raise ValueError(f"域名解析失败 ({hostname}): {exc}") from exc

        if not ips:
            raise ValueError(f"域名未解析到有效 IP ({hostname})")
        for ip_str in ips:
            _assert_public_ip(ip_str)
    else:
        _assert_public_ip(hostname)

    return raw


def _is_loopback_base_url(base_url: str) -> bool:
    try:
        host = (urlsplit(base_url).hostname or "").strip().lower()
    except Exception:  # noqa: BLE001
        return False
    if host in ("localhost", "127.0.0.1", "::1"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class _SimpleHTMLTextExtractor(HTMLParser):
    """零依赖 HTML 正文提取器：剔除 script/style/nav/footer 等噪音并保留段落结构。"""

    _SKIP_TAGS = frozenset(
        {"script", "style", "nav", "footer", "header", "aside", "noscript", "svg", "iframe", "template"}
    )
    _BLOCK_TAGS = frozenset(
        {"p", "div", "section", "article", "main", "h1", "h2", "h3", "h4", "h5", "h6", "li", "tr", "br", "pre", "blockquote"}
    )

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._in_title = False
        self._title_parts: list[str] = []
        self._text_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        if lower in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        if lower == "title":
            self._in_title = True
        elif lower in self._BLOCK_TAGS:
            self._text_parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower in self._SKIP_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if lower == "title":
            self._in_title = False
        elif self._skip_depth == 0 and lower in self._BLOCK_TAGS:
            self._text_parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if self._in_title:
            self._title_parts.append(data)
        else:
            self._text_parts.append(data)

    @property
    def title(self) -> str:
        return _clean_whitespace("".join(self._title_parts))

    @property
    def text(self) -> str:
        return _clean_whitespace("".join(self._text_parts))


def _extract_title_regex(raw_html: str) -> str:
    match = re.search(r"<title[^>]*>(.*?)</title>", raw_html, flags=re.IGNORECASE | re.DOTALL)
    if not match:
        return ""
    return _clean_whitespace(html.unescape(match.group(1)))


def extract_html_content(raw_html: str, *, url: str = "") -> tuple[str, str, str]:
    """从 HTML 提取 (title, clean_text, method)：优先 trafilatura -> beautifulsoup4 -> html.parser。"""
    title = _extract_title_regex(raw_html)

    # 1. 优先尝试 trafilatura（可选依赖）
    try:
        import trafilatura  # type: ignore[import-not-found]

        extracted = trafilatura.extract(
            raw_html,
            url=url or None,
            include_comments=False,
            include_tables=True,
            no_fallback=False,
        )
        if extracted and _clean_whitespace(extracted):
            return title, _clean_whitespace(extracted), "trafilatura"
    except Exception:  # noqa: BLE001
        pass

    # 2. 其次尝试 beautifulsoup4（可选依赖）
    try:
        from bs4 import BeautifulSoup  # type: ignore[import-not-found]

        soup = BeautifulSoup(raw_html, "html.parser")
        if not title and soup.title and soup.title.string:
            title = _clean_whitespace(soup.title.string)
        for tag in soup(["script", "style", "nav", "footer", "header", "aside", "noscript", "svg", "iframe"]):
            tag.decompose()
        main_node = soup.find("article") or soup.find("main") or soup.body or soup
        extracted_bs = _clean_whitespace(main_node.get_text("\n"))
        if extracted_bs:
            return title, extracted_bs, "beautifulsoup4"
    except Exception:  # noqa: BLE001
        pass

    # 3. 优雅降级到 Python 标准库 html.parser
    parser = _SimpleHTMLTextExtractor()
    parser.feed(raw_html)
    parser.close()
    return title or parser.title, parser.text, "html_parser"


def _parse_jina_markdown(text: str) -> tuple[str, str]:
    """解析 r.jina.ai 返回的 Markdown，提取标题与主体文本。"""
    cleaned = text.strip()
    title = ""
    for line in cleaned.splitlines()[:10]:
        if line.lower().startswith("title:"):
            title = line.split(":", 1)[1].strip()
            break
    marker = "Markdown Content:"
    idx = cleaned.find(marker)
    body = cleaned[idx + len(marker) :].strip() if idx >= 0 else cleaned
    return title, _clean_whitespace(body)


def _search_via_ddgs_sync(query: str, max_results: int) -> list[dict[str, str]]:
    """可选免费无 Key 兜底：若安装了 ddgs / duckduckgo_search 则调用，否则抛出 RuntimeError。"""
    ddgs_cls = None
    try:
        from ddgs import DDGS  # type: ignore[import-not-found]

        ddgs_cls = DDGS
    except ImportError:
        try:
            from duckduckgo_search import DDGS  # type: ignore[import-not-found]

            ddgs_cls = DDGS
        except ImportError as exc:
            raise RuntimeError("未安装可选免费兜底库 ddgs/duckduckgo_search") from exc

    rows: list[dict[str, str]] = []
    with ddgs_cls() as ddgs:
        for item in ddgs.text(query, max_results=max_results) or []:
            rows.append(
                {
                    "title": str(item.get("title", "")).strip(),
                    "url": str(item.get("href") or item.get("url") or "").strip(),
                    "content": _clean_whitespace(str(item.get("body") or item.get("content") or ""))[:_SNIPPET_MAX_CHARS],
                    "engine": "duckduckgo",
                    "source": "ddgs",
                }
            )
    return rows


class WebSearchTool(Tool):
    """统一多源联网搜索工具：SearXNG 优先 -> Tavily 自动降级 -> 免费兜底 + 短时内存缓存。"""

    def __init__(
        self,
        *,
        searxng_base_url: str = "",
        tavily_api_key: str = "",
        timeout: float = 15.0,
        cache_ttl: int = 900,
        enable_ddgs_fallback: bool = True,
        transport: httpx.AsyncBaseTransport | None = None,
        ddgs_fallback: Callable[[str, int], list[dict[str, str]]] | None = None,
    ) -> None:
        self._searxng_base_url = (searxng_base_url or "").strip().rstrip("/")
        self._tavily_api_key = (tavily_api_key or "").strip()
        self._timeout = max(1.0, float(timeout))
        self._cache = _TTLCache(cache_ttl, max_entries=256)
        self._enable_ddgs_fallback = enable_ddgs_fallback
        self._transport = transport
        self._ddgs_fallback = ddgs_fallback

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="web_search",
            description=(
                "联网搜索最新资料、新闻与技术文档（多源自动降级并内置缓存），返回标题、URL 与摘要。"
                "如需深读某条结果的完整网页正文与细节，请配合调用 fetch_webpage(url)。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "搜索关键词或问题"},
                    "max_results": {
                        "type": "integer",
                        "description": "返回条数（1-8，默认 5）",
                        "default": 5,
                    },
                    "language": {
                        "type": "string",
                        "description": "可选语言过滤，例如 zh-CN、en-US、all（默认 all）",
                        "default": "all",
                    },
                    "categories": {
                        "type": "string",
                        "description": "可选搜索分类，优先使用默认 general（仅在确需细分时可选 news、it）",
                        "default": "general",
                    },
                },
                "required": ["query"],
            },
            risk_level=ToolRiskLevel.SAFE,
        )

    def _build_client(self, *, bypass_env_proxy: bool = False) -> httpx.AsyncClient:
        kwargs: dict[str, Any] = {
            "timeout": self._timeout,
            "headers": {"User-Agent": _DEFAULT_USER_AGENT},
        }
        if bypass_env_proxy:
            kwargs["trust_env"] = False
        if self._transport is not None:
            kwargs["transport"] = self._transport
        return httpx.AsyncClient(**kwargs)

    async def _query_searxng_once(
        self,
        client: httpx.AsyncClient,
        query: str,
        *,
        max_results: int,
        language: str,
        categories: str,
    ) -> list[dict[str, str]]:
        params: dict[str, Any] = {
            "q": query,
            "format": "json",
            "categories": categories or "general",
        }
        if language and language.lower() != "all":
            params["language"] = language

        resp = await client.get(f"{self._searxng_base_url}/search", params=params)
        resp.raise_for_status()
        data = resp.json()

        raw_results = data.get("results") or []
        items: list[dict[str, str]] = []
        seen_urls: set[str] = set()
        for r in raw_results:
            url = str(r.get("url") or "").strip()
            if not url or url in seen_urls:
                continue
            seen_urls.add(url)
            engine = str(r.get("engine") or "").strip()
            if not engine:
                engines = r.get("engines") or []
                if isinstance(engines, list):
                    engine = ",".join(str(e) for e in engines if e)
            items.append(
                {
                    "title": _clean_whitespace(str(r.get("title") or "")),
                    "url": url,
                    "content": _clean_whitespace(str(r.get("content") or r.get("snippet") or ""))[:_SNIPPET_MAX_CHARS],
                    "engine": engine or "searxng",
                    "source": "searxng",
                }
            )
            if len(items) >= max_results:
                break
        return items

    async def _search_searxng(
        self,
        query: str,
        *,
        max_results: int,
        language: str,
        categories: str,
    ) -> list[dict[str, str]]:
        norm_cat = (categories or "general").strip() or "general"
        norm_lang = (language or "all").strip() or "all"

        attempts: list[tuple[str, str]] = [(norm_cat, norm_lang)]
        if norm_cat.lower() != "general":
            attempts.append(("general", norm_lang))
        if norm_lang.lower() != "all":
            attempts.append(("general", "all"))

        bypass_proxy = _is_loopback_base_url(self._searxng_base_url)
        async with self._build_client(bypass_env_proxy=bypass_proxy) as client:
            for idx, (cat, lang) in enumerate(attempts):
                items = await self._query_searxng_once(
                    client,
                    query,
                    max_results=max_results,
                    language=lang,
                    categories=cat,
                )
                if items:
                    if idx > 0:
                        logger.info(
                            "[web_search] SearXNG 分类回退成功 (%s/%s -> %s/%s，命中 %d 条)",
                            norm_cat,
                            norm_lang,
                            cat,
                            lang,
                            len(items),
                        )
                    return items

        raise RuntimeError("SearXNG 未返回有效搜索结果")

    async def _search_tavily(self, query: str, *, max_results: int) -> list[dict[str, str]]:
        async with self._build_client() as client:
            resp = await client.post(
                "https://api.tavily.com/search",
                json={
                    "api_key": self._tavily_api_key,
                    "query": query,
                    "max_results": max_results,
                },
            )
            if resp.status_code in (429, 432):
                raise RuntimeError(f"Tavily 额度受限或已耗尽 (HTTP {resp.status_code})")
            resp.raise_for_status()
            data = resp.json()

        items: list[dict[str, str]] = []
        for r in data.get("results") or []:
            url = str(r.get("url") or "").strip()
            if not url:
                continue
            items.append(
                {
                    "title": _clean_whitespace(str(r.get("title") or "")),
                    "url": url,
                    "content": _clean_whitespace(str(r.get("content") or ""))[:_SNIPPET_MAX_CHARS],
                    "engine": "tavily",
                    "source": "tavily",
                }
            )
            if len(items) >= max_results:
                break
        if not items:
            raise RuntimeError("Tavily 未返回有效搜索结果")
        return items

    async def _search_fallback(self, query: str, *, max_results: int) -> list[dict[str, str]]:
        fn = self._ddgs_fallback or _search_via_ddgs_sync
        rows = await asyncio.to_thread(fn, query, max_results)
        items: list[dict[str, str]] = []
        for r in rows or []:
            url = str(r.get("url") or "").strip()
            if not url:
                continue
            items.append(
                {
                    "title": _clean_whitespace(str(r.get("title") or "")),
                    "url": url,
                    "content": _clean_whitespace(str(r.get("content") or ""))[:_SNIPPET_MAX_CHARS],
                    "engine": str(r.get("engine") or "duckduckgo"),
                    "source": str(r.get("source") or "ddgs"),
                }
            )
            if len(items) >= max_results:
                break
        if not items:
            raise RuntimeError("免费兜底搜索未返回结果")
        return items

    async def execute(self, arguments: dict[str, Any]) -> str:
        query = str(arguments.get("query", "")).strip()
        if not query:
            raise ValueError("query 不能为空")

        raw_max = arguments.get("max_results", 5)
        max_results = max(1, min(int(raw_max if raw_max is not None else 5), 8))
        language = str(arguments.get("language", "all") or "all").strip()
        categories = str(arguments.get("categories", "general") or "general").strip()

        cache_key = (query, max_results, language.lower(), categories.lower())
        cached_payload = self._cache.get(cache_key)
        if cached_payload is not None:
            payload = dict(cached_payload)
            payload["cached"] = True
            return json.dumps(payload, ensure_ascii=False)

        errors: list[str] = []
        results: list[dict[str, str]] = []
        source_used = "none"

        # 1. 优先走自建 SearXNG
        if self._searxng_base_url:
            try:
                results = await self._search_searxng(
                    query,
                    max_results=max_results,
                    language=language,
                    categories=categories,
                )
                source_used = "searxng"
            except Exception as exc:  # noqa: BLE001
                logger.warning("[web_search] SearXNG 检索失败，准备降级: %s", exc)
                errors.append(f"searxng: {exc}")

        # 2. 自动降级到 Tavily
        if not results and self._tavily_api_key:
            try:
                results = await self._search_tavily(query, max_results=max_results)
                source_used = "tavily"
            except Exception as exc:  # noqa: BLE001
                logger.warning("[web_search] Tavily 检索失败，准备降级: %s", exc)
                errors.append(f"tavily: {exc}")

        # 3. 自动降级到免费无 Key 兜底（ddgs）
        if not results and (self._enable_ddgs_fallback or self._ddgs_fallback is not None):
            try:
                results = await self._search_fallback(query, max_results=max_results)
                source_used = results[0].get("source", "ddgs") if results else "ddgs"
            except Exception as exc:  # noqa: BLE001
                logger.info("[web_search] 免费兜底搜索不可用: %s", exc)
                errors.append(f"fallback: {exc}")

        if not results:
            return json.dumps(
                {
                    "query": query,
                    "source": "none",
                    "cached": False,
                    "count": 0,
                    "results": [],
                    "error": "所有可用搜索源均调用失败，请稍后重试或检查 SearXNG / 网络配置。",
                    "details": errors,
                },
                ensure_ascii=False,
            )

        payload = {
            "query": query,
            "source": source_used,
            "cached": False,
            "count": len(results),
            "results": results,
            "hint": "如需阅读某条链接的完整正文细节，请调用 fetch_webpage(url)。",
        }
        self._cache.set(cache_key, payload)
        return json.dumps(payload, ensure_ascii=False)


class TavilySearchTool(WebSearchTool):
    """向后兼容别名：保留旧导入名 TavilySearchTool，内部复用统一多源 WebSearchTool。"""

    def __init__(self, api_key: str, timeout: float = 20.0) -> None:
        super().__init__(
            searxng_base_url="",
            tavily_api_key=api_key,
            timeout=timeout,
            enable_ddgs_fallback=False,
        )


@dataclass
class _FetchedPage:
    url: str
    final_url: str
    title: str
    text: str
    extract_method: str
    truncated_download: bool = False


class FetchWebpageTool(Tool):
    """安全只读网页全文阅读工具：严格 SSRF 防护 + 正文清洗 + Jina 免费兜底 + 10 分钟分页缓存。"""

    def __init__(
        self,
        *,
        timeout: float = 15.0,
        max_bytes: int = 2 * 1024 * 1024,
        jina_reader_enabled: bool = True,
        cache_ttl: int = _FETCH_CACHE_TTL_SECONDS,
        transport: httpx.AsyncBaseTransport | None = None,
        dns_resolver: Callable[[str, int], list[str]] | None = None,
    ) -> None:
        self._timeout = max(1.0, float(timeout))
        self._max_bytes = max(4096, int(max_bytes))
        self._jina_reader_enabled = bool(jina_reader_enabled)
        self._cache = _TTLCache(cache_ttl, max_entries=128)
        self._transport = transport
        self._dns_resolver = dns_resolver

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="fetch_webpage",
            description=(
                "安全只读抓取并提取指定网页的干净正文，支持通过 offset 和 limit 分页阅读长网页。"
                "通常配合 web_search 使用，用于深读搜索结果中的具体文档、博客或公告全文。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "要抓取的公网 http:// 或 https:// 网页地址",
                    },
                    "offset": {
                        "type": "integer",
                        "description": "起始字符偏移量（默认 0）",
                        "default": 0,
                    },
                    "limit": {
                        "type": "integer",
                        "description": "本次最多返回的字符数（1-12000，默认 6000）",
                        "default": 6000,
                    },
                },
                "required": ["url"],
            },
            risk_level=ToolRiskLevel.SAFE,
        )

    def _build_client(self) -> httpx.AsyncClient:
        kwargs: dict[str, Any] = {
            "timeout": self._timeout,
            "follow_redirects": False,
            "headers": {
                "User-Agent": _DEFAULT_USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,text/plain,application/json;q=0.9,*/*;q=0.5",
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            },
        }
        if self._transport is not None:
            kwargs["transport"] = self._transport
        return httpx.AsyncClient(**kwargs)

    async def _stream_read_limited(self, resp: httpx.Response) -> tuple[bytes, bool]:
        content_length_raw = resp.headers.get("content-length", "").strip()
        if content_length_raw.isdigit() and int(content_length_raw) > self._max_bytes * 4:
            raise ValueError(
                f"目标响应体积过大 ({int(content_length_raw)} bytes)，超过允许上限 ({self._max_bytes} bytes)"
            )

        chunks: list[bytes] = []
        total = 0
        truncated = False
        async for chunk in resp.aiter_bytes():
            if not chunk:
                continue
            remaining = self._max_bytes - total
            if len(chunk) > remaining:
                if remaining > 0:
                    chunks.append(chunk[:remaining])
                    total += remaining
                truncated = True
                break
            chunks.append(chunk)
            total += len(chunk)
            if total >= self._max_bytes:
                truncated = True
                break
        return b"".join(chunks), truncated

    async def _fetch_direct(self, url: str) -> _FetchedPage:
        current_url = await validate_public_url_async(url, resolver=self._dns_resolver)

        async with self._build_client() as client:
            for hop in range(_MAX_REDIRECTS + 1):
                async with client.stream("GET", current_url) as resp:
                    if resp.status_code in _REDIRECT_STATUS_CODES:
                        location = resp.headers.get("location", "").strip()
                        if not location:
                            raise RuntimeError(f"网页返回重定向 ({resp.status_code}) 但缺少 Location 头")
                        if hop >= _MAX_REDIRECTS:
                            raise RuntimeError(f"网页重定向次数过多（超过 {_MAX_REDIRECTS} 次）")
                        next_url = urljoin(current_url, location)
                        current_url = await validate_public_url_async(next_url, resolver=self._dns_resolver)
                        continue

                    resp.raise_for_status()
                    content_type = (resp.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
                    if content_type and not (
                        content_type.startswith("text/")
                        or content_type in ("application/xhtml+xml", "application/json", "application/xml", "application/rss+xml", "application/atom+xml")
                    ):
                        raise ValueError(f"暂不支持抓取非文本二进制内容 ({content_type})")

                    raw_bytes, truncated = await self._stream_read_limited(resp)
                    encoding = resp.encoding or "utf-8"
                    try:
                        decoded = raw_bytes.decode(encoding, errors="replace")
                    except LookupError:
                        decoded = raw_bytes.decode("utf-8", errors="replace")

                    if content_type in ("text/plain", "text/markdown", "application/json"):
                        text = _clean_whitespace(decoded)
                        return _FetchedPage(
                            url=url,
                            final_url=current_url,
                            title="",
                            text=text,
                            extract_method="plain_text",
                            truncated_download=truncated,
                        )

                    title, text, method = extract_html_content(decoded, url=current_url)
                    return _FetchedPage(
                        url=url,
                        final_url=current_url,
                        title=title,
                        text=text,
                        extract_method=method,
                        truncated_download=truncated,
                    )

        raise RuntimeError("网页抓取未获得有效响应")

    async def _fetch_via_jina(self, target_url: str) -> _FetchedPage:
        jina_url = f"https://r.jina.ai/{target_url}"
        async with self._build_client() as client:
            async with client.stream("GET", jina_url, headers={"Accept": "text/plain, text/markdown"}) as resp:
                resp.raise_for_status()
                raw_bytes, truncated = await self._stream_read_limited(resp)
                decoded = raw_bytes.decode("utf-8", errors="replace")
                title, body = _parse_jina_markdown(decoded)
                return _FetchedPage(
                    url=target_url,
                    final_url=target_url,
                    title=title,
                    text=body,
                    extract_method="jina_reader",
                    truncated_download=truncated,
                )

    async def execute(self, arguments: dict[str, Any]) -> str:
        raw_url = str(arguments.get("url", "")).strip()
        validated_url = await validate_public_url_async(raw_url, resolver=self._dns_resolver)

        offset = max(0, int(arguments.get("offset", 0) or 0))
        limit = max(1, min(int(arguments.get("limit", 6000) or 6000), 12000))

        cached_page: _FetchedPage | None = self._cache.get(validated_url)
        from_cache = cached_page is not None

        if cached_page is None:
            direct_page: _FetchedPage | None = None
            direct_error: Exception | None = None
            try:
                direct_page = await self._fetch_direct(validated_url)
            except ValueError:
                # SSRF 防护、非文本二进制拒绝或超大响应拒绝直接向上抛出，不绕道 Jina
                raise
            except Exception as exc:  # noqa: BLE001
                direct_error = exc
                logger.info("[fetch_webpage] 直连抓取失败 (%s): %s", validated_url, exc)

            page = direct_page
            needs_jina = self._jina_reader_enabled and (
                page is None or len(page.text.strip()) < _MIN_DIRECT_CONTENT_CHARS
            )
            if needs_jina:
                target_for_jina = page.final_url if page is not None else validated_url
                try:
                    jina_page = await self._fetch_via_jina(target_for_jina)
                    if jina_page.text and (page is None or len(jina_page.text) > len(page.text)):
                        if not jina_page.title and page is not None:
                            jina_page.title = page.title
                        page = jina_page
                except Exception as exc:  # noqa: BLE001
                    logger.info("[fetch_webpage] Jina Reader 兜底失败 (%s): %s", target_for_jina, exc)

            if page is None:
                err_type = type(direct_error).__name__ if direct_error is not None else "Error"
                err_msg = str(direct_error).strip() if direct_error is not None else ""
                raise RuntimeError(f"网页抓取失败 ({err_type}): {err_msg or '连接超时或目标站点不可达'}")

            cached_page = page
            if cached_page.text:
                self._cache.set(validated_url, cached_page)

        full_text = cached_page.text
        total_chars = len(full_text)
        chunk = full_text[offset : offset + limit]
        has_more = (offset + len(chunk)) < total_chars

        return json.dumps(
            {
                "url": cached_page.url,
                "final_url": cached_page.final_url,
                "title": cached_page.title,
                "extract_method": cached_page.extract_method,
                "cached": from_cache,
                "truncated_download": cached_page.truncated_download,
                "total_chars": total_chars,
                "offset": offset,
                "limit": limit,
                "returned_chars": len(chunk),
                "has_more": has_more,
                "next_offset": offset + len(chunk) if has_more else total_chars,
                "content": chunk,
            },
            ensure_ascii=False,
        )
