"""MySQL 8 只读诊断连接器，限定固定统计查询且不返回 SQL 原文。"""

from __future__ import annotations

import os
import ssl
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import datetime, timezone
from typing import Protocol

from pydantic import Field, SecretStr

from strongback.connectors import ConnectorLimitError, ConnectorQuery
from strongback.domain import DomainModel, Evidence, NonEmptyText

_QUERIES: dict[str, str] = {
    "mysql.inspect_connections": (
        "SELECT VARIABLE_NAME AS metric, VARIABLE_VALUE AS value "
        "FROM performance_schema.global_status "
        "WHERE VARIABLE_NAME IN ('Threads_connected', 'Threads_running', 'Max_used_connections') "
        "ORDER BY VARIABLE_NAME LIMIT %s"
    ),
    "mysql.inspect_lock_waits": (
        "SELECT COUNT(*) AS waiting_requests FROM performance_schema.data_lock_waits LIMIT %s"
    ),
    "mysql.inspect_slow_queries": (
        "SELECT COUNT_STAR AS executions, SUM_TIMER_WAIT AS total_wait_ps, "
        "MAX_TIMER_WAIT AS max_wait_ps "
        "FROM performance_schema.events_statements_summary_by_digest "
        "WHERE DIGEST IS NOT NULL ORDER BY SUM_TIMER_WAIT DESC LIMIT %s"
    ),
}
_ALLOWED_CONNECTION_METRICS = {"Threads_connected", "Threads_running", "Max_used_connections"}


class MySQLConnectorConfig(DomainModel):
    """数据库访问配置，密码不进入字典序列化及对象 repr。"""

    source_name: NonEmptyText
    host: NonEmptyText = "127.0.0.1"
    port: int = Field(default=3306, ge=1, le=65535)
    user: NonEmptyText
    password: SecretStr = Field(repr=False, exclude=True)
    tls: bool = True
    ca_file: NonEmptyText | None = None


class MySQLSourceConfig(DomainModel):
    """可落盘的连接登记，只保存密码环境变量名。"""

    source_name: NonEmptyText
    host: NonEmptyText = "127.0.0.1"
    port: int = Field(default=3306, ge=1, le=65535)
    user: NonEmptyText
    password_env: NonEmptyText
    tls: bool = True
    ca_file: NonEmptyText | None = None

    def resolve(self) -> MySQLConnectorConfig:
        """仅在实际连接前读取密码，不将值写入事件和报告。"""
        password = os.environ.get(self.password_env)
        if password is None:
            raise ValueError("缺少 MySQL 密码环境变量")
        return MySQLConnectorConfig(
            source_name=self.source_name, host=self.host, port=self.port,
            user=self.user, password=password, tls=self.tls, ca_file=self.ca_file,
        )


class MySQLCursor(Protocol):
    """便于离线测试注入的最小异步游标接口。"""

    async def execute(self, sql: str, args: tuple[object, ...] = ()) -> object:
        """执行固定语句与绑定参数。"""
        ...

    async def fetchmany(self, size: int) -> Sequence[Mapping[str, object]]:
        """读取有界结果。"""
        ...

    async def close(self) -> None:
        """释放游标。"""
        ...


class MySQLConnection(Protocol):
    """连接生命周期接口，取消时必须同步关闭底层连接。"""

    async def cursor(self) -> MySQLCursor:
        """创建字典游标。"""
        ...

    def close(self) -> None:
        """释放底层连接。"""
        ...


ConnectionFactory = Callable[[MySQLConnectorConfig, float], Awaitable[MySQLConnection]]


async def _connect(config: MySQLConnectorConfig, timeout: float) -> MySQLConnection:
    import aiomysql

    connection = await aiomysql.connect(
        host=config.host, port=config.port, user=config.user,
        password=config.password.get_secret_value(), connect_timeout=timeout,
        autocommit=True, charset="utf8mb4", cursorclass=aiomysql.DictCursor,
        ssl=ssl.create_default_context(cafile=config.ca_file) if config.tls else None,
    )
    if config.tls:
        try:
            cursor = await connection.cursor()
            await cursor.execute("SHOW SESSION STATUS LIKE 'Ssl_cipher'")
            rows = await cursor.fetchmany(1)
            if not rows or not rows[0].get("Value"):
                raise PermissionError("MySQL 服务器未提供要求的 TLS 加密")
        except BaseException:
            # 取消与握手后校验失败都必须关闭传输，不交付未验证的连接。
            connection.close()
            raise
    return connection


