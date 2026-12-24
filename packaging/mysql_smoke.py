"""可选 MySQL 8 互操作验证，仅启动全新临时实例，不访问现有数据库。"""

from __future__ import annotations

import argparse
import asyncio
import json
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Coroutine
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, TypeVar

from strongback.connectors import ConnectorQuery, collect_evidence
from strongback.mysql_connector import MySQLConnectorConfig, MySQLReadOnlyConnector

T = TypeVar("T")


def main() -> int:
    """创建临时实例与只读测试账号，检查三种固定查询后完整回收。"""
    import pymysql

    parser = argparse.ArgumentParser(description="在全新临时 MySQL 实例验证连接器，不连接已有数据库")
    parser.add_argument("--mysqld", required=True, help="本机 MySQL 8 mysqld 可执行文件")
    parser.add_argument("--openssl", help="可选本机 OpenSSL 可执行文件，用于生成临时受信任测试证书")
    args = parser.parse_args()
    executable = Path(args.mysqld).resolve()
    if not executable.is_file():
        parser.error("mysqld 路径不存在")
    with socket.socket() as bound:
        bound.bind(("127.0.0.1", 0))
        port = bound.getsockname()[1]
    with tempfile.TemporaryDirectory(prefix="strongback-mysql-") as temporary:
        directory = Path(temporary)
        data = directory / "data"
        initialized = subprocess.run([
            str(executable), "--no-defaults", "--initialize-insecure", f"--datadir={data}", "--console",
        ], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120, check=False)
        if initialized.returncode:
            raise RuntimeError("隔离 MySQL 初始化失败，请检查本机 MySQL 安装")
        tls_options: list[str] = []
        if args.openssl:
            certificate = directory / "test-cert.pem"
            key = directory / "test-key.pem"
            generated = subprocess.run([
                args.openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                "-keyout", str(key), "-out", str(certificate), "-subj", "/CN=localhost",
                "-addext", "subjectAltName=IP:127.0.0.1,DNS:localhost",
            ], capture_output=True, timeout=30, check=False)
            if generated.returncode:
                raise RuntimeError("临时测试证书生成失败")
            tls_options = [f"--ssl-ca={certificate}", f"--ssl-cert={certificate}", f"--ssl-key={key}"]
        process = subprocess.Popen([
            str(executable), "--no-defaults", f"--datadir={data}", "--bind-address=127.0.0.1",
            f"--port={port}", "--mysqlx=OFF", "--skip-log-bin", "--performance-schema=ON",
            f"--log-error={directory / 'server.log'}", *tls_options,
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        admin = None
        try:
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline and process.poll() is None:
                try:
                    admin = pymysql.connect(host="127.0.0.1", port=port, user="root", password="",
                                            connect_timeout=1, autocommit=True)
                    break
                except pymysql.MySQLError:
                    time.sleep(0.1)
            if admin is None:
                raise RuntimeError("隔离 MySQL 未能启动")
            password = secrets.token_urlsafe(24)
            with admin.cursor() as cursor:
                cursor.execute("CREATE USER 'strongback_reader'@'localhost' IDENTIFIED BY %s", (password,))
                cursor.execute("GRANT SELECT ON performance_schema.global_status TO 'strongback_reader'@'localhost'")
                cursor.execute("GRANT SELECT ON performance_schema.data_lock_waits TO 'strongback_reader'@'localhost'")
                cursor.execute("GRANT SELECT ON performance_schema.events_statements_summary_by_digest TO 'strongback_reader'@'localhost'")
            connector = MySQLReadOnlyConnector(MySQLConnectorConfig(
                source_name="isolated-test-db", port=port, user="strongback_reader", password=password, tls=False,
            ))

            async def verify() -> list[dict[str, object]]:
                results = []
                for kind in ("mysql.inspect_connections", "mysql.inspect_lock_waits", "mysql.inspect_slow_queries"):
                    now = datetime.now(timezone.utc)
                    request = ConnectorQuery(
                        query_id=kind.rsplit(".", 1)[1], source_type="mysql", source_name="isolated-test-db",
                        query_type=kind, query_scope={}, timeout_seconds=5.0,
                        time_range={"start": (now - timedelta(seconds=1)).isoformat(),
                                    "end": (now + timedelta(seconds=10)).isoformat()},
                    )
                    result = await collect_evidence(connector, request)
                    if not result.ok:
                        raise RuntimeError(f"隔离 MySQL 查询未通过 {kind} {result.error.code}")
                    results.append({"query_type": kind, "evidence_count": len(result.evidence),
                                    "stats": result.stats.to_dict() if result.stats else None})
                return results

            def run_async(coroutine: Coroutine[Any, Any, T]) -> T:
                factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
                with asyncio.Runner(loop_factory=factory) as runner:
                    return runner.run(coroutine)

            results = run_async(verify())

            async def verify_failures() -> dict[str, bool]:
                now = datetime.now(timezone.utc)
                request = ConnectorQuery(
                    query_id="permission-check", source_type="mysql", source_name="isolated-test-db",
                    query_type="mysql.inspect_connections", query_scope={},
                    time_range={"start": (now - timedelta(seconds=1)).isoformat(),
                                "end": (now + timedelta(seconds=20)).isoformat()},
                )
                denied = MySQLReadOnlyConnector(MySQLConnectorConfig(
                    source_name="isolated-test-db", port=port, user="strongback_reader", password="wrong-password", tls=False,
                ))
                result = await collect_evidence(denied, request)
                if result.ok or result.error.code != "PERMISSION_DENIED":
                    raise AssertionError("真实驱动认证失败必须返回权限 Observation")
                untrusted = MySQLReadOnlyConnector(MySQLConnectorConfig(
                    source_name="isolated-test-db", port=port, user="strongback_reader", password=password,
                ))
                result = await collect_evidence(untrusted, request)
                if result.ok:
                    raise AssertionError("默认 TLS 不应接受临时实例的未受信任证书")
                trusted_tls = False
                if args.openssl:
                    trusted = MySQLReadOnlyConnector(MySQLConnectorConfig(
                        source_name="isolated-test-db", port=port, user="strongback_reader", password=password,
                        ca_file=str(directory / "test-cert.pem"),
                    ))
                    result = await collect_evidence(trusted, request)
                    if not result.ok:
                        import ssl

                        try:
                            await trusted.query(request)
                        except Exception as error:
                            current: BaseException | None = error
                            chain: list[str] = []
                            while current is not None:
                                chain.append(f"{type(current).__name__}: {str(current).replace(password, '[REDACTED]')}")
                                if isinstance(current, ssl.SSLCertVerificationError):
                                    raise AssertionError(f"临时测试证书校验失败 {current.verify_message}") from None
                                current = current.__cause__ or current.__context__
                            detail = " | ".join(chain)
                            raise AssertionError(f"TLS 测试驱动异常 {type(error).__name__} {detail}") from None
                        raise AssertionError("显式信任临时 CA 的 TLS 查询必须通过")
                    # 核对服务端当前会话确实使用加密传输，避免仅以查询成功认定 TLS。
                    from strongback.mysql_connector import _connect

                    connection = await _connect(trusted.config, 5.0)
                    try:
                        cursor = await connection.cursor()
                        await cursor.execute("SHOW SESSION STATUS LIKE 'Ssl_cipher'")
                        rows = await cursor.fetchmany(1)
                        if not rows or not rows[0].get("Value"):
                            raise AssertionError("测试连接未启用 TLS cipher")
                    finally:
                        connection.close()
                    trusted_tls = True
                return {"authentication_denied": True, "untrusted_tls_rejected": True,
                        "tls_verified": trusted_tls}

            failures = run_async(verify_failures())
            reader = pymysql.connect(host="127.0.0.1", port=port, user="strongback_reader", password=password,
                                     autocommit=True, connect_timeout=5)
            try:
                with reader.cursor() as cursor:
                    try:
                        cursor.execute("CREATE DATABASE strongback_must_not_exist")
                    except pymysql.MySQLError as error:
                        if error.args[0] != 1044:
                            raise
                    else:
                        raise AssertionError("测试只读账号不应允许创建数据库")
            finally:
                reader.close()
            print(json.dumps({"ok": True, "isolated_instance": True, "write_denied": True,
                              **failures, "queries": results}, ensure_ascii=False))
        finally:
            if admin is not None:
                try:
                    with admin.cursor() as cursor:
                        cursor.execute("SHUTDOWN")
                except pymysql.MySQLError:
                    # SHUTDOWN 成功时服务端可能直接关闭当前连接。
                    if process.poll() is None:
                        process.terminate()
                finally:
                    admin.close()
            elif process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
