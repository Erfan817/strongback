"""Redis/Kafka 固定只读诊断与可选客户端适配的离线验证。"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from strongback.connectors import ConnectorQuery, collect_evidence
from strongback.middleware_connectors import (
    KafkaReadOnlyConnector, KafkaSourceConfig, RedisReadOnlyConnector, RedisSourceConfig, _KafkaReader,
)


def request(kind: str, **updates: object) -> ConnectorQuery:
    """创建覆盖当前时刻的只读查询。"""
    source = kind.split(".")[0]
    now = datetime.now(timezone.utc)
    return ConnectorQuery.model_validate({
        "query_id": "q-1", "source_type": source, "source_name": "orders",
        "query_type": kind, "query_scope": {"group": "orders-workers", "topics": ["orders"]} if source == "kafka" else {},
        "time_range": {"start": (now - timedelta(minutes=1)).isoformat(), "end": (now + timedelta(minutes=1)).isoformat()},
        **updates,
    })


class FakeRedis:
    """只提供统计与慢命令查询，不存在写接口。"""

    def __init__(self, *, failure: Exception | None = None, block: bool = False) -> None:
        self.failure = failure
        self.block = block
        self.closed = False
        self.sections: list[str] = []
        self.slowlog_limit = 0
        self.rows: list[dict[str, object]] = [{
            "id": 2, "start_time": 100, "duration": 500,
            "command": b"SET business-key private-value", "client_address": "private-address",
        }]

    async def info(self, section: str) -> Mapping[str, object]:
        self.sections.append(section)
        if self.block:
            await asyncio.Event().wait()
        if self.failure:
            raise self.failure
        return {"connected_clients": 8, "blocked_clients": 2, "used_memory": 100,
                "keyspace_hits": 90, "keyspace_misses": 10, "private": "secret"}

    async def slowlog_get(self, count: int) -> Sequence[Mapping[str, object]]:
        self.slowlog_limit = count
        return self.rows

    async def aclose(self) -> None:
        self.closed = True


def redis_connector(client: FakeRedis) -> RedisReadOnlyConnector:
    async def connect(config: RedisSourceConfig, timeout: float) -> FakeRedis:
        assert config.source_name == "orders" and timeout > 0
        return client

    return RedisReadOnlyConnector(RedisSourceConfig(source_name="orders"), client_factory=connect)


def test_redis_health_projects_only_numeric_fields_and_hit_rate() -> None:
    client = FakeRedis()
    result = asyncio.run(collect_evidence(redis_connector(client), request("redis.inspect_health")))
    assert result.ok and client.closed
    assert client.sections == ["server", "clients", "memory", "stats"]
    assert result.evidence[0].content["hit_rate"] == 0.9
    assert result.evidence[0].content["blocked_clients"] == 2
    assert "secret" not in result.model_dump_json()
    assert result.stats.evidence_count == 1


def test_redis_slow_commands_never_expose_command_or_client() -> None:
    client = FakeRedis()
    result = asyncio.run(collect_evidence(redis_connector(client), request("redis.inspect_slow_commands")))
    assert result.ok and client.closed
    assert result.evidence[0].content == {"id": 2, "start_time": 100, "duration": 500}
    assert "private" not in result.model_dump_json() and "business-key" not in result.model_dump_json()
    assert client.slowlog_limit == 101


@pytest.mark.parametrize("url", ["redis://user:private@localhost/0", "http://localhost", "rediss://localhost/0?ssl_cert_reqs=none", "redis://localhost/abc"])
def test_redis_rejects_credentials_and_option_override_in_url(url: str) -> None:
    with pytest.raises(ValidationError):
        RedisSourceConfig(source_name="orders", url=url)


@pytest.mark.parametrize("updates", [{"query_type": "redis.execute"}, {"query_scope": {"key": "business"}}, {"source_name": "other"}])
def test_redis_acl_rejects_before_client_calls(updates: dict[str, object]) -> None:
    client = FakeRedis()
    result = asyncio.run(collect_evidence(redis_connector(client), request("redis.inspect_health", **updates)))
    assert result.error.code == "PERMISSION_DENIED" and not client.sections


def test_redis_timeout_failure_and_result_limit_close_client() -> None:
    async def run() -> None:
        slow = FakeRedis(block=True)
        assert (await collect_evidence(redis_connector(slow), request("redis.inspect_health", timeout_seconds=0.01))).error.code == "TIMEOUT"
        assert slow.closed
        bad = FakeRedis(failure=RuntimeError("private-secret"))
        result = await collect_evidence(redis_connector(bad), request("redis.inspect_health"))
        assert result.error.code == "QUERY_FAILED" and bad.closed and "private-secret" not in result.model_dump_json()
        many = FakeRedis()
        many.rows *= 2
        assert (await collect_evidence(redis_connector(many), request("redis.inspect_slow_commands", max_results=1))).error.code == "RESULT_TOO_LARGE"
        assert many.closed

    asyncio.run(run())


class FakeKafkaReader:
    """仅返回预设 offset，不提供消费或提交能力。"""

    def __init__(self, rows: list[dict[str, object]], failure: Exception | None = None) -> None:
        self.rows = rows
        self.failure = failure
        self.calls: list[tuple[str, list[str], int]] = []

    async def read_lag(self, group: str, topics: Sequence[str], timeout: float, max_results: int) -> Sequence[Mapping[str, object]]:
        self.calls.append((group, list(topics), max_results))
        if self.failure:
            raise self.failure
        return self.rows


def kafka_connector(reader: FakeKafkaReader) -> KafkaReadOnlyConnector:
    return KafkaReadOnlyConnector(KafkaSourceConfig(source_name="orders", bootstrap_servers=["127.0.0.1:9092"]), lag_reader=reader)


@pytest.mark.parametrize("current,end,expected", [(10, 15, 5), (None, 15, None), (20, 15, None), (0, 0, 0)])
def test_kafka_computes_lag_and_preserves_unknown_offsets(current: int | None, end: int, expected: int | None) -> None:
    reader = FakeKafkaReader([{"topic": "orders", "partition": 0, "current_offset": current, "log_end_offset": end, "message": "private"}])
    result = asyncio.run(collect_evidence(kafka_connector(reader), request("kafka.inspect_consumer_lag")))
    assert result.ok
    assert result.evidence[0].content["lag"] == expected
    assert "private" not in result.model_dump_json()
    assert reader.calls == [("orders-workers", ["orders"], 100)]


@pytest.mark.parametrize("scope", [{"group": "g", "topics": []}, {"group": "g", "topics": ["orders", "orders"]}, {"group": "g", "topics": ["orders"], "sql": "x"}])
def test_kafka_rejects_invalid_scope_before_reader(scope: dict[str, object]) -> None:
    reader = FakeKafkaReader([])
    result = asyncio.run(collect_evidence(kafka_connector(reader), request("kafka.inspect_consumer_lag", query_scope=scope)))
    assert not result.ok and reader.calls == []


@pytest.mark.parametrize("row", [
    {"topic": "other", "partition": 0, "current_offset": 0, "log_end_offset": 1},
    {"topic": "orders", "partition": -1, "current_offset": 0, "log_end_offset": 1},
    {"topic": "orders", "partition": 0, "current_offset": True, "log_end_offset": 1},
])
def test_kafka_rejects_out_of_scope_and_invalid_offsets(row: dict[str, object]) -> None:
    result = asyncio.run(collect_evidence(kafka_connector(FakeKafkaReader([row])), request("kafka.inspect_consumer_lag")))
    assert result.error.code == "QUERY_FAILED"


def test_kafka_duplicate_partitions_and_query_failure() -> None:
    row = {"topic": "orders", "partition": 0, "current_offset": 0, "log_end_offset": 1}
    duplicate = asyncio.run(collect_evidence(kafka_connector(FakeKafkaReader([row, row])), request("kafka.inspect_consumer_lag")))
    assert not duplicate.ok
    failed = asyncio.run(collect_evidence(kafka_connector(FakeKafkaReader([], RuntimeError("private"))), request("kafka.inspect_consumer_lag")))
    assert failed.error.code == "QUERY_FAILED" and "private" not in failed.model_dump_json()


@pytest.mark.parametrize("brokers", [["user:private@localhost:9092"], ["http://localhost:9092"], ["localhost"], ["localhost:70000"]])
def test_kafka_registration_rejects_embedded_credentials_or_invalid_broker(brokers: list[str]) -> None:
    with pytest.raises(ValidationError):
        KafkaSourceConfig(source_name="orders", bootstrap_servers=brokers)


def test_configured_credentials_never_fall_back_to_anonymous(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("STRONGBACK_TEST_MISSING", raising=False)
    with pytest.raises(ValueError):
        RedisSourceConfig(source_name="orders", password_env="STRONGBACK_TEST_MISSING").resolve_password()
    with pytest.raises(ValidationError):
        KafkaSourceConfig(source_name="orders", bootstrap_servers=["localhost:9092"], username_env="STRONGBACK_TEST_MISSING")
    source = KafkaSourceConfig(source_name="orders", bootstrap_servers=["localhost:9092"], username_env="STRONGBACK_TEST_MISSING", password_env="STRONGBACK_TEST_MISSING")
    with pytest.raises(ValueError):
        source.resolve_credentials()


def test_default_redis_adapter_passes_tls_and_timeout_options(monkeypatch: pytest.MonkeyPatch) -> None:
    from strongback.middleware_connectors import _connect_redis

    client = FakeRedis()
    calls: list[tuple[str, dict[str, object]]] = []

    def from_url(url: str, **kwargs: object) -> FakeRedis:
        calls.append((url, kwargs))
        return client

    monkeypatch.setenv("STRONGBACK_TEST_REDIS", "synthetic-password")
    module = SimpleNamespace(from_url=from_url)
    monkeypatch.setitem(sys.modules, "redis", SimpleNamespace(asyncio=module))
    monkeypatch.setitem(sys.modules, "redis.asyncio", module)
    config = RedisSourceConfig(source_name="orders", password_env="STRONGBACK_TEST_REDIS")
    assert asyncio.run(_connect_redis(config, 2.0)) is client
    assert calls[0][0].startswith("rediss://")
    assert calls[0][1] == {"password": "synthetic-password", "socket_connect_timeout": 2.0,
                           "socket_timeout": 2.0, "ssl_cert_reqs": "required", "ssl_check_hostname": True}


@pytest.mark.parametrize("source,error_module,error_name", [
    ("redis", "redis.exceptions", "AuthenticationError"),
    ("redis", "redis.exceptions", "NoPermissionError"),
    ("kafka", "aiokafka.errors", "GroupAuthorizationFailedError"),
    ("kafka", "aiokafka.errors", "SaslAuthenticationFailedError"),
])
def test_middleware_authentication_errors_are_safe(source: str, error_module: str, error_name: str) -> None:
    error = type(error_name, (RuntimeError,), {"__module__": error_module})("private-credentials")
    connector = redis_connector(FakeRedis(failure=error)) if source == "redis" else kafka_connector(FakeKafkaReader([], error))
    kind = "redis.inspect_health" if source == "redis" else "kafka.inspect_consumer_lag"
    result = asyncio.run(collect_evidence(connector, request(kind)))
    assert result.error.code == "PERMISSION_DENIED"
    assert "private-credentials" not in result.model_dump_json()


def test_kafka_external_cancel_and_timeout_preserve_observation_contract() -> None:
    class SlowReader:
        async def read_lag(self, group: str, topics: Sequence[str], timeout: float, max_results: int) -> list[Mapping[str, object]]:
            await asyncio.Event().wait()
            return []

    async def run() -> None:
        connector = KafkaReadOnlyConnector(KafkaSourceConfig(source_name="orders", bootstrap_servers=["localhost:9092"]), lag_reader=SlowReader())
        result = await collect_evidence(connector, request("kafka.inspect_consumer_lag", timeout_seconds=0.01))
        assert result.error.code == "TIMEOUT" and result.stats.result_bytes == 0
        task = asyncio.create_task(collect_evidence(connector, request("kafka.inspect_consumer_lag")))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())


def test_middleware_registration_is_lazy_and_contains_no_passwords(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from strongback.local_connectors import LocalConnectorConfig, build_local_connectors

    monkeypatch.delenv("STRONGBACK_TEST_MISSING", raising=False)
    config = LocalConnectorConfig.model_validate({
        "redis": {"source_name": "cache", "password_env": "STRONGBACK_TEST_MISSING"},
        "kafka": {"source_name": "events", "bootstrap_servers": ["localhost:9092"],
                  "username_env": "STRONGBACK_TEST_MISSING", "password_env": "STRONGBACK_TEST_MISSING"},
    })
    connectors = build_local_connectors(tmp_path, config)
    assert set(connectors) == {"redis", "kafka"}
    assert all(connector.read_only for connector in connectors.values())


@pytest.mark.parametrize("fail_start,missing_topic", [(False, False), (True, False), (False, True)])
def test_real_kafka_adapter_never_joins_group_or_subscribes(
    monkeypatch: pytest.MonkeyPatch, fail_start: bool, missing_topic: bool,
) -> None:
    from collections import namedtuple

    Partition = namedtuple("Partition", "topic partition")
    created: list[object] = []

    class Consumer:
        def __init__(self, *topics: str, **kwargs: object) -> None:
            assert topics == ()
            assert kwargs["group_id"] is None and kwargs["enable_auto_commit"] is False
            self.closed = False
            created.append(self)

        async def start(self) -> None:
            return None

        async def topics(self) -> set[str]:
            return set() if missing_topic else {"orders"}

        def partitions_for_topic(self, topic: str) -> set[int]:
            return {0}

        async def end_offsets(self, partitions: list[object]) -> dict[object, int]:
            return {partition: 15 for partition in partitions}

        async def stop(self) -> None:
            self.closed = True

    class Admin:
        def __init__(self, **kwargs: object) -> None:
            assert "group_id" not in kwargs
            self.closed = False
            created.append(self)

        async def start(self) -> None:
            if fail_start:
                raise RuntimeError("synthetic-start-failure")

        async def describe_topics(self, topics: list[str] | None = None) -> list[dict[str, object]]:
            assert not missing_topic
            assert topics is None
            return [{"topic": "orders", "error_code": 0, "partitions": [{"partition": 0}]}]

        async def list_consumer_group_offsets(self, group: str, *, partitions: list[object]) -> dict[object, object]:
            assert group == "orders-workers"
            return {partition: SimpleNamespace(offset=10) for partition in partitions}

        async def close(self) -> None:
            self.closed = True

    monkeypatch.setitem(sys.modules, "aiokafka", SimpleNamespace(AIOKafkaConsumer=Consumer, TopicPartition=Partition))
    monkeypatch.setitem(sys.modules, "aiokafka.admin", SimpleNamespace(AIOKafkaAdminClient=Admin))
    reader = _KafkaReader(KafkaSourceConfig(source_name="orders", bootstrap_servers=["localhost:9092"], tls=False))
    if fail_start:
        with pytest.raises(RuntimeError, match="synthetic-start-failure"):
            asyncio.run(reader.read_lag("orders-workers", ["orders"], 3.0, 10))
    elif missing_topic:
        with pytest.raises(ValueError, match="主题不存在"):
            asyncio.run(reader.read_lag("orders-workers", ["orders"], 3.0, 10))
    else:
        rows = asyncio.run(reader.read_lag("orders-workers", ["orders"], 3.0, 10))
        assert rows[0]["current_offset"] == 10 and rows[0]["log_end_offset"] == 15
    assert all(client.closed for client in created)
