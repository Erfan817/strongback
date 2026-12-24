"""按显式登记查询 Loki 日志与 Nacos 当前 JSON 配置。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from pydantic import Field, JsonValue, field_validator

from strongback.connectors import ConnectorLimitError, ConnectorQuery, is_sensitive_key, redact
from strongback.domain import DomainModel, Evidence, NonEmptyText

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


class _HttpSource(DomainModel):
    source_name: NonEmptyText
    origin: NonEmptyText
    use_bearer: bool = False

    @field_validator("origin")
    @classmethod
    def validate_origin(cls, value: str) -> str:
        """限定 HTTPS 主机和端口，接口路径由连接器固定。"""
        if not re.fullmatch(r"https://(?:[A-Za-z0-9.-]+|\[[a-fA-F0-9:]+\])(?::[0-9]{1,5})?/?", value):
            raise ValueError("仅允许无认证信息的 HTTPS 服务地址")
        try:
            url = httpx.URL(value)
        except httpx.InvalidURL as exc:
            raise ValueError("服务地址非法") from exc
        if not url.host or url.port is not None and not 1 <= url.port <= 65535:
            raise ValueError("服务地址非法")
        return str(url).rstrip("/")


class LokiSourceConfig(_HttpSource):
    """只允许登记的标签等值选择器。"""

    labels: dict[NonEmptyText, NonEmptyText] = Field(min_length=1, max_length=16)
    max_entries: int = Field(default=1000, ge=1, le=4999)

    @field_validator("labels")
    @classmethod
    def validate_labels(cls, labels: dict[str, str]) -> dict[str, str]:
        """校验标签名，禁止凭据标签和查询表达式。"""
        for key, value in labels.items():
            if (not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", key) or is_sensitive_key(key)
                    or not re.fullmatch(r"[\w./:-]{1,256}", value)):
                raise ValueError("日志标签非法")
        return labels


class NacosSourceConfig(_HttpSource):
    """固定配置项及允许返回的顶层数值、布尔字段。"""

    data_id: NonEmptyText
    group: NonEmptyText = "DEFAULT_GROUP"
    tenant: NonEmptyText | None = None
    fields: list[NonEmptyText] = Field(min_length=1, max_length=64)

    @field_validator("fields")
    @classmethod
    def validate_fields(cls, fields: list[str]) -> list[str]:
        """敏感字段禁止登记。"""
        if len(set(fields)) != len(fields) or any(is_sensitive_key(key) for key in fields):
            raise ValueError("配置字段重复或包含凭据")
        return fields


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("响应存在重复字段")
    return result


def _reject_constant(value: str) -> None:
    raise ValueError("非法 JSON 数值")


async def _get_json(source: _HttpSource, path: str, params: dict[str, str], timeout: float,
                    limit: int, transport: httpx.AsyncBaseTransport | None) -> dict[str, Any]:
    headers = {"Accept-Encoding": "identity"}
    if source.use_bearer:
        env = "STRONGBACK_LOKI_TOKEN" if isinstance(source, LokiSourceConfig) else "STRONGBACK_NACOS_TOKEN"
        token = os.environ.get(env, "")
        if not token or not re.fullmatch(r"[!-~]+", token):
            raise PermissionError("未配置有效的只读服务令牌")
        headers["Authorization"] = f"Bearer {token}"
    body = bytearray()
    async with httpx.AsyncClient(transport=transport, timeout=timeout, trust_env=False,
                                 follow_redirects=False) as client:
        try:
            async with client.stream("GET", source.origin + path, params=params, headers=headers) as response:
                if response.status_code in (401, 403):
                    raise PermissionError("服务拒绝查询")
                if response.status_code in (408, 504):
                    raise TimeoutError("服务查询超时")
                if response.status_code != 200 or response.headers.get("content-encoding", "identity").lower() != "identity":
                    raise ValueError("响应状态或编码不受支持")
                if int(response.headers.get("content-length", "0")) > limit:
                    raise ConnectorLimitError("响应超过读取预算")
                async for chunk in response.aiter_bytes():
                    if len(body) + len(chunk) > limit:
                        raise ConnectorLimitError("响应超过读取预算")
                    body.extend(chunk)
        except httpx.TimeoutException as exc:
            raise TimeoutError("请求超时") from exc
    value = json.loads(body.decode("utf-8-sig"), object_pairs_hook=_object, parse_constant=_reject_constant)
    if not isinstance(value, dict):
        raise ValueError("响应必须为 JSON 对象")
    return value


def _evidence(source: _HttpSource, connector: str, request: ConnectorQuery, observed: datetime,
              summary: str, content: dict[str, JsonValue], suffix: str = "") -> Evidence:
    # 防止恢复期间同名登记指向不同服务、标签或配置项。地址和标签原文不进入事件。
    binding = json.dumps(source.to_dict(), sort_keys=True).encode("utf-8")
    prefix = request.query_type.replace(".", "-")
    return Evidence(
        evidence_id=f"{prefix}-{request.query_id}{suffix}", source_name=request.source_name,
        source_type=request.source_type, query_type=request.query_type, query_scope=request.query_scope,
        time_range=request.time_range, observed_at=observed, summary=summary,
        content={**content, "source_binding": hashlib.sha256(binding).hexdigest()},
        provenance={"connector": connector, "query_id": request.query_id},
        sensitivity="internal", redacted=True,
    )


def _nanoseconds(value: datetime) -> int:
    return ((value - _EPOCH) // timedelta(microseconds=1)) * 1000


def _redact_line(line: str) -> str:
    # 先解析结构化日志，避免嵌套对象、转义键或数组中的凭据绕过文本匹配。
    if re.match(r'\s*(?:\{|\[\s*[\[{"])', line):
        try:
            record = json.loads(line, object_pairs_hook=_object, parse_constant=_reject_constant)
        except ValueError:
            return "[REDACTED]"
        return json.dumps(redact(record), ensure_ascii=False, allow_nan=False)
    return redact(line)


class LokiConnector:
    """对固定日志流执行有界搜索或计数，拒绝不完整结果。"""

    name = "loki"
    read_only = True

    def __init__(self, source: LokiSourceConfig, max_input_bytes: int, *,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._source = source.model_copy(deep=True)
        self._limit = max_input_bytes
        self._transport = transport

    async def query(self, request: ConnectorQuery) -> list[Evidence]:
        """以纳秒精度核对窗口，标签只参与匹配，不复制到证据。"""
        source = self._source
        keyword = request.query_scope.get("keyword")
        if (request.source_type != "logs" or request.source_name != source.source_name
                or request.time_range.end > datetime.now(timezone.utc)
                or request.query_type not in {"loki.search", "loki.count"}
                or request.query_scope.keys() - {"keyword"}
                or ("keyword" in request.query_scope and (
                    not isinstance(keyword, str) or not 1 <= len(keyword) <= 256 or not keyword.isprintable()))):
            raise PermissionError("不允许该日志查询")
        selector = ",".join(f'{key}="{value}"' for key, value in sorted(source.labels.items()))
        expression = "{" + selector + "}"
        if keyword:
            expression += " |= " + json.dumps(keyword, ensure_ascii=False)
        start, end = _nanoseconds(request.time_range.start), _nanoseconds(request.time_range.end)
        counting = request.query_type == "loki.count"
        cap = source.max_entries if counting else min(source.max_entries, request.max_results)
        response = await _get_json(source, "/loki/api/v1/query_range", {
            "query": expression, "start": str(start), "end": str(end + 1),
            "direction": "forward", "limit": str(cap + 1),
        }, request.timeout_seconds, self._limit, self._transport)
        data = response["data"]
        if (response.get("status") != "success" or response.get("warnings") or data.get("warnings")
                or data.get("resultType") != "streams" or not isinstance(data["result"], list)):
            raise ValueError("日志响应不完整")
        entries: list[tuple[int, str]] = []
        for stream in data["result"]:
            labels = stream["stream"]
            if (not isinstance(labels, dict) or any(labels.get(k) != v for k, v in source.labels.items())
                    or not isinstance(stream["values"], list)):
                raise ValueError("日志流与登记不匹配")
            for row in stream["values"]:
                if len(entries) >= cap:
                    raise ConnectorLimitError("匹配日志超过上限")
                if (not isinstance(row, list) or len(row) not in (2, 3) or not isinstance(row[0], str)
                        or not re.fullmatch(r"[0-9]{1,20}", row[0]) or not isinstance(row[1], str)
                        or (len(row) == 3 and not isinstance(row[2], dict))):
                    raise ValueError("日志记录非法")
                stamp, line = int(row[0]), row[1]
                if not start <= stamp <= end or (keyword and keyword not in line):
                    raise ValueError("日志记录超出查询范围")
                entries.append((stamp, line))
        if counting:
            return [_evidence(source, self.name, request, request.time_range.end,
                              f"Loki 匹配日志共 {len(entries)} 条", {"count": len(entries)})]
        result = []
        for index, (stamp, line) in enumerate(sorted(entries), 1):
            if index % 64 == 0:
                await asyncio.sleep(0)
            observed = _EPOCH + timedelta(microseconds=stamp // 1000)
            result.append(_evidence(source, self.name, request, observed, "Loki 匹配日志",
                                    {"timestamp_ns": str(stamp), "message": _redact_line(line)}, f"-{index}"))
        return result


class NacosConnector:
    """使用 Nacos v1 配置读取接口，仅允许当前快照。"""

    name = "nacos"
    read_only = True

    def __init__(self, source: NacosSourceConfig, max_input_bytes: int, *,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._source = source.model_copy(deep=True)
        self._limit = max_input_bytes
        self._transport = transport

    async def query(self, request: ConnectorQuery) -> list[Evidence]:
        """按原始顶层键匹配白名单，缺失字段和不安全类型均失败。"""
        source = self._source
        window = request.time_range
        if (request.source_type != "config" or request.source_name != source.source_name
                or request.query_type != "nacos.snapshot" or request.query_scope
                or not window.start <= datetime.now(timezone.utc) <= window.end):
            raise PermissionError("不允许该配置查询或时间窗口")
        params = {"dataId": source.data_id, "group": source.group}
        if source.tenant is not None:
            params["tenant"] = source.tenant
        values = await _get_json(source, "/nacos/v1/cs/configs", params, request.timeout_seconds,
                                 self._limit, self._transport)
        observed = datetime.now(timezone.utc)
        if not window.start <= observed <= window.end:
            raise ValueError("配置采集时间超出窗口")
        selected = {key: values[key] for key in source.fields}
        if any(type(value) not in (int, float, bool) for value in selected.values()):
            raise ValueError("配置字段必须为数值或布尔值")
        return [_evidence(source, self.name, request, observed, "Nacos 当前配置快照",
                          {"snapshot": selected, **selected})]
