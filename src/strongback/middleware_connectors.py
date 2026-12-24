"""Redis 与 Kafka 固定只读诊断，禁止读取业务值、消费消息或提交 offset。"""

from __future__ import annotations

import asyncio
import os
import ssl
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import datetime, timezone
from typing import Protocol, Self
from urllib.parse import urlsplit

from pydantic import Field, field_validator, model_validator

from strongback.connectors import ConnectorLimitError, ConnectorQuery
from strongback.domain import DomainModel, Evidence, NonEmptyText


class RedisSourceConfig(DomainModel):
    """Redis 登记只保存密码环境变量名，URL 不得包含凭据或连接选项。"""

    source_name: NonEmptyText
    url: NonEmptyText = "rediss://127.0.0.1:6379/0"
    password_env: NonEmptyText | None = None

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        """禁止 URL 凭据与 query 覆盖 TLS、密码或超时选项。"""
        parsed = urlsplit(value)
        if (parsed.scheme not in {"redis", "rediss"} or not parsed.hostname
                or parsed.username is not None or parsed.password is not None
                or parsed.query or parsed.fragment):
            raise ValueError("Redis URL 仅允许无凭据的 redis/rediss 地址")
        if parsed.port is not None and not 1 <= parsed.port <= 65535:
            raise ValueError("Redis 端口非法")
        if parsed.path and (not parsed.path.startswith("/") or not parsed.path[1:].isascii()
                            or not parsed.path[1:].isdigit()):
            raise ValueError("Redis 数据库编号非法")
        return value

    def resolve_password(self) -> str | None:
        """查询时读取密码，缺失时拒绝静默降级为无认证。"""
        if self.password_env is None:
            return None
        value = os.environ.get(self.password_env)
        if value is None:
            raise ValueError("缺少 Redis 密码环境变量")
        return value


class RedisClient(Protocol):
    """便于离线测试的最小异步 Redis 客户端接口。"""

    async def info(self, section: str) -> Mapping[str, object]:
        """读取指定 INFO 统计分区。"""
        ...

    async def slowlog_get(self, count: int) -> Sequence[Mapping[str, object]]:
        """读取有界慢命令记录。"""
        ...

    async def aclose(self) -> None:
        """关闭客户端与独立连接池。"""
        ...


RedisClientFactory = Callable[[RedisSourceConfig, float], Awaitable[RedisClient]]

_REDIS_INFO_FIELDS = {
    "server": ("uptime_in_seconds",),
    "clients": ("connected_clients", "blocked_clients"),
    "memory": ("used_memory", "used_memory_peak", "maxmemory"),
    "stats": ("keyspace_hits", "keyspace_misses", "rejected_connections", "evicted_keys"),
}


async def _connect_redis(config: RedisSourceConfig, timeout: float) -> RedisClient:
    import redis.asyncio as redis

    kwargs: dict[str, object] = {
        "socket_connect_timeout": timeout, "socket_timeout": timeout,
        "password": config.resolve_password(),
    }
    if config.url.startswith("rediss://"):
        kwargs.update(ssl_cert_reqs="required", ssl_check_hostname=True)
    return redis.from_url(config.url, **kwargs)


def _nonnegative_integer(value: object) -> int:
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        return int(value)
    raise ValueError("中间件计数指标必须为非负整数")


def _observed(request: ConnectorQuery) -> datetime:
    now = datetime.now(timezone.utc)
    if not request.time_range.start <= now <= request.time_range.end:
        raise ValueError("当前观测时刻不在查询窗口内")
    return now


async def _close_client(close: Callable[[], Awaitable[None]]) -> None:
    # 独立连接限定清理等待，避免驱动 close 永久挂起阻止 wait_for 结束。
    try:
        await asyncio.wait_for(close(), timeout=0.25)
    except asyncio.TimeoutError as exc:
        raise TimeoutError("中间件客户端关闭超时") from exc


def _evidence(
    connector: str, request: ConnectorQuery, content: dict[str, object],
    observed: datetime, summary: str, index: int = 1,
) -> Evidence:
    return Evidence(
        evidence_id=f"{connector}-{request.query_id}-{index}", source_type=connector,
        source_name=request.source_name, query_type=request.query_type,
        time_range=request.time_range, query_scope=request.query_scope, observed_at=observed,
        summary=summary, content=content, provenance={"connector": connector, "query_id": request.query_id},
        sensitivity="internal", redacted=True,
    )


