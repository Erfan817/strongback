"""读取显式登记的本地日志与配置快照，复用沙箱和统一 Observation。"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path, PureWindowsPath
from typing import Any

from strongback.connectors import (
    Connector, ConnectorLimitError, ConnectorPage, ConnectorQuery, redact, is_sensitive_key,
)
from strongback.remote_connectors import (
    LokiConnector, LokiSourceConfig, NacosConnector, NacosSourceConfig,
)
from pydantic import Field

from strongback.domain import DomainModel, Evidence, NonEmptyText
from strongback.tools import SandboxError, Workspace
from strongback.mysql_connector import MySQLReadOnlyConnector, MySQLSourceConfig
from strongback.middleware_connectors import (
    RedisReadOnlyConnector, RedisSourceConfig, KafkaReadOnlyConnector, KafkaSourceConfig,
)

_DEFAULT_INPUT_BYTES = 2 * 1024 * 1024


def _parse_timestamp(value: object) -> datetime:
    if not isinstance(value, str):
        raise ValueError("时间戳必须为字符串")
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("时间戳必须带时区")
    return parsed


def _reject_constant(value: str) -> None:
    raise ValueError("不接受非标准 JSON 数值")


def _parse_object(text: str) -> dict[str, Any]:
    value = json.loads(text, parse_constant=_reject_constant)
    if not isinstance(value, dict):
        raise ValueError("JSON 根节点必须为对象")
    return value


def _resolve_registered(workspace: Workspace, relative: str) -> Path:
    # 在非 Windows 系统上也拒绝 Windows 绝对路径，保持数据源登记可移植。
    candidate = PureWindowsPath(relative)
    if candidate.drive or candidate.root:
        raise SandboxError("数据源登记必须为工作区相对路径")
    return workspace.resolve_safe(relative)


async def _read_limited(workspace: Workspace, relative: str, limit: int) -> str:
    # 每次查询重新解析路径，避免登记后文件被换成越界符号链接。
    try:
        path = _resolve_registered(workspace, relative)
    except SandboxError as exc:
        raise PermissionError("文件路径不在工作区内") from exc
    if not path.is_file():
        raise ValueError("数据源必须为普通文件")
    chunks: list[bytes] = []
    total = 0
    with path.open("rb") as stream:
        while True:
            chunk = stream.read(min(65536, limit - total + 1))
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                raise ConnectorLimitError("数据源文件超过读取预算")
            chunks.append(chunk)
            await asyncio.sleep(0)
    return b"".join(chunks).decode("utf-8-sig")


class LocalConnectorConfig(DomainModel):
    """仅由本地调用方登记的文件数据源配置，不包含网络凭据。"""

    logs: dict[NonEmptyText, NonEmptyText] = Field(default_factory=dict)
    config_source: NonEmptyText = "config"
    snapshots: dict[NonEmptyText, NonEmptyText] = Field(default_factory=dict)
    max_input_bytes: int = Field(default=_DEFAULT_INPUT_BYTES, ge=1, le=100000000)
    mysql: MySQLSourceConfig | None = None
    redis: RedisSourceConfig | None = None
    kafka: KafkaSourceConfig | None = None
    loki: LokiSourceConfig | None = None
    nacos: NacosSourceConfig | None = None

    def require_local_files(self) -> None:
        """桌面创建和恢复仅允许文件登记，新增数据源默认拒绝。"""
        allowed = {"logs", "config_source", "snapshots", "max_input_bytes"}
        if self.model_dump(exclude_none=True).keys() - allowed:
            raise ValueError("桌面调查暂不接受远程数据源登记")


def build_local_connectors(
    workspace: Workspace | Path | str, config: LocalConnectorConfig,
) -> dict[str, Connector]:
    """将严格配置转换为本地连接器注册表，路径统一经过工作区沙箱。"""
    config = LocalConnectorConfig.model_validate(config.to_dict())
    result: dict[str, Connector] = {}
    if config.logs:
        result["local-logs"] = LocalJsonlLogConnector(
            workspace, paths=config.logs, max_input_bytes=config.max_input_bytes,
        )
    if config.snapshots:
        result["local-config"] = LocalConfigSnapshotConnector(
            workspace, snapshots=config.snapshots, source_name=config.config_source,
            max_input_bytes=config.max_input_bytes,
        )
    if config.mysql is not None:
        source = config.mysql
        if source.ca_file is not None:
            sandbox = workspace if isinstance(workspace, Workspace) else Workspace(workspace)
            source = source.model_copy(update={"ca_file": str(_resolve_registered(sandbox, source.ca_file))})
        result["mysql"] = MySQLReadOnlyConnector(source)
    if config.redis is not None:
        result["redis"] = RedisReadOnlyConnector(config.redis)
    if config.kafka is not None:
        result["kafka"] = KafkaReadOnlyConnector(config.kafka)
    if config.loki is not None:
        result["loki"] = LokiConnector(config.loki, config.max_input_bytes)
    if config.nacos is not None:
        result["nacos"] = NacosConnector(config.nacos, config.max_input_bytes)
    return result


class LocalJsonlLogConnector:
    """读取登记的 JSONL 日志，按时间窗口、关键词和级别筛选。"""

    read_only = True

    def __init__(
        self, workspace: Workspace | Path | str, *, paths: Mapping[str, str],
        max_input_bytes: int = _DEFAULT_INPUT_BYTES,
    ) -> None:
        self.workspace = workspace if isinstance(workspace, Workspace) else Workspace(workspace)
        self.name = "local-logs"
        if type(max_input_bytes) is not int or max_input_bytes < 1:
            raise ValueError("读取预算必须为正整数")
        self.max_input_bytes = max_input_bytes
        self._paths = dict(paths)
        for relative in self._paths.values():
            _resolve_registered(self.workspace, relative)

    async def query(self, request: ConnectorQuery) -> list[Evidence] | ConnectorPage:
        """读取有界文件，分页游标绑定内容与过滤条件，变化时拒绝续页。"""
        if request.source_type != "logs" or request.query_type not in {"logs.search", "logs.count", "logs.search_page"}:
            raise PermissionError("不允许该查询类型")
        relative = self._paths.get(request.source_name)
        if relative is None:
            raise PermissionError("日志数据源未登记")
        paged = request.query_type == "logs.search_page"
        allowed = {"keyword", "level", "cursor"} if paged else {"keyword", "level"}
        if set(request.query_scope) - allowed:
            raise ValueError("日志查询范围包含不支持字段")
        keyword, level = request.query_scope.get("keyword"), request.query_scope.get("level")
        if any(value is not None and not isinstance(value, str) for value in (keyword, level)):
            raise ValueError("日志过滤条件必须为字符串")
        text = await _read_limited(self.workspace, relative, self.max_input_bytes)
        scope = {key: value for key, value in request.query_scope.items() if key != "cursor"}
        binding = hashlib.sha256(json.dumps({
            "text": text, "source": request.source_name, "path": relative,
            "window": request.time_range.to_dict(), "scope": scope,
        }, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
        after_line = 0
        if paged and "cursor" in request.query_scope:
            cursor = request.query_scope["cursor"]
            if not isinstance(cursor, str) or len(cursor) > 1024:
                raise ValueError("分页游标非法")
            try:
                data = json.loads(base64.b64decode(cursor, altchars=b"-_", validate=True))
                if (not isinstance(data, dict) or set(data) != {"binding", "after_line"} or data["binding"] != binding
                        or type(data["after_line"]) is not int or data["after_line"] < 1):
                    raise ValueError("分页游标与文件或过滤条件不一致")
                after_line = data["after_line"]
            except (ValueError, TypeError, binascii.Error) as exc:
                raise ValueError("分页游标非法或已经失效") from exc
        results: list[Evidence] = []
        matched = 0
        more = False
        last_line = after_line
        result_size = 2
        for line_number, line in enumerate(text.splitlines(), start=1):
            if line_number % 64 == 0:
                await asyncio.sleep(0)
            if not line.strip():
                continue
            record = _parse_object(line)
            observed = _parse_timestamp(record.get("ts"))
            message = record.get("message")
            if not isinstance(message, str):
                raise ValueError("日志 message 必须为字符串")
            if not request.time_range.start <= observed <= request.time_range.end:
                continue
            if (keyword and keyword not in message) or (level and record.get("level") != level):
                continue
            matched += 1
            if request.query_type == "logs.count":
                continue
            if paged and (line_number <= after_line or more):
                continue
            item = Evidence(
                evidence_id=f"log-{request.query_id}-{line_number}", source_type="logs",
                source_name=request.source_name, query_type=request.query_type,
                time_range=request.time_range, query_scope=request.query_scope,
                observed_at=observed, summary=redact(message) or "日志记录",
                content={"line": line_number, "record": redact(record)},
                provenance={"connector": self.name, "query_id": request.query_id},
                sensitivity="internal", redacted=True,
            )
            if paged:
                item_bytes = len(json.dumps(item.to_dict(), ensure_ascii=False, allow_nan=False).encode("utf-8"))
                addition = item_bytes + (2 if results else 0)
                if len(results) >= request.max_results or result_size + addition > request.max_bytes:
                    if not results:
                        raise ConnectorLimitError("单条日志证据超过结果预算")
                    more = True
                    continue
                result_size += addition
                last_line = line_number
            results.append(item)
            if len(results) > request.max_results:
                raise ConnectorLimitError("命中日志条数超过预算，请缩小查询范围")
        if request.query_type == "logs.count":
            return [Evidence(
                evidence_id=f"log-count-{request.query_id}", source_type="logs",
                source_name=request.source_name, query_type=request.query_type,
                time_range=request.time_range, query_scope=request.query_scope,
                observed_at=request.time_range.end, summary=f"查询窗口内匹配日志共 {matched} 条",
                content={"count": matched},
                provenance={"connector": self.name, "query_id": request.query_id},
                sensitivity="internal", redacted=True,
            )]
        if paged:
            if after_line > len(text.splitlines()):
                raise ValueError("分页游标行号超出文件")
            cursor = base64.urlsafe_b64encode(json.dumps({
                "binding": binding, "after_line": last_line,
            }, separators=(",", ":")).encode()).decode() if more else None
            return ConnectorPage(evidence=results, next_cursor=cursor)
        return results


class LocalConfigSnapshotConnector:
    """读取已登记 JSON 配置快照，支持快照和两个版本的顶层差异。"""

    read_only = True

    def __init__(
        self, workspace: Workspace | Path | str, *, snapshots: Mapping[str, str],
        source_name: str, max_input_bytes: int = _DEFAULT_INPUT_BYTES,
    ) -> None:
        self.workspace = workspace if isinstance(workspace, Workspace) else Workspace(workspace)
        self.name = "local-config"
        if not source_name.strip() or type(max_input_bytes) is not int or max_input_bytes < 1:
            raise ValueError("数据源名称和读取预算非法")
        self.source_name = source_name
        self.max_input_bytes = max_input_bytes
        self._snapshots = dict(snapshots)
        for relative in self._snapshots.values():
            _resolve_registered(self.workspace, relative)

    async def _load(self, name: str) -> tuple[dict[str, Any], datetime]:
        relative = self._snapshots.get(name)
        if relative is None:
            raise PermissionError("配置快照未登记")
        payload = _parse_object(await _read_limited(self.workspace, relative, self.max_input_bytes))
        observed = _parse_timestamp(payload.get("captured_at"))
        values = payload.get("values")
        if not isinstance(values, dict):
            raise ValueError("配置快照 values 必须为对象")
        return values, observed

    async def query(self, request: ConnectorQuery) -> list[Evidence]:
        """返回当前快照或带前后采集时间的差异，敏感字段变更仅显示脱敏值。"""
        if (request.source_type != "config" or request.source_name != self.source_name
                or request.query_type not in {"config.snapshot", "config.diff"}):
            raise PermissionError("不允许该数据源或查询类型")
        allowed = {"current"} if request.query_type == "config.snapshot" else {"current", "previous"}
        if set(request.query_scope) != allowed or any(
            not isinstance(value, str) for value in request.query_scope.values()
        ):
            raise ValueError("配置范围必须为已登记的快照名")
        current = request.query_scope["current"]
        current_values, observed = await self._load(current)
        if not request.time_range.start <= observed <= request.time_range.end:
            raise ValueError("当前快照时间不在查询窗口内")
        if request.query_type == "config.snapshot":
            content = {"snapshot": redact(current_values), "captured_at": observed.isoformat()}
            summary = "本地配置快照"
        else:
            previous_values, previous_time = await self._load(request.query_scope["previous"])
            if previous_time > observed:
                raise ValueError("旧快照不得晚于当前快照")
            changed = {}
            for key in sorted(set(previous_values) | set(current_values)):
                before_present, after_present = key in previous_values, key in current_values
                before, after = previous_values.get(key), current_values.get(key)
                if before_present != after_present or json.dumps(before, sort_keys=True) != json.dumps(after, sort_keys=True):
                    secret = is_sensitive_key(key)
                    changed[key] = {
                        "before_present": before_present, "after_present": after_present,
                        "before": "[REDACTED]" if secret and before_present else redact(before),
                        "after": "[REDACTED]" if secret and after_present else redact(after),
                    }
            content = {"changed": changed, "previous_captured_at": previous_time.isoformat(),
                       "captured_at": observed.isoformat()}
            summary = f"本地配置快照差异，共 {len(changed)} 项"
        return [Evidence(
            evidence_id=f"config-{request.query_id}", source_type="config", source_name=request.source_name,
            query_type=request.query_type, time_range=request.time_range, query_scope=request.query_scope,
            observed_at=observed, summary=summary, content=content,
            provenance={"connector": self.name, "query_id": request.query_id},
            sensitivity="internal", redacted=True,
        )]
