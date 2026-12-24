"""只读连接器契约、统一故障回馈与离线 Mock，不保存运行状态。"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Mapping
from typing import Any, Literal, Protocol, Self, runtime_checkable

from pydantic import Field, JsonValue, field_validator, model_validator

from strongback.domain import DomainModel, Evidence, NonEmptyText, TimeRange


_SECRET_KEY = re.compile(r"password|passwd|secret|token|api[_-]?key|authorization|credential", re.I)
_SECRET_ASSIGNMENT = re.compile(
    r'''(?i)(["']?(?:password|passwd|secret|token|api[_-]?key|authorization|credential)["']?\s*[=:]\s*)(?:"(?:\\.|[^"\\\r\n])*"|'(?:\\.|[^'\\\r\n])*'|[^\s,;}&]+)'''
)
_BEARER = re.compile(r"(?i)\b(?:bearer|basic)\s+[^\s,;\"']+")
_URI_CREDENTIALS = re.compile(r"(\b[a-z][a-z0-9+.-]*://)[^\s/@]+:[^\s/@]+@", re.I)


def is_sensitive_key(key: str) -> bool:
    """判断常见凭据字段，供查询过滤和结果脱敏共用。"""
    return bool(_SECRET_KEY.search(key))


def redact(value: Any) -> Any:
    """递归移除常见凭据字段、Bearer、键值凭据和 URI 用户信息。"""
    if isinstance(value, Mapping):
        return {
            str(key): "[REDACTED]" if is_sensitive_key(str(key)) else redact(child)
            for key, child in value.items()
        }
    if isinstance(value, list):
        return [redact(child) for child in value]
    if isinstance(value, str):
        text = _URI_CREDENTIALS.sub(r"\1[REDACTED]@", value)
        text = _BEARER.sub("Bearer [REDACTED]", text)
        return _SECRET_ASSIGNMENT.sub(r"\1[REDACTED]", text)
    return value


class ConnectorQuery(DomainModel):
    """只读查询的来源、范围与资源预算。"""

    query_id: NonEmptyText
    source_type: NonEmptyText
    source_name: NonEmptyText
    query_type: NonEmptyText
    time_range: TimeRange
    query_scope: dict[str, JsonValue]
    timeout_seconds: float = Field(default=5.0, gt=0, le=300)
    max_results: int = Field(default=100, ge=1, le=10000)
    max_bytes: int = Field(default=65536, ge=1, le=10000000)

    @field_validator("query_scope")
    @classmethod
    def reject_sensitive_scope(cls, value: dict[str, JsonValue]) -> dict[str, JsonValue]:
        """查询元数据会写入事件，拒绝可识别的凭据而非保存明文搜索条件。"""
        text_pattern = re.compile(
            r'''(?:password|passwd|secret|token|api[_-]?key|authorization|credential)["']?\s*[=:]|\b(?:basic|bearer)\s+|[a-z]+://[^/\s]+@''', re.I,
        )

        def visit(item: JsonValue) -> None:
            if isinstance(item, dict):
                for key, child in item.items():
                    if is_sensitive_key(key):
                        raise ValueError("查询范围不得包含凭据字段")
                    visit(child)
            elif isinstance(item, list):
                for child in item:
                    visit(child)
            elif isinstance(item, str) and text_pattern.search(item):
                raise ValueError("查询范围不得包含认证文本")

        visit(value)
        return value


class ConnectorError(DomainModel):
    """可回喂模型且不包含原始异常内容的查询错误。"""

    code: Literal[
        "PERMISSION_DENIED", "TIMEOUT", "QUERY_FAILED", "INVALID_RESULT",
        "RESULT_TOO_LARGE", "UNREDACTED_RESULT",
    ]
    message: NonEmptyText


class QueryStats(DomainModel):
    """单次查询的实际耗时与交付规模，不包含被拒绝结果的原文。"""

    elapsed_ms: float = Field(ge=0)
    evidence_count: int = Field(ge=0)
    result_bytes: int = Field(ge=0)


class ConnectorPage(DomainModel):
    """只读分页结果，游标只用于同一数据源后续查询，不授予权限。"""

    evidence: list[Evidence] = Field(default_factory=list)
    next_cursor: NonEmptyText | None = None


class ConnectorObservation(DomainModel):
    """成功证据与失败错误互斥的统一返回。"""

    query_id: NonEmptyText
    ok: bool
    evidence: list[Evidence] = Field(default_factory=list)
    error: ConnectorError | None = None
    stats: QueryStats | None = None
    next_cursor: NonEmptyText | None = None

    @model_validator(mode="after")
    def validate_outcome(self) -> Self:
        """失败不得携带证据，成功不得携带错误。"""
        if self.ok and self.error is not None:
            raise ValueError("成功 Observation 不得携带错误")
        if not self.ok and (self.error is None or self.evidence or self.next_cursor is not None):
            raise ValueError("失败 Observation 必须携带错误且不得携带证据")
        return self

    @classmethod
    def failure(cls, query_id: str, code: str, message: str) -> ConnectorObservation:
        """创建不携带任何原始证据的失败 Observation。"""
        return cls.model_validate({
            "query_id": query_id,
            "ok": False,
            "error": {"code": code, "message": message},
        })


class ConnectorLimitError(ValueError):
    """连接器在读取或构造结果期间发现资源预算超限。"""


@runtime_checkable
class Connector(Protocol):
    """连接器只暴露异步只读查询，具体实现负责查询白名单与真实脱敏。"""

    name: str
    read_only: bool

    async def query(self, request: ConnectorQuery) -> list[Evidence] | ConnectorPage:
        """返回查询证据，网络实现必须支持异步取消与底层超时。"""
        ...


async def collect_evidence(connector: Connector, request: ConnectorQuery) -> ConnectorObservation:
    """执行只读查询并记录审计统计，失败不保留原始结果。"""
    started = time.perf_counter()
    observation = await _collect_evidence(connector, request)
    elapsed_ms = max(0.0, (time.perf_counter() - started) * 1000)
    size = len(json.dumps([item.to_dict() for item in observation.evidence],
                          ensure_ascii=False, allow_nan=False).encode("utf-8")) if observation.ok else 0
    return observation.model_copy(update={"stats": QueryStats(
        elapsed_ms=elapsed_ms, evidence_count=len(observation.evidence), result_bytes=size,
    )})


async def _collect_evidence(connector: Connector, request: ConnectorQuery) -> ConnectorObservation:
    """查询结果边界，原始异常不写入日志。"""
    if connector.read_only is not True:
        return ConnectorObservation.failure(request.query_id, "PERMISSION_DENIED", "排障查询仅允许只读连接器")
    deadline = time.perf_counter() + request.timeout_seconds
    try:
        result = await asyncio.wait_for(connector.query(request), timeout=request.timeout_seconds)
    except asyncio.TimeoutError:
        return ConnectorObservation.failure(request.query_id, "TIMEOUT", "连接器查询超时")
    except ConnectorLimitError:
        return ConnectorObservation.failure(request.query_id, "RESULT_TOO_LARGE", "连接器读取或结果超过预算")
    except PermissionError:
        return ConnectorObservation.failure(request.query_id, "PERMISSION_DENIED", "连接器查询权限不足")
    except Exception:
        # 原始异常可能包含凭据和业务数据，统一使用固定提示。
        return ConnectorObservation.failure(request.query_id, "QUERY_FAILED", "连接器查询失败")

    if time.perf_counter() >= deadline:
        return ConnectorObservation.failure(request.query_id, "TIMEOUT", "连接器查询超时")
    next_cursor = None
    if isinstance(result, ConnectorPage):
        try:
            page = ConnectorPage.model_validate(result.to_dict())
        except Exception:
            return ConnectorObservation.failure(request.query_id, "INVALID_RESULT", "连接器分页结果非法")
        result, next_cursor = page.evidence, page.next_cursor
    if not isinstance(result, list):
        return ConnectorObservation.failure(request.query_id, "INVALID_RESULT", "连接器结果必须为证据列表")
    if len(result) > request.max_results:
        return ConnectorObservation.failure(request.query_id, "RESULT_TOO_LARGE", "连接器结果条数超过上限")
    try:
        evidence = [
            Evidence.model_validate(item.to_dict() if isinstance(item, Evidence) else item)
            for item in result
        ]
        ids = [item.evidence_id for item in evidence]
        if len(ids) != len(set(ids)):
            raise ValueError("证据 ID 重复")
        for item in evidence:
            if (
                item.source_type != request.source_type
                or item.source_name != request.source_name
                or item.query_type != request.query_type
                or item.time_range != request.time_range
                or item.query_scope != request.query_scope
                or item.provenance.query_id != request.query_id
                or item.provenance.connector != connector.name
            ):
                raise ValueError("证据来源与查询不一致")
        payload = [item.to_dict() for item in evidence]
        size = len(json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8"))
    except Exception:
        return ConnectorObservation.failure(request.query_id, "INVALID_RESULT", "连接器返回了非法证据或不匹配的查询来源")
    if time.perf_counter() >= deadline:
        return ConnectorObservation.failure(request.query_id, "TIMEOUT", "连接器结果校验超时")
    if size > request.max_bytes:
        return ConnectorObservation.failure(request.query_id, "RESULT_TOO_LARGE", "连接器结果字节数超过上限")
    if any(not item.redacted for item in evidence):
        return ConnectorObservation.failure(request.query_id, "UNREDACTED_RESULT", "连接器结果尚未完成脱敏")
    return ConnectorObservation(query_id=request.query_id, ok=True, evidence=evidence, next_cursor=next_cursor)


class MockConnector:
    """按查询类型返回预置证据或异常，无网络、文件和随机数依赖。"""

    read_only = True

    def __init__(
        self,
        name: str,
        responses: Mapping[str, list[Evidence] | Exception],
    ) -> None:
        self.name = name
        self._responses = dict(responses)

    async def query(self, request: ConnectorQuery) -> list[Evidence]:
        """返回独立副本，未知查询通过统一边界转换为结构化错误。"""
        response = self._responses[request.query_type]
        if isinstance(response, Exception):
            raise response
        return [item.model_copy(deep=True) for item in response]
