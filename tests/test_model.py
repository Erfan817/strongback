"""model.py 单元测试（覆盖 ModelProtocol、ScriptedModel 与 OpenAICompatModel）。"""

from __future__ import annotations

import io
import json
import urllib.error
from typing import Any

import pytest

from strongback.model import (
    ModelError,
    ModelProtocol,
    ModelReply,
    OpenAICompatModel,
    ScriptedModel,
    ToolCallRequest,
)


class _DummyResponse:
    """模拟 urllib 响应上下文管理器。"""

    def __init__(self, body: str) -> None:
        self._raw = body.encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> _DummyResponse:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None


def test_scripted_model_sequence_and_protocol() -> None:
    """验证 ScriptedModel 满足 ModelProtocol 且按顺序输出预设响应。"""
    model = ScriptedModel(
        [
            {
                "text": "先读取文件",
                "tool_calls": [{"name": "read_file", "arguments": {"path": "README.md"}}],
                "tokens_in": 120,
                "tokens_out": 30,
            },
            ModelReply(text="诊断完成", tokens_in=200, tokens_out=50),
        ]
    )
    assert isinstance(model, ModelProtocol)

    r1 = model.complete([{"role": "user", "content": "排查失败"}], tools=[{"name": "read_file"}])
    assert r1.text == "先读取文件"
    assert len(r1.tool_calls) == 1
    assert r1.tool_calls[0] == ToolCallRequest(name="read_file", arguments={"path": "README.md"})
    assert r1.total_tokens == 150

    r2 = model.complete([{"role": "user", "content": "继续"}])
    assert r2.text == "诊断完成"
    assert r2.total_tokens == 250
    assert model.call_count == 2

    with pytest.raises(ModelError, match="已耗尽"):
        model.complete([{"role": "user", "content": "多余调用"}])


def test_scripted_model_loop_last() -> None:
    """验证 loop_last=True 时超出序列长度后复用最后一条响应。"""
    model = ScriptedModel(["fallback reply"], loop_last=True)
    assert model.complete([]).text == "fallback reply"
    assert model.complete([]).text == "fallback reply"


def test_scripted_model_invalid_arguments_json_raises() -> None:
    """验证非法 tool_calls JSON 字符串会抛出 ModelError。"""
    with pytest.raises(ModelError, match="JSON 解析失败"):
        ScriptedModel(
            [
                {
                    "text": "",
                    "tool_calls": [{"name": "run_tests", "arguments": "{bad json"}],
                }
            ]
        )


def test_openai_compat_model_requires_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """验证缺少 API Key 时显式抛出 ModelError。"""
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    with pytest.raises(ModelError, match="API Key"):
        OpenAICompatModel(base_url="https://example.invalid/v1", model="test-model")


def test_openai_compat_model_complete_success(monkeypatch: pytest.MonkeyPatch) -> None:
    """验证 OpenAICompatModel 构造请求与解析 OpenAI 格式响应。"""
    captured: dict[str, Any] = {}

    def fake_urlopen(req: Any, timeout: float = 30.0) -> _DummyResponse:
        captured["url"] = req.full_url
        captured["auth"] = req.get_header("Authorization")
        captured["timeout"] = timeout
        captured["payload"] = json.loads(req.data.decode("utf-8"))
        return _DummyResponse(
            json.dumps(
                {
                    "choices": [
                        {
                            "message": {
                                "content": "已定位断言失败",
                                "tool_calls": [
                                    {
                                        "id": "call_1",
                                        "type": "function",
                                        "function": {
                                            "name": "read_file",
                                            "arguments": '{"path": "tests/test_app.py"}',
                                        },
                                    }
                                ],
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 300, "completion_tokens": 80},
                }
            )
        )

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

    client = OpenAICompatModel(
        base_url="https://mock.local/v1/",
        api_key="sk-test",
        model="gpt-4o-mini",
        timeout=12.5,
    )
    reply = client.complete(
        messages=[{"role": "user", "content": "运行测试"}],
        tools=[{"name": "read_file", "description": "读取文件", "parameters": {"type": "object"}}],
    )

    assert captured["url"] == "https://mock.local/v1/chat/completions"
    assert captured["auth"] == "Bearer sk-test"
    assert captured["timeout"] == 12.5
    assert captured["payload"]["model"] == "gpt-4o-mini"
    assert captured["payload"]["tools"][0]["function"]["name"] == "read_file"
    assert reply.text == "已定位断言失败"
    assert reply.tokens_in == 300
    assert reply.tokens_out == 80
    assert reply.total_tokens == 380
    assert len(reply.tool_calls) == 1
    assert reply.tool_calls[0].call_id == "call_1"
    assert reply.tool_calls[0].arguments == {"path": "tests/test_app.py"}


def test_openai_compat_model_http_error_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """验证 HTTP 错误会转换为 ModelError。"""
    def fake_urlopen(req: Any, timeout: float = 30.0) -> Any:
        raise urllib.error.HTTPError(
            url=req.full_url,
            code=429,
            msg="Too Many Requests",
            hdrs=None,
            fp=io.BytesIO(b'{"error":"rate_limit"}'),
        )

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    client = OpenAICompatModel(base_url="https://mock.local/v1", api_key="sk-test", model="gpt-4o-mini")

    with pytest.raises(ModelError, match="HTTP 429"):
        client.complete([{"role": "user", "content": "hi"}])