def _nonnegative_int(value: object) -> int:
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        return int(value)
    raise ValueError("MySQL 诊断指标必须为非负整数")


class MySQLReadOnlyConnector:
    """只暴露固定统计查询，不接收任意 SQL、对象名或查询原文。"""

    name = "mysql"
    read_only = True

    def __init__(
        self, config: MySQLConnectorConfig | MySQLSourceConfig, *, connection_factory: ConnectionFactory | None = None,
    ) -> None:
        self.config = config
        self._connect = connection_factory or _connect

    async def query(self, request: ConnectorQuery) -> list[Evidence]:
        """将 MySQL 认证和权限错误归一化，不透传驱动异常中的凭据。"""
        try:
            return await self._query(request)
        except Exception as exc:
            code = exc.args[0] if exc.args else None
            if type(code) is int and code in {1044, 1045, 1142, 1227, 1370}:
                raise PermissionError("MySQL 诊断账号认证失败或权限不足") from exc
            raise

    async def _query(self, request: ConnectorQuery) -> list[Evidence]:
        """在只读会话中采集当前指标，异常交由 collect_evidence 统一脱敏。"""
        if (request.source_type != "mysql" or request.source_name != self.config.source_name
                or request.query_type not in _QUERIES or request.query_scope):
            raise PermissionError("不允许该数据源、查询类型或查询范围")
        started_at = datetime.now(timezone.utc)
        if not request.time_range.start <= started_at <= request.time_range.end:
            raise ValueError("当前状态查询不能标记为历史窗口数据")
        config = self.config.resolve() if isinstance(self.config, MySQLSourceConfig) else self.config
        connection = await self._connect(config, request.timeout_seconds)
        cursor: MySQLCursor | None = None
        try:
            cursor = await connection.cursor()
            await cursor.execute("SET SESSION TRANSACTION READ ONLY")
            await cursor.execute("SET SESSION MAX_EXECUTION_TIME = %s", (max(1, int(request.timeout_seconds * 1000)),))
            await cursor.execute(_QUERIES[request.query_type], (request.max_results + 1,))
            rows = await cursor.fetchmany(request.max_results + 1)
            if len(rows) > request.max_results:
                raise ConnectorLimitError("MySQL 诊断结果超过条数预算")
            observed_at = datetime.now(timezone.utc)
            if not request.time_range.start <= observed_at <= request.time_range.end:
                raise ValueError("MySQL 观测时间已超出查询窗口")
            return [self._evidence(request, row, index, observed_at) for index, row in enumerate(rows, start=1)]
        finally:
            # 每次查询使用独立连接，直接关闭底层传输，避免取消时等待驱动清理挂起。
            connection.close()

    def _evidence(
        self, request: ConnectorQuery, row: Mapping[str, object], index: int, observed_at: datetime,
    ) -> Evidence:
        # 仅复制明确允许的统计字段，驱动返回的其他字段不会进入事件或模型。
        if request.query_type == "mysql.inspect_connections":
            metric = row.get("metric")
            if not isinstance(metric, str) or metric not in _ALLOWED_CONNECTION_METRICS:
                raise ValueError("未知连接指标")
            content: dict[str, str | int] = {"metric": metric, "value": _nonnegative_int(row.get("value"))}
        else:
            fields = ("waiting_requests",) if request.query_type == "mysql.inspect_lock_waits" else (
                "executions", "total_wait_ps", "max_wait_ps",
            )
            content = {key: _nonnegative_int(row.get(key)) for key in fields}
        return Evidence(
            evidence_id=f"mysql-{request.query_id}-{index}", source_type="mysql",
            source_name=request.source_name, query_type=request.query_type,
            time_range=request.time_range, query_scope=request.query_scope, observed_at=observed_at,
            summary="MySQL 当前只读诊断统计", content=content,
            provenance={"connector": self.name, "query_id": request.query_id},
            sensitivity="internal", redacted=True,
        )
