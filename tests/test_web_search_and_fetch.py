"""离线单元测试：覆盖多源 web_search 降级与缓存、fetch_webpage 分页与兜底、SSRF 防护及 /btw 侧边可用性。"""

from __future__ import annotations

import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

import httpx

from app.adapters.review import PolicyToolReviewer
from app.adapters.storage import InMemorySessionStore, InMemorySideChatStore
from app.adapters.tools import FetchWebpageTool, TavilySearchTool, WebSearchTool, build_default_tools
from app.adapters.tools.web_search import validate_public_url_async
from app.application import AgentService
from app.config import Settings, ToolSettings
from app.domain import AgentContext, ModelResponse, ToolCall


def _public_dns(host: str, port: int) -> list[str]:
    del port
    mapping = {
        "example.com": ["93.184.216.34"],
        "docs.example.org": ["93.184.216.35"],
        "spa.example.org": ["93.184.216.36"],
        "redirect.example.org": ["93.184.216.37"],
        "huge.example.org": ["93.184.216.38"],
        "r.jina.ai": ["104.18.10.20"],
        "rebind.evil.test": ["93.184.216.34", "10.13.3.148"],
    }
    if host in mapping:
        return mapping[host]
    return ["93.184.216.34"]


class WebSearchAndFetchUnitTest(unittest.IsolatedAsyncioTestCase):
    async def test_web_search_prefers_searxng_and_uses_cache(self) -> None:
        call_log: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            call_log.append(str(request.url))
            if str(request.url).startswith("http://127.0.0.1:8088/search"):
                long_snippet = "A" * 750
                return httpx.Response(
                    200,
                    json={
                        "results": [
                            {
                                "title": "FastAPI 文档",
                                "url": "https://fastapi.tiangolo.com/",
                                "content": long_snippet,
                                "engine": "bing",
                            },
                            {
                                "title": "FastAPI 文档重复",
                                "url": "https://fastapi.tiangolo.com/",
                                "content": "duplicate should be skipped",
                                "engine": "baidu",
                            },
                            {
                                "title": "Python 官网",
                                "url": "https://www.python.org/",
                                "content": "Official Python homepage",
                                "engines": ["bing", "github"],
                            },
                        ]
                    },
                )
            return httpx.Response(500, text="unexpected upstream")

        tool = WebSearchTool(
            searxng_base_url="http://127.0.0.1:8088",
            tavily_api_key="tvly-fake-key",
            cache_ttl=900,
            transport=httpx.MockTransport(handler),
        )

        raw1 = await tool.execute({"query": "FastAPI 教程", "max_results": 5, "language": "zh-CN"})
        data1 = json.loads(raw1)
        self.assertEqual(data1["source"], "searxng")
        self.assertFalse(data1["cached"])
        self.assertEqual(data1["count"], 2)
        self.assertEqual(len(data1["results"][0]["content"]), 600)
        self.assertEqual(data1["results"][0]["engine"], "bing")
        self.assertEqual(data1["results"][1]["engine"], "bing,github")
        self.assertEqual(len(call_log), 1)
        self.assertIn("fetch_webpage", tool.spec.description)

        # 同查询命中缓存，不应重复发起 HTTP 请求
        raw2 = await tool.execute({"query": "FastAPI 教程", "max_results": 5, "language": "zh-CN"})
        data2 = json.loads(raw2)
        self.assertTrue(data2["cached"])
        self.assertEqual(data2["source"], "searxng")
        self.assertEqual(len(call_log), 1)

    async def test_web_search_searxng_empty_category_falls_back_to_general_before_tavily(self) -> None:
        requests_seen: list[tuple[str, str | None, str | None]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            cat = request.url.params.get("categories")
            lang = request.url.params.get("language")
            requests_seen.append((request.url.host or "", cat, lang))
            if request.url.host == "127.0.0.1":
                if cat in ("news", "science") or (cat == "general" and lang == "fr-FR"):
                    return httpx.Response(200, json={"results": []})
                if cat == "general" and lang == "zh-CN":
                    return httpx.Response(
                        200,
                        json={
                            "results": [
                                {
                                    "title": "今日国内头条",
                                    "url": "https://news.example.cn/today",
                                    "content": "来自 SearXNG 综合搜索的今日头条内容",
                                    "engine": "360search",
                                }
                            ]
                        },
                    )
                if cat == "general" and lang is None:
                    return httpx.Response(
                        200,
                        json={
                            "results": [
                                {
                                    "title": "Global Fallback Result",
                                    "url": "https://example.org/global",
                                    "content": "Result after dropping language filter",
                                    "engine": "quark",
                                }
                            ]
                        },
                    )
            return httpx.Response(500, text="tavily must not be called")

        tool = WebSearchTool(
            searxng_base_url="http://127.0.0.1:8088",
            tavily_api_key="tvly-fake-key",
            cache_ttl=900,
            transport=httpx.MockTransport(handler),
        )

        # 1) categories="news" 返回空 -> 自动回退到 SearXNG categories="general"，绝不消耗 Tavily
        data1 = json.loads(
            await tool.execute({"query": "今日新闻", "categories": "news", "language": "zh-CN", "max_results": 5})
        )
        self.assertEqual(data1["source"], "searxng")
        self.assertEqual(data1["count"], 1)
        self.assertEqual(data1["results"][0]["engine"], "360search")
        self.assertEqual(
            requests_seen,
            [
                ("127.0.0.1", "news", "zh-CN"),
                ("127.0.0.1", "general", "zh-CN"),
            ],
        )

        # 2) categories="science" + language="fr-FR" 均无结果 -> 继续放宽 language 到 all 命中 SearXNG
        requests_seen.clear()
        data2 = json.loads(
            await tool.execute({"query": "quantum", "categories": "science", "language": "fr-FR", "max_results": 3})
        )
        self.assertEqual(data2["source"], "searxng")
        self.assertEqual(data2["results"][0]["engine"], "quark")
        self.assertEqual(
            requests_seen,
            [
                ("127.0.0.1", "science", "fr-FR"),
                ("127.0.0.1", "general", "fr-FR"),
                ("127.0.0.1", "general", None),
            ],
        )

    async def test_web_search_falls_back_from_searxng_to_tavily_and_ddgs(self) -> None:
        tavily_status = 200
        calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request.url.host or "")
            if request.url.host == "127.0.0.1":
                return httpx.Response(502, text="searxng down")
            if request.url.host == "api.tavily.com":
                if tavily_status != 200:
                    return httpx.Response(tavily_status, json={"detail": "quota exceeded"})
                return httpx.Response(
                    200,
                    json={
                        "results": [
                            {
                                "title": "Tavily Result",
                                "url": "https://example.com/tavily",
                                "content": "Fallback content from Tavily",
                            }
                        ]
                    },
                )
            return httpx.Response(404)

        ddgs_calls: list[str] = []

        def fake_ddgs(query: str, max_results: int) -> list[dict[str, str]]:
            ddgs_calls.append(f"{query}:{max_results}")
            return [
                {
                    "title": "DDGS Result",
                    "url": "https://example.com/ddgs",
                    "content": "Free fallback snippet",
                    "engine": "duckduckgo",
                    "source": "ddgs",
                }
            ]

        tool = WebSearchTool(
            searxng_base_url="http://127.0.0.1:8088",
            tavily_api_key="tvly-fake-key",
            cache_ttl=900,
            transport=httpx.MockTransport(handler),
            ddgs_fallback=fake_ddgs,
        )

        # 1) SearXNG 502 -> 自动降级 Tavily
        res1 = json.loads(await tool.execute({"query": "python asyncio"}))
        self.assertEqual(res1["source"], "tavily")
        self.assertEqual(res1["results"][0]["title"], "Tavily Result")
        self.assertEqual(ddgs_calls, [])

        # 2) SearXNG 502 且 Tavily 432 额度耗尽 -> 自动降级免费 ddgs
        tavily_status = 432
        res2 = json.loads(await tool.execute({"query": "rust borrow checker", "max_results": 3}))
        self.assertEqual(res2["source"], "ddgs")
        self.assertEqual(res2["results"][0]["title"], "DDGS Result")
        self.assertEqual(ddgs_calls, ["rust borrow checker:3"])

    async def test_tavily_search_tool_backwards_compatible(self) -> None:
        compat = TavilySearchTool("tvly-compat-key")
        self.assertEqual(compat.spec.name, "web_search")

    async def test_fetch_webpage_extracts_html_paginates_and_caches(self) -> None:
        http_calls: list[str] = []
        paragraph = "MyAgent clean architecture paragraph. " * 25
        sample_html = f"""
        <html>
          <head>
            <title>MyAgent 架构指南</title>
            <style>body {{ color: red; }}</style>
            <script>console.log("ignore_me_script");</script>
          </head>
          <body>
            <nav>Home | Login | Pricing</nav>
            <main>
              <h1>核心设计</h1>
              <p>{paragraph}</p>
            </main>
            <footer>Copyright 2026</footer>
          </body>
        </html>
        """

        def handler(request: httpx.Request) -> httpx.Response:
            http_calls.append(str(request.url))
            return httpx.Response(
                200,
                headers={"content-type": "text/html; charset=utf-8"},
                text=sample_html,
            )

        tool = FetchWebpageTool(
            jina_reader_enabled=True,
            transport=httpx.MockTransport(handler),
            dns_resolver=_public_dns,
        )

        page1 = json.loads(await tool.execute({"url": "https://docs.example.org/guide", "offset": 0, "limit": 200}))
        self.assertEqual(page1["title"], "MyAgent 架构指南")
        self.assertFalse(page1["cached"])
        self.assertTrue(page1["has_more"])
        self.assertEqual(page1["returned_chars"], 200)
        self.assertEqual(page1["next_offset"], 200)
        self.assertNotIn("ignore_me_script", page1["content"])
        self.assertEqual(len(http_calls), 1)

        # 翻页读取命中缓存，不再请求上游
        page2 = json.loads(
            await tool.execute({"url": "https://docs.example.org/guide", "offset": page1["next_offset"], "limit": 2000})
        )
        self.assertTrue(page2["cached"])
        self.assertFalse(page2["has_more"])
        self.assertEqual(len(http_calls), 1)
        self.assertIn("MyAgent clean architecture paragraph", page2["content"])

    async def test_fetch_webpage_falls_back_to_jina_for_js_spa_shell(self) -> None:
        calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(str(request.url))
            if request.url.host == "spa.example.org":
                return httpx.Response(
                    200,
                    headers={"content-type": "text/html; charset=utf-8"},
                    text='<html><head><title>SPA App</title></head><body><div id="root"></div><script src="/bundle.js"></script></body></html>',
                )
            if request.url.host == "r.jina.ai":
                return httpx.Response(
                    200,
                    headers={"content-type": "text/plain; charset=utf-8"},
                    text=(
                        "Title: SPA Rendered Article\n"
                        "URL Source: https://spa.example.org/post\n\n"
                        "Markdown Content:\n"
                        + ("Rendered SPA content from Jina Reader. " * 10)
                    ),
                )
            return httpx.Response(404)

        tool = FetchWebpageTool(
            jina_reader_enabled=True,
            transport=httpx.MockTransport(handler),
            dns_resolver=_public_dns,
        )
        data = json.loads(await tool.execute({"url": "https://spa.example.org/post"}))
        self.assertEqual(data["extract_method"], "jina_reader")
        self.assertEqual(data["title"], "SPA Rendered Article")
        self.assertIn("Rendered SPA content from Jina Reader", data["content"])
        self.assertEqual(len(calls), 2)
        self.assertTrue(calls[1].startswith("https://r.jina.ai/https://spa.example.org/post"))

    async def test_fetch_webpage_truncates_oversized_response(self) -> None:
        # 1) 流式分块响应无 Content-Length 时：超过 max_bytes 立即截断停止读取
        chunk_body = "<html><head><title>Huge</title></head><body><p>" + ("X" * 10000) + "</p></body></html>"

        class _ChunkedStream(httpx.AsyncByteStream):
            def __init__(self, payload: bytes) -> None:
                self._payload = payload

            async def __aiter__(self):
                for i in range(0, len(self._payload), 1024):
                    yield self._payload[i : i + 1024]

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/huge-header":
                return httpx.Response(
                    200,
                    headers={"content-type": "text/html; charset=utf-8", "content-length": "999999"},
                    text="ignored",
                )
            return httpx.Response(
                200,
                headers={"content-type": "text/html; charset=utf-8"},
                stream=_ChunkedStream(chunk_body.encode("utf-8")),
            )

        tool = FetchWebpageTool(
            max_bytes=4096,
            jina_reader_enabled=False,
            transport=httpx.MockTransport(handler),
            dns_resolver=_public_dns,
        )
        data = json.loads(await tool.execute({"url": "https://huge.example.org/big"}))
        self.assertTrue(data["truncated_download"])
        self.assertLessEqual(data["total_chars"], 4096)

        # 2) Content-Length 远超上限时立即拒绝
        with self.assertRaises(ValueError):
            await tool.execute({"url": "https://huge.example.org/huge-header"})

    async def test_ssrf_blocks_private_loopback_metadata_file_and_redirects(self) -> None:
        blocked_urls = [
            "http://127.0.0.1:8088/search?q=test",
            "http://[::1]:8000/api/health",
            "http://10.13.3.148:8000/api/status",
            "http://192.168.1.1/",
            "http://172.16.0.10/secret",
            "http://169.254.169.254/latest/meta-data/",
            "http://localhost:8000/",
            "file:///etc/passwd",
            "ftp://example.com/file.txt",
            "https://rebind.evil.test/internal",
        ]
        for bad_url in blocked_urls:
            with self.subTest(url=bad_url):
                with self.assertRaises(ValueError):
                    await validate_public_url_async(bad_url, resolver=_public_dns)

        # 验证重定向到内网会被拦截，且绝不会绕道调用 Jina Reader
        requested_hosts: list[str] = []

        def redirect_handler(request: httpx.Request) -> httpx.Response:
            requested_hosts.append(request.url.host or "")
            if request.url.host == "redirect.example.org":
                return httpx.Response(302, headers={"location": "http://10.13.3.148:8000/api/status"})
            return httpx.Response(200, text="should not reach here")

        tool = FetchWebpageTool(
            jina_reader_enabled=True,
            transport=httpx.MockTransport(redirect_handler),
            dns_resolver=_public_dns,
        )
        with self.assertRaises(ValueError):
            await tool.execute({"url": "https://redirect.example.org/jump"})
        self.assertEqual(requested_hosts, ["redirect.example.org"])

    async def test_side_chat_can_use_web_search_and_fetch_webpage(self) -> None:
        def search_handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "127.0.0.1":
                return httpx.Response(
                    200,
                    json={
                        "results": [
                            {
                                "title": "SearXNG Intro",
                                "url": "https://docs.example.org/searxng",
                                "content": "Self-hosted metasearch engine summary",
                                "engine": "bing",
                            }
                        ]
                    },
                )
            return httpx.Response(
                200,
                headers={"content-type": "text/html; charset=utf-8"},
                text="<html><head><title>SearXNG Intro</title></head><body><main><p>"
                + ("SearXNG supports JSON API for agents. " * 8)
                + "</p></main></body></html>",
            )

        transport = httpx.MockTransport(search_handler)
        search_tool = WebSearchTool(
            searxng_base_url="http://127.0.0.1:8088",
            transport=transport,
        )
        fetch_tool = FetchWebpageTool(
            jina_reader_enabled=False,
            transport=transport,
            dns_resolver=_public_dns,
        )

        exposed_tool_names: list[str] = []

        class SideSearchMockModel:
            def __init__(self) -> None:
                self.turn = 0

            async def generate(self, context: AgentContext) -> ModelResponse:
                self.turn += 1
                exposed_tool_names[:] = [t.name for t in context.tools]
                if self.turn == 1:
                    return ModelResponse(
                        content="",
                        tool_calls=[
                            ToolCall(name="web_search", arguments={"query": "SearXNG JSON API"}),
                        ],
                    )
                if self.turn == 2:
                    return ModelResponse(
                        content="",
                        tool_calls=[
                            ToolCall(name="fetch_webpage", arguments={"url": "https://docs.example.org/searxng"}),
                        ],
                    )
                return ModelResponse(content="已通过侧边追问完成联网检索与网页深读。")

        service = AgentService(
            model_client=SideSearchMockModel(),
            session_store=InMemorySessionStore(),
            tool_reviewer=PolicyToolReviewer(),
            tools=[search_tool, fetch_tool],
            side_chat_store=InMemorySideChatStore(),
        )
        parent = await service.create_session(title="主会话")
        side_result = await service.run_side_turn(
            "帮我查下 SearXNG JSON API 并读下原文",
            parent_session_id=parent.id,
        )

        self.assertIn("web_search", exposed_tool_names)
        self.assertIn("fetch_webpage", exposed_tool_names)
        self.assertEqual([e.tool_name for e in side_result.tool_events], ["web_search", "fetch_webpage"])
        self.assertTrue(all(e.success for e in side_result.tool_events))
        self.assertEqual(len((await service.get_session(parent.id)).messages), 0)

    def test_config_and_build_default_tools(self) -> None:
        env = {
            "SEARXNG_BASE_URL": "http://127.0.0.1:8088/",
            "WEB_SEARCH_CACHE_TTL": "600",
            "WEB_FETCH_TIMEOUT": "12.5",
            "WEB_FETCH_MAX_BYTES": "1048576",
            "JINA_READER_ENABLED": "false",
        }
        with patch.dict(os.environ, env, clear=False):
            settings = Settings.from_env(env_path=Path("__nonexistent_test__.env"))
        self.assertEqual(settings.tools.searxng_base_url, "http://127.0.0.1:8088")
        self.assertEqual(settings.tools.web_search_cache_ttl, 600)
        self.assertEqual(settings.tools.web_fetch_timeout, 12.5)
        self.assertEqual(settings.tools.web_fetch_max_bytes, 1048576)
        self.assertFalse(settings.tools.jina_reader_enabled)
        self.assertEqual(settings.masked_summary()["tools"]["searxng"], "http://127.0.0.1:8088")

        tools = build_default_tools(Settings(tools=ToolSettings(searxng_base_url="http://127.0.0.1:8088")))
        names = {t.spec.name for t in tools}
        self.assertIn("web_search", names)
        self.assertIn("fetch_webpage", names)


if __name__ == "__main__":
    unittest.main()
