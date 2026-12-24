"""MySQL 固定只读查询、取消回收与故障 Observation 的离线假驱动测试。"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Mapping, Sequence

import pytest

from strongback.connectors import ConnectorQuery, collect_evidence
from strongback.mysql_connector import MySQLConnectorConfig, MySQLReadOnlyConnector


class FakeCursor:
    """记录语句和参数的离线游标，不接触真实数据库。"""

    def __init__(self, rows: Sequence[Mapping[str, object]], *, failure: Exception | None = None,
                 block: bool = False) -> None:
        self.rows = rows
        self.failure = failure
        self.block = block
        self.calls: list[tuple[str, tuple[object, ...]]] = []
        self.closed = False

    async def execute(self, sql: str, args: tuple[object, ...] = ()) -> object:
        self.calls.append((sql, args))
        if sql.startswith("SELECT"):
            if self.block:
                await asyncio.Event().wait()
            if self.failure:
                raise self.failure
        return 0

    async def fetchmany(self, size: int) -> Sequence[Mapping[str, object]]:
        return self.rows[:size]

    async def close(self) -> None:
        self.closed = True


class FakeConnection:
    """记录连接是否在所有退出路径被释放。"""

    def __init__(self, cursor: FakeCursor) -> None:
        self.value = cursor
        self.closed = False

    async def cursor(self) -> FakeCursor:
        return self.value

    def close(self) -> None:
        self.closed = True


def config() -> MySQLConnectorConfig:
    """使用仅测试用途的合成凭据。"""
    return MySQLConnectorConfig(source_name="orders-db", user="diagnostic-reader", password="synthetic-secret")


def request(query_type: str = "mysql.inspect_connections", **updates: object) -> ConnectorQuery:
    """当前状态查询必须使用包含当前时刻的窗口。"""
    now = datetime.now(timezone.utc)
    return ConnectorQuery.model_validate({
        "query_id": "q-db", "source_type": "mysql", "source_name": "orders-db",
        "query_type": query_type, "query_scope": {},
        "time_range": {"start": (now - timedelta(minutes=1)).isoformat(),
                       "end": (now + timedelta(minutes=1)).isoformat()},
        **updates,
    })


def connector_for(cursor: FakeCursor) -> tuple[MySQLReadOnlyConnector, FakeConnection]:
    """注入无需 aiomysql 安装或网络的异步连接工厂。"""
    connection = FakeConnection(cursor)

    async def connect(settings: MySQLConnectorConfig, timeout: float) -> FakeConnection:
        assert settings.source_name == "orders-db"
        assert timeout > 0
        return connection

    return MySQLReadOnlyConnector(config(), connection_factory=connect), connection


@pytest.mark.parametrize("query_type,rows,fields", [
    ("mysql.inspect_connections", [{"metric": "Threads_connected", "value": "12", "sql": "private"}], {"metric": "Threads_connected", "value": 12}),
    ("mysql.inspect_lock_waits", [{"waiting_requests": 2, "sql": "private"}], {"waiting_requests": 2}),
    ("mysql.inspect_slow_queries", [{"executions": 3, "total_wait_ps": 400, "max_wait_ps": 200, "DIGEST_TEXT": "private"}], {"executions": 3, "total_wait_ps": 400, "max_wait_ps": 200}),
])
def test_fixed_queries_are_read_only_and_project_numeric_fields(
    query_type: str, rows: list[dict[str, object]], fields: dict[str, object],
) -> None:
    cursor = FakeCursor(rows)
    connector, connection = connector_for(cursor)
    query = request(query_type)
    result = asyncio.run(collect_evidence(connector, query))
    assert result.ok
    assert result.evidence[0].content == fields
    assert "private" not in result.model_dump_json()
    assert cursor.calls[0] == ("SET SESSION TRANSACTION READ ONLY", ())
    assert cursor.calls[1][0] == "SET SESSION MAX_EXECUTION_TIME = %s"
    assert cursor.calls[2][0].startswith("SELECT") and cursor.calls[2][1] == (101,)
    assert connection.closed
    assert result.evidence[0].query_scope == {}
    assert result.evidence[0].provenance.connector == "mysql"


@pytest.mark.parametrize("updates", [
    {"query_type": "execute_sql"}, {"query_scope": {"sql": "DROP TABLE orders"}},
    {"source_name": "other-db"}, {"source_type": "config"},
])
def test_unapproved_queries_are_rejected_before_connect(updates: dict[str, object]) -> None:
    cursor = FakeCursor([])
    connector, connection = connector_for(cursor)
    result = asyncio.run(collect_evidence(connector, request(**updates)))
    assert not result.ok and result.error.code == "PERMISSION_DENIED"
    assert not connection.closed and not cursor.calls


def test_historical_window_is_not_falsely_labeled_as_current_metrics() -> None:
    connector, connection = connector_for(FakeCursor([]))
    result = asyncio.run(collect_evidence(connector, request(time_range={
        "start": "2020-01-01T00:00:00Z", "end": "2020-01-01T00:01:00Z",
    })))
    assert not result.ok and result.error.code == "QUERY_FAILED"
    assert not connection.closed


@pytest.mark.parametrize("failure,code", [
    (TimeoutError("private-secret"), "TIMEOUT"),
    (PermissionError("private-secret"), "PERMISSION_DENIED"),
    (RuntimeError("private-secret"), "QUERY_FAILED"),
])
def test_database_failure_is_safe_and_closes_connection(failure: Exception, code: str) -> None:
    cursor = FakeCursor([], failure=failure)
    connector, connection = connector_for(cursor)
    result = asyncio.run(collect_evidence(connector, request()))
    assert not result.ok and result.error.code == code
    assert "private-secret" not in result.model_dump_json()
    assert connection.closed


@pytest.mark.parametrize("code", [1044, 1045, 1142, 1227, 1370])
def test_driver_permission_codes_become_safe_permission_observations(code: int) -> None:
    cursor = FakeCursor([], failure=RuntimeError(code, "synthetic-private-permission-detail"))
    connector, connection = connector_for(cursor)
    result = asyncio.run(collect_evidence(connector, request()))
    assert not result.ok and result.error.code == "PERMISSION_DENIED"
    assert "synthetic-private-permission-detail" not in result.model_dump_json()
    assert connection.closed


def test_timeout_and_external_cancellation_close_connection() -> None:
    async def run() -> None:
        cursor = FakeCursor([], block=True)
        connector, connection = connector_for(cursor)
        result = await collect_evidence(connector, request(timeout_seconds=0.01))
        assert result.error.code == "TIMEOUT"
        assert connection.closed
        second, second_connection = connector_for(FakeCursor([], block=True))
        task = asyncio.create_task(collect_evidence(second, request()))
        while not second_connection.value.calls:
            await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert second_connection.closed

    asyncio.run(run())


@pytest.mark.parametrize("rows", [
    [{"metric": "Threads_connected", "value": "12"}] * 2,
])
def test_result_limit_closes_resources(rows: list[dict[str, object]]) -> None:
    cursor = FakeCursor(rows)
    connector, connection = connector_for(cursor)
    result = asyncio.run(collect_evidence(connector, request(max_results=1)))
    assert result.error.code == "RESULT_TOO_LARGE"
    assert connection.closed


@pytest.mark.parametrize("row", [
    {"metric": "password", "value": "secret"},
    {"metric": "Threads_connected", "value": True},
    {"metric": "Threads_connected", "value": -1},
    {"metric": "Threads_connected", "value": "12; SELECT secret"},
])
def test_unexpected_driver_values_are_rejected(row: dict[str, object]) -> None:
    connector, connection = connector_for(FakeCursor([row]))
    result = asyncio.run(collect_evidence(connector, request()))
    assert not result.ok and result.error.code == "QUERY_FAILED"
    assert connection.closed
    assert "secret" not in result.model_dump_json()


def test_missing_password_becomes_query_observation(monkeypatch: pytest.MonkeyPatch) -> None:
    from strongback.mysql_connector import MySQLSourceConfig

    monkeypatch.delenv("STRONGBACK_TEST_MISSING_MYSQL", raising=False)
    source = MySQLSourceConfig(source_name="orders-db", user="reader", password_env="STRONGBACK_TEST_MISSING_MYSQL")
    result = asyncio.run(collect_evidence(MySQLReadOnlyConnector(source), request()))
    assert not result.ok and result.error.code == "QUERY_FAILED"
    assert "STRONGBACK_TEST_MISSING_MYSQL" not in result.model_dump_json()


def test_blocking_cursor_close_cannot_delay_transport_cleanup() -> None:
    class BlockingCloseCursor(FakeCursor):
        async def close(self) -> None:
            await asyncio.Event().wait()

    async def run() -> None:
        cursor = BlockingCloseCursor([], block=True)
        connector, connection = connector_for(cursor)
        result = await asyncio.wait_for(collect_evidence(connector, request(timeout_seconds=0.01)), timeout=0.5)
        assert result.error.code == "TIMEOUT"
        assert connection.closed

    asyncio.run(run())


def test_mysql_registration_resolves_password_only_at_query_time(monkeypatch: pytest.MonkeyPatch) -> None:
    from strongback.mysql_connector import MySQLSourceConfig

    monkeypatch.setenv("STRONGBACK_TEST_MYSQL", "synthetic-lazy-password")
    source = MySQLSourceConfig(source_name="orders-db", user="reader", password_env="STRONGBACK_TEST_MYSQL")
    connection = FakeConnection(FakeCursor([]))

    async def connect(settings: MySQLConnectorConfig, timeout: float) -> FakeConnection:
        assert settings.password.get_secret_value() == "synthetic-lazy-password"
        return connection

    result = asyncio.run(collect_evidence(MySQLReadOnlyConnector(source, connection_factory=connect), request()))
    assert result.ok and connection.closed
    assert "synthetic-lazy-password" not in result.model_dump_json()


def test_default_driver_preserves_tls_verification_and_explicit_ca(monkeypatch: pytest.MonkeyPatch) -> None:
    import ssl
    import sys
    from types import SimpleNamespace
    from strongback.mysql_connector import _connect

    seen: list[dict[str, object]] = []
    marker = FakeConnection(FakeCursor([{"Value": "TLS_AES_256_GCM_SHA384"}]))

    async def connect(**kwargs: object) -> object:
        seen.append(kwargs)
        return marker

    contexts = []

    def create_context(*, cafile: str | None = None) -> ssl.SSLContext:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        contexts.append((cafile, context))
        return context

    monkeypatch.setitem(sys.modules, "aiomysql", SimpleNamespace(connect=connect, DictCursor=object()))
    monkeypatch.setattr("strongback.mysql_connector.ssl.create_default_context", create_context)
    settings = config().model_copy(update={"ca_file": "test-ca.pem"})
    assert asyncio.run(_connect(settings, 3.0)) is marker
    assert contexts[0][0] == "test-ca.pem"
    assert contexts[0][1].verify_mode == ssl.CERT_REQUIRED and contexts[0][1].check_hostname
    assert seen[0]["ssl"] is contexts[0][1]
    assert seen[0]["password"] == "synthetic-secret"
    assert asyncio.run(_connect(settings.model_copy(update={"tls": False}), 3.0)) is marker
    assert seen[1]["ssl"] is None


def test_tls_cannot_silently_downgrade_to_plaintext(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys
    from types import SimpleNamespace
    from strongback.mysql_connector import _connect

    connection = FakeConnection(FakeCursor([{"Value": ""}]))

    async def connect(**kwargs: object) -> FakeConnection:
        return connection

    monkeypatch.setitem(sys.modules, "aiomysql", SimpleNamespace(connect=connect, DictCursor=object()))
    with pytest.raises(PermissionError, match="TLS"):
        asyncio.run(_connect(config(), 3.0))
    assert connection.closed


def test_password_never_appears_in_public_config_serialization() -> None:
    settings = config()
    assert "synthetic-secret" not in repr(settings)
    assert "password" not in settings.to_dict()
    assert settings.password.get_secret_value() == "synthetic-secret"
