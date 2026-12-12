"""OpenAI 兼容模型适配器（原生支持 Tool Calling / Function Calling）。

兼容 DashScope (Qwen) / DeepSeek / GLM / Gemini OpenAI 兼容端点 / vLLM / Ollama。
"""

from __future__ import annotations

import base64
import json
import re
from typing import Any

import httpx

from app.adapters.storage.file_storage import is_safe_inline_image
from app.application.ports import FileStorage
from app.config import ProviderEndpoint, Settings
from app.domain import AgentContext, Message, ModelResponse, Role, ToolCall, ToolSpec

_THINK_BLOCK_RE = re.compile(r"<think>(.*?)</think>", re.IGNORECASE | re.DOTALL)
_OPEN_THINK_TAG = "<think>"
_CLOSE_THINK_TAG = "</think>"


def apply_thinking_params(
    payload: dict[str, Any],
    *,
    provider: str,
    model: str,
    enable_thinking: bool | None,
) -> None:
    """按厂商规范注入思考模式开关（仅当 enable_thinking 不为 None 时修改 payload）。"""
    if enable_thinking is None:
        return

    prov = (provider or "").strip().lower()
    mod = (model or "").strip().lower()

    if prov in ("dashscope", "qwen") or mod.startswith("qwen"):
        payload["enable_thinking"] = bool(enable_thinking)
        return

    if prov == "glm" or mod.startswith(("glm", "chatglm")):
        payload["thinking"] = {"type": "enabled" if enable_thinking else "disabled"}
        return

    if prov == "deepseek" or mod.startswith("deepseek"):
        is_native_reasoner = ("reasoner" in mod) or ("-r1" in mod) or mod.endswith("r1")
        if enable_thinking:
            if not is_native_reasoner:
                payload["thinking"] = {"type": "enabled"}
        else:
            if not is_native_reasoner:
                payload["thinking"] = {"type": "disabled"}


def extract_think_tags(content: str, reasoning: str = "") -> tuple[str, str]:
    """非流式剥离正文中的 `<think>...</think>` 思考块并合入 reasoning。"""
    raw_content = content or ""
    existing_reasoning = (reasoning or "").strip()
    found_parts: list[str] = []

    def _collect(match: re.Match[str]) -> str:
        inner = match.group(1).strip()
        if inner:
            found_parts.append(inner)
        return ""

    cleaned = _THINK_BLOCK_RE.sub(_collect, raw_content)
    if found_parts:
        cleaned = cleaned.lstrip("\r\n")
        merged_parts = [existing_reasoning, *found_parts] if existing_reasoning else found_parts
        return cleaned, "\n".join(p for p in merged_parts if p)
    return raw_content, existing_reasoning


class ThinkTagStreamSplitter:
    """流式 `<think>...</think>` 拆分状态机：支持跨任意 SSE 分片截断标签，保证正文零污染。"""

    def __init__(self) -> None:
        self._in_think = False
        self._strip_leading_newlines = False
        self._buf = ""

    def feed(self, chunk: str) -> list[tuple[str, str]]:
        if not chunk:
            return []
        self._buf += chunk
        emitted: list[tuple[str, str]] = []

        while self._buf:
            if not self._in_think and self._strip_leading_newlines:
                stripped = self._buf.lstrip("\r\n")
                if not stripped:
                    self._buf = ""
                    break
                self._buf = stripped
                self._strip_leading_newlines = False

            lower = self._buf.lower()
            if not self._in_think:
                idx = lower.find(_OPEN_THINK_TAG)
                if idx != -1:
                    if idx > 0:
                        emitted.append(("content", self._buf[:idx]))
                    self._buf = self._buf[idx + len(_OPEN_THINK_TAG) :]
                    self._in_think = True
                    continue

                # 保留末尾可能是 `<think>` 前缀的不完整片段
                keep = self._partial_prefix_len(lower, _OPEN_THINK_TAG)
                safe_len = len(self._buf) - keep
                if safe_len > 0:
                    emitted.append(("content", self._buf[:safe_len]))
                    self._buf = self._buf[safe_len:]
                break
            else:
                idx = lower.find(_CLOSE_THINK_TAG)
                if idx != -1:
                    if idx > 0:
                        emitted.append(("reasoning", self._buf[:idx]))
                    self._buf = self._buf[idx + len(_CLOSE_THINK_TAG) :]
                    self._in_think = False
                    # 去掉 `</think>` 后紧跟的前导空行，保持正文首行整洁
                    self._strip_leading_newlines = True
                    continue

                keep = self._partial_prefix_len(lower, _CLOSE_THINK_TAG)
                safe_len = len(self._buf) - keep
                if safe_len > 0:
                    emitted.append(("reasoning", self._buf[:safe_len]))
                    self._buf = self._buf[safe_len:]
                break

        return emitted

    def flush(self) -> list[tuple[str, str]]:
        if not self._buf:
            return []
        kind = "reasoning" if self._in_think else "content"
        tail = self._buf
        self._buf = ""
        return [(kind, tail)]

    @staticmethod
    def _partial_prefix_len(lower_text: str, tag: str) -> int:
        max_len = min(len(lower_text), len(tag) - 1)
        for length in range(max_len, 0, -1):
            if lower_text.endswith(tag[:length]):
                return length
        return 0