class RedisReadOnlyConnector:
    """只开放 INFO 与 SLOWLOG GET，事件不包含业务值、命令、客户端地址。"""

    name = "redis"
    read_only = True

    def __init__(self, config: RedisSourceConfig, *, client_factory: RedisClientFactory | None = None) -> None:
        self.config = config
        self._connect = client_factory or _connect_redis

    async def query(self, request: ConnectorQuery) -> list[Evidence]:
        """投影数值白名单，Redis 认证与 ACL 拒绝转为权限错误。"""
        try:
            return await self._query(request)
        except Exception as exc:
            if type(exc).__module__.startswith("redis.") and type(exc).__name__ in {
                "AuthenticationError", "AuthorizationError", "NoPermissionError",
            }:
                raise PermissionError("Redis 认证失败或权限不足") from exc
            raise

    async def _query(self, request: ConnectorQuery) -> list[Evidence]:
        if (request.source_type != self.name or request.source_name != self.config.source_name
                or request.query_type not in {"redis.inspect_health", "redis.inspect_slow_commands"}
                or request.query_scope):
            raise PermissionError("不允许该 Redis 数据源、查询类型或范围")
        _observed(request)
        client = await self._connect(self.config, request.timeout_seconds)
        try:
            if request.query_type == "redis.inspect_health":
                content: dict[str, object] = {}
                for section, fields in _REDIS_INFO_FIELDS.items():
                    values = await client.info(section)
                    for key in fields:
                        if key in values:
                            content[key] = _nonnegative_integer(values[key])
                if not content:
                    raise ValueError("Redis 未返回允许的统计指标")
                hits, misses = content.get("keyspace_hits"), content.get("keyspace_misses")
                if type(hits) is int and type(misses) is int:
                    content["hit_rate"] = hits / (hits + misses) if hits + misses else None
                return [_evidence(self.name, request, content, _observed(request), "Redis 当前健康统计")]
            rows = await client.slowlog_get(request.max_results + 1)
            if len(rows) > request.max_results:
                raise ConnectorLimitError("Redis 慢命令条数超过预算")
            observed = _observed(request)
            result = []
            for index, row in enumerate(rows, start=1):
                # redis-py 返回 duration（微秒），不复制 command/client_address/client_name。
                content = {key: _nonnegative_integer(row.get(key)) for key in ("id", "start_time", "duration")}
                result.append(_evidence(self.name, request, content, observed, "Redis 慢命令数值摘要", index))
            return result
        finally:
            await _close_client(client.aclose)


class KafkaSourceConfig(DomainModel):
    """Kafka 只保存 broker 地址及可选 SASL 环境变量名。"""

    source_name: NonEmptyText
    bootstrap_servers: list[NonEmptyText] = Field(min_length=1, max_length=32)
    tls: bool = True
    username_env: NonEmptyText | None = None
    password_env: NonEmptyText | None = None

    @field_validator("bootstrap_servers")
    @classmethod
    def validate_brokers(cls, values: list[str]) -> list[str]:
        """登记 broker 只允许 host:port，禁止内嵌认证数据。"""
        for value in values:
            parsed = urlsplit("//" + value)
            if (not parsed.hostname or parsed.port is None or not 1 <= parsed.port <= 65535
                    or parsed.username is not None or parsed.path or parsed.query or parsed.fragment):
                raise ValueError("Kafka broker 必须为无凭据 host:port")
        return values

    @model_validator(mode="after")
    def validate_credentials(self) -> Self:
        """SASL 用户名与密码环境变量必须同时登记。"""
        if bool(self.username_env) != bool(self.password_env):
            raise ValueError("Kafka SASL 凭据必须成对登记")
        return self

    def resolve_credentials(self) -> tuple[str | None, str | None]:
        """缺失已登记的环境变量时拒绝无认证降级。"""
        if self.username_env is None:
            return None, None
        username, password = os.environ.get(self.username_env), os.environ.get(self.password_env)
        if username is None or password is None:
            raise ValueError("缺少 Kafka SASL 环境变量")
        return username, password


class KafkaLagReader(Protocol):
    """返回指定 group/topic 的 offset，不改变 group 成员或 offset。"""

    async def read_lag(
        self, group: str, topics: Sequence[str], timeout: float, max_results: int,
    ) -> Sequence[Mapping[str, object]]:
        """读取 current_offset 与 log_end_offset，未提交位置保留为 None。"""
        ...


