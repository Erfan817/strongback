"""Strongback 模型调用抽象与离线确定性剧本实现（纯标准库）。"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable


class ModelError(RuntimeError):
    """模型调用失败、配置缺失或响应非法时抛出的异常。"""


@dataclass(slots=True)
class ToolCallRequest:
    """模型发起的工具调用请求。"""

    name: str
    arguments: dict[str, Any] = field(default_factory=dict)
    call_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """转换为可序列化字典。"""
        data: dict[str, Any] = {
            "name": self.name,
            "arguments": self.arguments,
        }
        if self.call_id is not None:
            data["call_id"] = self.call_id
        return data


@dataclass(slots=True)
class ModelReply:
    """单次模型推理的标准返回结构。"""

    text: str = ""
    tool_calls: list[ToolCallRequest] = field(default_factory=list)
    tokens_in: int = 0
    tokens_out: int = 0
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def total_tokens(self) -> int:
        """返回本次推理消耗的总 Token 数。"""
        return max(0, self.tokens_in) + max(0, self.tokens_out)


@runtime_checkable
class ModelProtocol(Protocol):
    """所有模型适配器必须实现的统一协议。"""

    def complete(
        self,
        messages: Sequence[dict[str, Any]],
        tools: Sequence[dict[str, Any]] | None = None,
    ) -> ModelReply:
        """根据消息上下文与可用工具定义生成一次模型响应。"""
        ...


def _normalize_tool_calls(raw_calls: Any) -> list[ToolCallRequest]:
    """将列表或字典格式的原始工具调用规范化为 ToolCallRequest 列表。"""
    if raw_calls is None:
        return []
    if not isinstance(raw_calls, list):
        raise ModelError(f"tool_calls 必须为列表，实际类型为: {type(raw_calls).__name__}")

    normalized: list[ToolCallRequest] = []
    for idx, item in enumerate(raw_calls):
        if isinstance(item, ToolCallRequest):
            normalized.append(item)
            continue
        if not isinstance(item, dict):
            raise ModelError(f"第 {idx} 个 tool_call 必须为对象")

        # 兼容自定义扁平格式与 OpenAI function calling 格式
        if "function" in item and isinstance(item["function"], dict):
            fn = item["function"]
            name = fn.get("name")
            raw_args = fn.get("arguments", {})
            call_id = item.get("id") or item.get("call_id")
        else:
            name = item.get("name")
            raw_args = item.get("arguments", {})
            call_id = item.get("call_id") or item.get("id")

        if not isinstance(name, str) or not name.strip():
            raise ModelError(f"第 {idx} 个 tool_call 缺少合法的 name")

        if isinstance(raw_args, str):
            try:
                parsed_args = json.loads(raw_args) if raw_args.strip() else {}
            except json.JSONDecodeError as exc:
                raise ModelError(f"第 {idx} 个 tool_call 的 arguments JSON 解析失败: {exc}") from exc
        elif isinstance(raw_args, dict):
            parsed_args = raw_args
        else:
            raise ModelError(f"第 {idx} 个 tool_call 的 arguments 必须为对象或 JSON 字符串")

        if not isinstance(parsed_args, dict):
            raise ModelError(f"第 {idx} 个 tool_call 解析后的 arguments 必须为对象")

        normalized.append(
            ToolCallRequest(
                name=name.strip(),
                arguments=parsed_args,
                call_id=call_id if isinstance(call_id, str) else None,
            )
        )
    return normalized


class ScriptedModel:
    """面向单元测试与离线评测的确定性预设响应模型。"""

    def __init__(
        self,
        replies: Iterable[ModelReply | dict[str, Any] | str],
        *,
        loop_last: bool = False,
    ) -> None:
        parsed: list[ModelReply] = []
        for item in replies:
            if isinstance(item, ModelReply):
                parsed.append(item)
            elif isinstance(item, str):
                parsed.append(ModelReply(text=item, tokens_out=max(1, len(item) // 4)))
            elif isinstance(item, dict):
                text = item.get("text", "")
                if not isinstance(text, str):
                    raise ModelError("预设响应字典的 text 必须为字符串")
                tool_calls = _normalize_tool_calls(item.get("tool_calls", []))
                tokens_in = int(item.get("tokens_in", 0))
                tokens_out = int(item.get("tokens_out", max(1, len(text) // 4) if text else 0))
                parsed.append(
                    ModelReply(
                        text=text,
                        tool_calls=tool_calls,
                        tokens_in=tokens_in,
                        tokens_out=tokens_out,
                        raw=dict(item),
                    )
                )
            else:
                raise ModelError(f"不支持的预设响应类型: {type(item).__name__}")

        if not parsed:
            raise ModelError("ScriptedModel 至少需要一条预设响应")

        self._replies = parsed
        self._loop_last = loop_last
        self._cursor = 0
        self.recorded_calls: list[dict[str, Any]] = []

    @property
    def call_count(self) -> int:
        """返回已被调用的次数。"""
        return len(self.recorded_calls)

    def complete(
        self,
        messages: Sequence[dict[str, Any]],
        tools: Sequence[dict[str, Any]] | None = None,
    ) -> ModelReply:
        """按顺序返回预设响应，并记录本次输入快照。"""
        self.recorded_calls.append(
            {
                "messages": [dict(m) for m in messages],
                "tools": [dict(t) for t in tools] if tools is not None else None,
            }
        )
        if self._cursor < len(self._replies):
            reply = self._replies[self._cursor]
            self._cursor += 1
            return reply
        if self._loop_last:
            return self._replies[-1]
        raise ModelError(f"ScriptedModel 预设响应已耗尽（共 {len(self._replies)} 条）")


class OpenAICompatModel:
    """基于标准库 urllib 的 OpenAI 兼容 Chat Completions 客户端。"""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        api_key: str | None = None,
        model: str | None = None,
        timeout: float = 30.0,
    ) -> None:
        resolved_base = (base_url or os.environ.get("OPENAI_BASE_URL") or "https://api.openai.com/v1").rstrip("/")
        resolved_key = api_key or os.environ.get("OPENAI_API_KEY") or ""
        resolved_model = model or os.environ.get("STRONGBACK_MODEL") or "gpt-4o-mini"

        if not resolved_base:
            raise ModelError("缺少 base_url 配置")
        if not resolved_key:
            raise ModelError("缺少 API Key（请传入 api_key 或设置 OPENAI_API_KEY）")
        if not resolved_model:
            raise ModelError("缺少 model 配置")

        self.base_url = resolved_base
        self.api_key = resolved_key
        self.model = resolved_model
        self.timeout = timeout

    def _build_payload(
        self,
        messages: Sequence[dict[str, Any]],
        tools: Sequence[dict[str, Any]] | None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": list(messages),
        }
        if tools:
            formatted_tools: list[dict[str, Any]] = []
            for tool in tools:
                if "function" in tool and isinstance(tool["function"], dict):
                    formatted_tools.append(tool)
                else:
                    formatted_tools.append(
                        {
                            "type": "function",
                            "function": {
                                "name": tool.get("name", ""),
                                "description": tool.get("description", ""),
                                "parameters": tool.get(
                                    "parameters",
                                    {"type": "object", "properties": {}},
                                ),
                            },
                        }
                    )
            payload["tools"] = formatted_tools
        return payload

    def complete(
        self,
        messages: Sequence[dict[str, Any]],
        tools: Sequence[dict[str, Any]] | None = None,
    ) -> ModelReply:
        """发送 HTTP POST 请求至 /chat/completions 并解析响应。"""
        url = f"{self.base_url}/chat/completions"
        body = json.dumps(self._build_payload(messages, tools), ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            url=url,
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
            },
        )

        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw_text = response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
            raise ModelError(f"模型接口 HTTP {exc.code}: {err_body}") from exc
        except urllib.error.URLError as exc:
            raise ModelError(f"模型接口网络请求失败: {exc.reason}") from exc
        except TimeoutError as exc:
            raise ModelError(f"模型接口请求超时（>{self.timeout}s）") from exc

        try:
            data = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise ModelError(f"模型返回非法 JSON: {exc}") from exc

        if not isinstance(data, dict):
            raise ModelError("模型响应顶层必须为 JSON 对象")

        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise ModelError("模型响应缺少有效的 choices 列表")

        first_choice = choices[0]
        if not isinstance(first_choice, dict):
            raise ModelError("choices[0] 必须为对象")

        message = first_choice.get("message")
        if not isinstance(message, dict):
            raise ModelError("choices[0] 缺少 message 对象")

        content = message.get("content")
        text = content if isinstance(content, str) else ""
        tool_calls = _normalize_tool_calls(message.get("tool_calls"))

        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        tokens_in = int(usage.get("prompt_tokens", 0) or 0)
        tokens_out = int(usage.get("completion_tokens", 0) or 0)

        return ModelReply(
            text=text,
            tool_calls=tool_calls,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            raw=data,
        )