class OpenAIModelClient:
    """实现 application.ports.ModelClient 端口。"""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        provider: str = "default",
        model: str | None = None,
        endpoint: ProviderEndpoint | None = None,
        file_storage: FileStorage | None = None,
        temperature: float = 0.2,
        timeout: float = 60.0,
    ) -> None:
        if endpoint is not None:
            ep = endpoint
            self.timeout = timeout
        elif settings is not None:
            ep = settings.get_provider(provider)
            self.timeout = settings.llm_timeout
        else:
            ep = ProviderEndpoint(name="none")
            self.timeout = timeout

        self.provider = ep.name
        self.api_key = ep.api_key
        self.base_url = ep.base_url.rstrip("/")
        self.model = model or ep.default_model
        self.file_storage = file_storage
        self.temperature = temperature

    @property
    def is_configured(self) -> bool:
        return bool(self.api_key and self.api_key != "your_api_key_here" and self.base_url)

    async def generate(self, context: AgentContext) -> ModelResponse:
        if not self.is_configured:
            raise RuntimeError(f"提供方 '{self.provider}' 未配置有效的 API Key 或 Base URL。")

        payload: dict[str, Any] = {
            "model": self.model,
            "temperature": self.temperature,
            "messages": await self.serialize_messages_with_files(context, self.file_storage),
        }
        apply_thinking_params(
            payload,
            provider=self.provider,
            model=self.model,
            enable_thinking=context.enable_thinking,
        )
        if context.tools:
            payload["tools"] = [self._serialize_tool(t) for t in context.tools]
            payload["tool_choice"] = "auto"

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

        async with httpx.AsyncClient(timeout=self.timeout) as client:
            resp = await client.post(
                f"{self.base_url}/chat/completions",
                headers=headers,
                json=payload,
            )
            resp.raise_for_status()
            data = resp.json()

        choice_msg = data["choices"][0]["message"]
        raw_content = choice_msg.get("content") or ""
        raw_reasoning = choice_msg.get("reasoning_content") or choice_msg.get("reasoning") or ""
        content, reasoning = extract_think_tags(
            str(raw_content),
            str(raw_reasoning) if isinstance(raw_reasoning, str) else "",
        )
        tool_calls = self._parse_tool_calls(choice_msg.get("tool_calls") or [])
        usage = data.get("usage") or {}

        return ModelResponse(
            content=content,
            reasoning=reasoning,
            tool_calls=tool_calls,
            model_name=f"{self.provider}/{self.model}",
            usage={k: int(v) for k, v in usage.items() if isinstance(v, int)},
        )

    @staticmethod
    def _serialize_messages(context: AgentContext) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        system_prompt = context.composed_instruction()
        if system_prompt:
            result.append({"role": "system", "content": system_prompt})

        windowed = context.windowed_messages()
        user_indices = [idx for idx, m in enumerate(windowed) if m.role == Role.USER]
        last_user_idx = user_indices[-1] if user_indices else -1

        for idx, msg in enumerate(windowed):
            include_reasoning = idx > last_user_idx and msg.role == Role.ASSISTANT and bool(msg.tool_calls)
            result.append(OpenAIModelClient._serialize_single_message(msg, include_reasoning=include_reasoning))
        return result

    @staticmethod
    async def serialize_messages_with_files(
        context: AgentContext,
        file_storage: FileStorage | None = None,
        *,
        recent_image_turns: int = 2,
    ) -> list[dict[str, Any]]:
        """异步序列化消息列表：
        - 最近 1~2 轮用户消息中的安全图片按需转成 OpenAI `image_url` (base64)，更早轮次折叠为占位；
        - 跨轮历史助手消息不回传旧 `reasoning`，仅同轮含 `tool_calls` 的中间助手消息回传 `reasoning_content`。
        """
        result: list[dict[str, Any]] = []
        system_prompt = context.composed_instruction()
        if system_prompt:
            result.append({"role": "system", "content": system_prompt})

        windowed = context.windowed_messages()
        user_indices = [idx for idx, m in enumerate(windowed) if m.role == Role.USER]
        last_user_idx = user_indices[-1] if user_indices else -1
        recent_image_indices = set(user_indices[-max(1, recent_image_turns) :])

        for idx, msg in enumerate(windowed):
            include_reasoning = idx > last_user_idx and msg.role == Role.ASSISTANT and bool(msg.tool_calls)
            image_atts = [a for a in msg.attachments if a.kind == "image"] if msg.role == Role.USER else []
            if not image_atts:
                result.append(OpenAIModelClient._serialize_single_message(msg, include_reasoning=include_reasoning))
                continue

            if idx not in recent_image_indices or file_storage is None:
                text = msg.content or ""
                placeholders = [
                    f"[历史图片附件: {att.filename} (file_id={att.id})]"
                    for att in image_atts
                    if f"file_id={att.id}" not in text
                ]
                if placeholders:
                    text = f"{text}\n" + "\n".join(placeholders) if text else "\n".join(placeholders)
                result.append({"role": "user", "content": text})
                continue

            parts: list[dict[str, Any]] = []
            if msg.content:
                parts.append({"type": "text", "text": msg.content})

            attached_any_image = False
            for att in image_atts:
                loaded = await file_storage.read_bytes(att.id, user_id=context.user_id)
                if loaded is None:
                    parts.append({"type": "text", "text": f"[图片附件暂不可读: {att.filename} (file_id={att.id})]"})
                    continue
                meta, raw_bytes = loaded
                if not is_safe_inline_image(meta.filename, meta.mime_type):
                    parts.append({"type": "text", "text": f"[附件: {meta.filename} (file_id={meta.id})]"})
                    continue
                b64 = base64.b64encode(raw_bytes).decode("ascii")
                parts.append(
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:{meta.mime_type};base64,{b64}"},
                    }
                )
                attached_any_image = True

            if attached_any_image:
                result.append({"role": "user", "content": parts})
            else:
                result.append(OpenAIModelClient._serialize_single_message(msg, include_reasoning=include_reasoning))

        return result

    @staticmethod
    def _serialize_single_message(msg: Message, *, include_reasoning: bool = False) -> dict[str, Any]:
        if msg.role == Role.TOOL:
            return {
                "role": "tool",
                "tool_call_id": msg.tool_call_id or "",
                "name": msg.tool_name or "",
                "content": msg.content,
            }
        if msg.role == Role.ASSISTANT and msg.tool_calls:
            payload: dict[str, Any] = {
                "role": "assistant",
                "content": msg.content or None,
                "tool_calls": [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {
                            "name": tc.name,
                            "arguments": json.dumps(tc.arguments, ensure_ascii=False),
                        },
                    }
                    for tc in msg.tool_calls
                ],
            }
            if include_reasoning and msg.reasoning:
                payload["reasoning_content"] = msg.reasoning
            return payload
        return {"role": msg.role.value, "content": msg.content}

    @staticmethod
    def _serialize_tool(spec: ToolSpec) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": spec.name,
                "description": spec.description,
                "parameters": spec.parameters,
            },
        }

    @staticmethod
    def _parse_tool_calls(raw_calls: list[dict[str, Any]]) -> list[ToolCall]:
        parsed: list[ToolCall] = []
        for item in raw_calls:
            fn = item.get("function") or {}
            raw_args = fn.get("arguments", "{}")
            if isinstance(raw_args, str):
                try:
                    args = json.loads(raw_args) if raw_args.strip() else {}
                except json.JSONDecodeError:
                    args = {"_raw": raw_args}
            elif isinstance(raw_args, dict):
                args = raw_args
            else:
                args = {}

            parsed.append(
                ToolCall(
                    id=item.get("id") or ToolCall(name=fn.get("name", "unknown")).id,
                    name=fn.get("name", "unknown"),
                    arguments=args,
                )
            )
        return parsed