class _KafkaReader:
    def __init__(self, config: KafkaSourceConfig) -> None:
        self.config = config

    async def read_lag(
        self, group: str, topics: Sequence[str], timeout: float, max_results: int,
    ) -> Sequence[Mapping[str, object]]:
        from aiokafka import AIOKafkaConsumer, TopicPartition
        from aiokafka.admin import AIOKafkaAdminClient

        username, password = self.config.resolve_credentials()
        kwargs: dict[str, object] = {
            "bootstrap_servers": self.config.bootstrap_servers,
            "request_timeout_ms": max(1000, int(timeout * 1000)),
            "security_protocol": "SSL" if self.config.tls else "PLAINTEXT",
        }
        if self.config.tls:
            kwargs["ssl_context"] = ssl.create_default_context()
        if username is not None:
            kwargs.update(security_protocol="SASL_SSL" if self.config.tls else "SASL_PLAINTEXT",
                          sasl_plain_username=username, sasl_plain_password=password, sasl_mechanism="PLAIN")
        # 不订阅任何 topic，也不设置目标 group_id，避免 JoinGroup/rebalance 和消费。
        consumer = AIOKafkaConsumer(group_id=None, enable_auto_commit=False, **kwargs)
        admin = AIOKafkaAdminClient(**kwargs)
        try:
            await consumer.start()
            await admin.start()
            partitions = []
            # 先请求全部可见主题，未知主题在任何定向 offset 请求前失败。
            available = await consumer.topics()
            if not set(topics) <= available:
                raise ValueError("Kafka 主题不存在或不可见")
            # topics() 返回独立 metadata，不保证更新 consumer 的分区缓存。
            descriptions = await admin.describe_topics()
            by_topic = {item["topic"]: item for item in descriptions}
            for topic in topics:
                description = by_topic.get(topic)
                if not description or description.get("error_code", 0):
                    raise ValueError("Kafka 主题元数据不可用")
                numbers = [item["partition"] for item in description["partitions"]]
                if not numbers:
                    raise ValueError("Kafka 主题不存在或无可见分区")
                for number in sorted(numbers):
                    partitions.append(TopicPartition(topic, number))
                    if len(partitions) > max_results:
                        raise ConnectorLimitError("Kafka 分区数超过预算")
            committed = await admin.list_consumer_group_offsets(group, partitions=partitions)
            ends = await consumer.end_offsets(partitions)
            rows = []
            for partition in partitions:
                offset = committed.get(partition)
                current = offset.offset if offset is not None and offset.offset >= 0 else None
                rows.append({"topic": partition.topic, "partition": partition.partition,
                             "current_offset": current, "log_end_offset": ends[partition]})
            return rows
        finally:
            # 两个客户端即使启动中失败也分别清理。
            try:
                await _close_client(admin.close)
            finally:
                await _close_client(consumer.stop)


class KafkaReadOnlyConnector:
    """读取 consumer lag，缺失提交位置时保留未知值，不伪造 offset=0。"""

    name = "kafka"
    read_only = True

    def __init__(self, config: KafkaSourceConfig, *, lag_reader: KafkaLagReader | None = None) -> None:
        self.config = config
        self._reader = lag_reader or _KafkaReader(config)

    async def query(self, request: ConnectorQuery) -> list[Evidence]:
        """校验范围与分区来源，异常交由统一 Observation 处理。"""
        try:
            return await self._query(request)
        except Exception as exc:
            if type(exc).__module__.startswith("aiokafka.") and type(exc).__name__ in {
                "AuthenticationFailedError", "SaslAuthenticationFailedError",
                "TopicAuthorizationFailedError", "GroupAuthorizationFailedError", "ClusterAuthorizationFailedError",
            }:
                raise PermissionError("Kafka 认证失败或权限不足") from exc
            raise

    async def _query(self, request: ConnectorQuery) -> list[Evidence]:
        if (request.source_type != self.name or request.source_name != self.config.source_name
                or request.query_type != "kafka.inspect_consumer_lag"):
            raise PermissionError("不允许该 Kafka 数据源或查询类型")
        if set(request.query_scope) != {"group", "topics"}:
            raise ValueError("Kafka 范围仅允许 group/topics")
        group, topics = request.query_scope["group"], request.query_scope["topics"]
        if (not isinstance(group, str) or not group.strip() or not isinstance(topics, list)
                or not topics or len(topics) > request.max_results
                or not all(isinstance(item, str) and item.strip() for item in topics)
                or len(topics) != len(set(topics))):
            raise ValueError("Kafka 必须指定非空 group 和不重复的 topics")
        _observed(request)
        rows = await self._reader.read_lag(group, topics, request.timeout_seconds, request.max_results)
        if len(rows) > request.max_results:
            raise ConnectorLimitError("Kafka 分区结果超过预算")
        observed = _observed(request)
        seen: set[tuple[str, int]] = set()
        result = []
        for index, row in enumerate(rows, start=1):
            topic, partition = row.get("topic"), _nonnegative_integer(row.get("partition"))
            if not isinstance(topic, str) or topic not in topics or (topic, partition) in seen:
                raise ValueError("Kafka 返回重复或范围外分区")
            seen.add((topic, partition))
            current = row.get("current_offset")
            current = _nonnegative_integer(current) if current is not None else None
            end = _nonnegative_integer(row.get("log_end_offset"))
            # 截断或 offset 重置导致提交位置超过日志末尾时不把负数伪装成零 lag。
            lag = end - current if current is not None and current <= end else None
            result.append(_evidence(self.name, request, {
                "topic": topic, "partition": partition, "current_offset": current,
                "log_end_offset": end, "lag": lag,
            }, observed, "Kafka consumer group 分区积压统计", index))
        return result
