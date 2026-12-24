"""本地日志与配置快照连接器的离线安全边界测试。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from strongback.connectors import ConnectorQuery, collect_evidence
from strongback.local_connectors import LocalConfigSnapshotConnector, LocalJsonlLogConnector, redact
from strongback.tools import SandboxError

WINDOW = {"start": "2026-12-24T10:00:00+08:00", "end": "2026-12-24T10:10:00+08:00"}


def query(source_type: str, query_type: str, scope: dict[str, object], **limits: object) -> ConnectorQuery:
    """创建本地连接器测试查询。"""
    return ConnectorQuery.model_validate({
        "query_id": f"q-{query_type}", "source_type": source_type, "source_name": "orders",
        "query_type": query_type, "time_range": WINDOW, "query_scope": scope, **limits,
    })


def write_logs(path: Path, records: list[dict[str, object]]) -> None:
    """写入合成 JSONL 日志。"""
    path.write_text("\n".join(json.dumps(record, ensure_ascii=False) for record in records), encoding="utf-8")


def test_redact_recursively_masks_secret_keys_and_values() -> None:
    payload = {"password": "plain-secret", "nested": {
        "api_key": "key-secret", "message": "Authorization: Bearer abc",
        "uri": "mysql://user:private@localhost/db",
    }, "items": [{"token": "tok-secret"}], "count": 2}
    output = redact(payload)
    serialized = json.dumps(output)
    for secret in ("plain-secret", "key-secret", "abc", "user:private", "tok-secret"):
        assert secret not in serialized
    assert output["nested"]["uri"] == "mysql://[REDACTED]@localhost/db"
    assert output["count"] == 2
    assert payload["password"] == "plain-secret"


@pytest.mark.parametrize("text", [
    'password="hello world"', "token='secret phrase'", "api_key=private", "Bearer private",
    '"password": "private"', "https://user:private@localhost/", "?token=private&ok=1",
    "Authorization: Basic private", r'password="abc\"private"',
])
def test_redact_text_credentials(text: str) -> None:
    assert "private" not in redact(text)
    assert "hello world" not in redact(text)
    assert "secret phrase" not in redact(text)


def test_local_jsonl_logs_filter_and_preserve_provenance(tmp_path: Path) -> None:
    write_logs(tmp_path / "orders.jsonl", [
        {"ts": "2026-12-24T09:59:00+08:00", "level": "ERROR", "message": "outside"},
        {"ts": "2026-12-24T10:02:00+08:00", "level": "ERROR", "message": "pool timeout password=private", "token": "hidden"},
        {"ts": "2026-12-24T10:03:00+08:00", "level": "INFO", "message": "pool timeout"},
        {"ts": "2026-12-24T10:04:00+08:00", "level": "ERROR", "message": "other"},
    ])
    connector = LocalJsonlLogConnector(tmp_path, paths={"orders": "orders.jsonl"})
    request = query("logs", "logs.search", {"keyword": "pool", "level": "ERROR"})
    observation = asyncio.run(collect_evidence(connector, request))
    assert observation.ok is True
    assert len(observation.evidence) == 1
    evidence = observation.evidence[0]
    assert evidence.evidence_id == "log-q-logs.search-2"
    assert evidence.content["record"]["message"] == "pool timeout password=[REDACTED]"
    assert evidence.content["record"]["token"] == "[REDACTED]"
    assert "private" not in evidence.model_dump_json()
    assert evidence.observed_at.isoformat() == "2026-12-24T10:02:00+08:00"
    assert evidence.query_scope == request.query_scope
    assert evidence.provenance.connector == "local-logs"


@pytest.mark.parametrize("scope", [{"path": "../secret"}, {"keyword": 1}, {"level": False}])
def test_invalid_log_scope_is_safe_failure(tmp_path: Path, scope: dict[str, object]) -> None:
    connector = LocalJsonlLogConnector(tmp_path, paths={"orders": "orders.jsonl"})
    observation = asyncio.run(collect_evidence(connector, query("logs", "logs.search", scope)))
    assert not observation.ok
    assert observation.error.code == "QUERY_FAILED"


def test_local_logs_reject_unregistered_sources_and_write_queries(tmp_path: Path) -> None:
    connector = LocalJsonlLogConnector(tmp_path, paths={})
    for request in (query("logs", "logs.search", {}), query("logs", "logs.delete", {})):
        observation = asyncio.run(collect_evidence(connector, request))
        assert not observation.ok and observation.error.code == "PERMISSION_DENIED"


@pytest.mark.parametrize("relative", ["../outside.jsonl", "C:/outside.jsonl"])
def test_local_log_registration_rejects_path_escape(tmp_path: Path, relative: str) -> None:
    with pytest.raises(SandboxError):
        LocalJsonlLogConnector(tmp_path, paths={"orders": relative})


def test_symlink_changed_after_registration_is_rejected(tmp_path: Path) -> None:
    inside = tmp_path / "workspace"
    inside.mkdir()
    outside = tmp_path / "outside.jsonl"
    write_logs(outside, [{"ts": "2026-12-24T10:01:00+08:00", "message": "private"}])
    connector = LocalJsonlLogConnector(inside, paths={"orders": "link.jsonl"})
    try:
        (inside / "link.jsonl").symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("当前环境不支持创建符号链接")
    observation = asyncio.run(collect_evidence(connector, query("logs", "logs.search", {})))
    assert observation.error.code == "PERMISSION_DENIED"
    assert "private" not in observation.model_dump_json()


@pytest.mark.parametrize("text", [
    '{"ts":"2026-12-24T10:01:00","message":"private"}', "{broken private",
    '{"ts":"2026-12-24T10:01:00Z","message":123}',
    '{"ts":"2026-12-24T10:01:00Z","message":"private","value":NaN}',
])
def test_invalid_logs_return_safe_observation(tmp_path: Path, text: str) -> None:
    (tmp_path / "orders.jsonl").write_text(text, encoding="utf-8")
    connector = LocalJsonlLogConnector(tmp_path, paths={"orders": "orders.jsonl"})
    result = asyncio.run(collect_evidence(connector, query("logs", "logs.search", {})))
    assert result.error.code == "QUERY_FAILED"
    assert "private" not in result.model_dump_json()


def test_local_limits_do_not_silently_hide_matching_rows(tmp_path: Path) -> None:
    write_logs(tmp_path / "orders.jsonl", [
        {"ts": f"2026-12-24T10:0{i}:00+08:00", "message": str(i)} for i in range(3)
    ])
    connector = LocalJsonlLogConnector(tmp_path, paths={"orders": "orders.jsonl"})
    rows = asyncio.run(collect_evidence(connector, query("logs", "logs.search", {}, max_results=2)))
    assert rows.error.code == "RESULT_TOO_LARGE" and not rows.evidence
    output = asyncio.run(collect_evidence(connector, query("logs", "logs.search", {}, max_bytes=10)))
    assert output.error.code == "RESULT_TOO_LARGE"
    small = LocalJsonlLogConnector(tmp_path, paths={"orders": "orders.jsonl"}, max_input_bytes=10)
    assert asyncio.run(collect_evidence(small, query("logs", "logs.search", {}))).error.code == "RESULT_TOO_LARGE"


def test_local_logs_empty_results_are_valid(tmp_path: Path) -> None:
    (tmp_path / "orders.jsonl").write_text("\ufeff\n", encoding="utf-8")
    connector = LocalJsonlLogConnector(tmp_path, paths={"orders": "orders.jsonl"})
    result = asyncio.run(collect_evidence(connector, query("logs", "logs.search", {})))
    assert result.ok and result.evidence == []


def write_snapshot(path: Path, captured_at: str, values: dict[str, object]) -> None:
    """写入带采集时间的本地配置快照。"""
    path.write_text(json.dumps({"captured_at": captured_at, "values": values}, ensure_ascii=False), encoding="utf-8")


def test_local_config_snapshot_and_diff_redact_secrets(tmp_path: Path) -> None:
    write_snapshot(tmp_path / "before.json", "2026-12-24T09:00:00+08:00", {"pool.max": 20, "password": "old", "removed": None})
    write_snapshot(tmp_path / "after.json", "2026-12-24T10:05:00+08:00", {"pool.max": 2, "password": "new", "added": None})
    connector = LocalConfigSnapshotConnector(tmp_path, snapshots={"before": "before.json", "after": "after.json"}, source_name="orders")
    result = asyncio.run(collect_evidence(connector, query("config", "config.diff", {"previous": "before", "current": "after"})))
    assert result.ok
    changed = result.evidence[0].content["changed"]
    assert changed["pool.max"]["before"] == 20 and changed["pool.max"]["after"] == 2
    assert changed["password"]["before"] == changed["password"]["after"] == "[REDACTED]"
    assert changed["removed"]["before_present"] and not changed["removed"]["after_present"]
    assert not changed["added"]["before_present"] and changed["added"]["after_present"]
    snapshot = asyncio.run(collect_evidence(connector, query("config", "config.snapshot", {"current": "after"})))
    assert snapshot.ok and snapshot.evidence[0].content["snapshot"]["password"] == "[REDACTED]"


@pytest.mark.parametrize("current_time", ["2026-12-24T11:00:00+08:00", "2026-12-24T10:01:00"])
def test_snapshot_invalid_time_is_safe(tmp_path: Path, current_time: str) -> None:
    write_snapshot(tmp_path / "current.json", current_time, {"enabled": True})
    connector = LocalConfigSnapshotConnector(tmp_path, snapshots={"current": "current.json"}, source_name="orders")
    result = asyncio.run(collect_evidence(connector, query("config", "config.snapshot", {"current": "current"})))
    assert result.error.code == "QUERY_FAILED"


def test_snapshot_requires_registered_names_and_valid_scope(tmp_path: Path) -> None:
    connector = LocalConfigSnapshotConnector(tmp_path, snapshots={}, source_name="orders")
    missing = asyncio.run(collect_evidence(connector, query("config", "config.snapshot", {"current": "missing"})))
    assert missing.error.code == "PERMISSION_DENIED"
    invalid = asyncio.run(collect_evidence(connector, query("config", "config.diff", {"current": "missing"})))
    assert invalid.error.code == "QUERY_FAILED"


def test_query_rechecks_sandbox_after_registration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    connector = LocalJsonlLogConnector(tmp_path, paths={"orders": "orders.jsonl"})

    def deny(path: str) -> Path:
        raise SandboxError("模拟登记后路径越界")

    monkeypatch.setattr(connector.workspace, "resolve_safe", deny)
    result = asyncio.run(collect_evidence(connector, query("logs", "logs.search", {})))
    assert result.error.code == "PERMISSION_DENIED"


@pytest.mark.parametrize("text", ['{broken', '{"captured_at":"2026-12-24T10:01:00+08:00","values":[]}'])
def test_config_malformed_input_is_safe(tmp_path: Path, text: str) -> None:
    (tmp_path / "current.json").write_text(text, encoding="utf-8")
    connector = LocalConfigSnapshotConnector(tmp_path, snapshots={"current": "current.json"}, source_name="orders")
    result = asyncio.run(collect_evidence(connector, query("config", "config.snapshot", {"current": "current"})))
    assert result.error.code == "QUERY_FAILED"


def test_local_query_cooperatively_honors_timeout(tmp_path: Path) -> None:
    (tmp_path / "orders.jsonl").write_bytes(b"\n" * 100000)
    connector = LocalJsonlLogConnector(tmp_path, paths={"orders": "orders.jsonl"})
    request = query("logs", "logs.search", {}, timeout_seconds=1e-12)
    result = asyncio.run(collect_evidence(connector, request))
    assert not result.ok and result.error.code == "TIMEOUT"


def test_log_count_includes_zero_and_matches_all_rows(tmp_path: Path) -> None:
    write_logs(tmp_path / "orders.jsonl", [
        {"ts": "2026-12-24T10:01:00+08:00", "message": "timeout"},
        {"ts": "2026-12-24T10:02:00+08:00", "message": "timeout"},
    ])
    connector = LocalJsonlLogConnector(tmp_path, paths={"orders": "orders.jsonl"})
    for keyword, expected in (("timeout", 2), ("missing", 0)):
        result = asyncio.run(collect_evidence(connector, query("logs", "logs.count", {"keyword": keyword}, max_results=1)))
        assert result.ok and result.evidence[0].content["count"] == expected


def test_investigate_cli_reads_real_files_and_replays_without_sources(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    from strongback.cli import main

    root = Path(__file__).resolve().parents[1]
    command = ["investigate", "--workspace", str(root / "examples" / "local_incident"),
               "--plan", "plan.json", "--sources", "sources.json", "--script", "analysis.json",
               "--run-id", "local-test", "--runs-dir", str(tmp_path), "--json"]
    assert main(command) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "PASS"
    assert payload["validation"]["status"] == "PASS"
    assert payload["observations"]["errors-before"]["stats"]["evidence_count"] == 1
    assert payload["observations"]["errors-before"]["next_cursor"] is None
    assert payload["evidence"]["log-count-errors-before"]["content"]["count"] == 2
    assert payload["evidence"]["log-count-errors-after"]["content"]["count"] == 0
    log = (tmp_path / "local-test" / "events.jsonl").read_text(encoding="utf-8")
    assert "synthetic-before-password" not in log and "synthetic-after-password" not in log
    # Replay 不解析工作区、计划、登记或剧本，可在原始数据源不可用时运行。
    command[command.index("--workspace") + 1] = "missing-workspace"
    assert main([*command, "--replay"]) == 0
    assert json.loads(capsys.readouterr().out)["offline_replay"] is True


@pytest.mark.parametrize("run_id", ["../escape", "", "C:/outside"])
def test_investigate_cli_rejects_invalid_run_id(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], run_id: str,
) -> None:
    from strongback.cli import main

    assert main(["investigate", "--workspace", str(tmp_path), "--plan", "plan.json",
                 "--sources", "sources.json", "--script", "analysis.json", "--run-id", run_id]) == 1
    assert "run-id" in capsys.readouterr().err


def test_config_diff_detects_nested_boolean_numeric_type_change(tmp_path: Path) -> None:
    write_snapshot(tmp_path / "before.json", "2026-12-24T10:01:00+08:00", {"feature": {"enabled": True}})
    write_snapshot(tmp_path / "after.json", "2026-12-24T10:02:00+08:00", {"feature": {"enabled": 1}})
    connector = LocalConfigSnapshotConnector(tmp_path, source_name="orders", snapshots={
        "before": "before.json", "after": "after.json",
    })
    result = asyncio.run(collect_evidence(connector, query("config", "config.diff", {"previous": "before", "current": "after"})))
    assert "feature" in result.evidence[0].content["changed"]


def test_unused_mysql_registration_does_not_require_password(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from strongback.local_connectors import LocalConnectorConfig, build_local_connectors

    monkeypatch.delenv("STRONGBACK_TEST_MISSING_MYSQL", raising=False)
    config = LocalConnectorConfig.model_validate({"mysql": {
        "source_name": "unused-db", "user": "reader", "password_env": "STRONGBACK_TEST_MISSING_MYSQL",
    }})
    connectors = build_local_connectors(tmp_path, config)
    assert "mysql" in connectors


@pytest.mark.parametrize("scope", [
    {"keyword": "password=synthetic-query-secret"}, {"keyword": "Authorization: Basic private"},
    {"token": "private"}, {"nested": [{"keyword": "Bearer private"}]},
])
def test_sensitive_query_scope_is_rejected_before_event_logging(scope: dict[str, object]) -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="查询范围"):
        query("logs", "logs.search", scope)


def test_collect_rejects_success_after_synchronous_budget_overrun(monkeypatch: pytest.MonkeyPatch) -> None:
    from strongback.connectors import MockConnector

    ticks = iter([0.0, 0.0, 2.0])
    monkeypatch.setattr("strongback.connectors.time.perf_counter", lambda: next(ticks, 2.0))
    result = asyncio.run(collect_evidence(MockConnector("mock", {"logs.search": []}), query("logs", "logs.search", {}, timeout_seconds=1.0)))
    assert not result.ok and result.error.code == "TIMEOUT"


def test_mysql_ca_file_is_resolved_within_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from strongback.local_connectors import LocalConnectorConfig, build_local_connectors

    monkeypatch.delenv("STRONGBACK_TEST_MISSING_MYSQL", raising=False)
    settings = {"mysql": {"source_name": "db", "user": "reader", "password_env": "STRONGBACK_TEST_MISSING_MYSQL", "ca_file": "ca.pem"}}
    connectors = build_local_connectors(tmp_path, LocalConnectorConfig.model_validate(settings))
    assert connectors["mysql"].config.ca_file == str(tmp_path / "ca.pem")
    settings["mysql"]["ca_file"] = "../outside.pem"
    with pytest.raises(SandboxError):
        build_local_connectors(tmp_path, LocalConnectorConfig.model_validate(settings))


def test_log_pages_preserve_order_and_stop_at_end(tmp_path: Path) -> None:
    write_logs(tmp_path / "orders.jsonl", [
        {"ts": "2026-12-24T10:01:00+08:00", "message": f"entry-{index}"} for index in range(5)
    ])
    connector = LocalJsonlLogConnector(tmp_path, paths={"orders": "orders.jsonl"})
    cursor = None
    lines: list[int] = []
    for index in range(3):
        scope = {"cursor": cursor} if cursor else {}
        page_request = query("logs", "logs.search_page", scope, max_results=2).model_copy(update={"query_id": f"page-{index}"})
        result = asyncio.run(collect_evidence(connector, page_request))
        assert result.ok
        assert len(result.evidence) <= 2
        lines.extend(item.content["line"] for item in result.evidence)
        cursor = result.next_cursor
        assert (cursor is not None) == (index < 2)
    assert lines == [1, 2, 3, 4, 5]


def test_log_page_cursor_rejects_changed_file_and_filter(tmp_path: Path) -> None:
    path = tmp_path / "orders.jsonl"
    records = [{"ts": "2026-12-24T10:01:00+08:00", "message": "match"}] * 3
    write_logs(path, records)
    connector = LocalJsonlLogConnector(tmp_path, paths={"orders": "orders.jsonl"})
    first = asyncio.run(collect_evidence(connector, query("logs", "logs.search_page", {}, max_results=1)))
    assert first.ok and first.next_cursor
    changed_filter = query("logs", "logs.search_page", {"cursor": first.next_cursor, "keyword": "other"})
    assert asyncio.run(collect_evidence(connector, changed_filter)).error.code == "QUERY_FAILED"
    write_logs(path, [*records, records[0]])
    changed_file = query("logs", "logs.search_page", {"cursor": first.next_cursor})
    assert asyncio.run(collect_evidence(connector, changed_file)).error.code == "QUERY_FAILED"


@pytest.mark.parametrize("cursor", ["not-base64", "e30=", "bnVsbA==", "" ])
def test_log_page_invalid_cursor_is_safe(tmp_path: Path, cursor: str) -> None:
    (tmp_path / "orders.jsonl").write_text("", encoding="utf-8")
    connector = LocalJsonlLogConnector(tmp_path, paths={"orders": "orders.jsonl"})
    result = asyncio.run(collect_evidence(connector, query("logs", "logs.search_page", {"cursor": cursor})))
    assert not result.ok and result.error.code == "QUERY_FAILED"


def test_log_page_result_bytes_are_bounded_without_hiding_continuation(tmp_path: Path) -> None:
    write_logs(tmp_path / "orders.jsonl", [
        {"ts": "2026-12-24T10:01:00+08:00", "message": "entry"} for _ in range(5)
    ])
    connector = LocalJsonlLogConnector(tmp_path, paths={"orders": "orders.jsonl"})
    whole = asyncio.run(collect_evidence(connector, query("logs", "logs.search_page", {})))
    first_size = len(json.dumps([whole.evidence[0].to_dict()], ensure_ascii=False).encode("utf-8"))
    limited = asyncio.run(collect_evidence(connector, query("logs", "logs.search_page", {}, max_bytes=first_size)))
    assert limited.ok and len(limited.evidence) == 1 and limited.next_cursor
    assert limited.stats.result_bytes == first_size
    too_small = asyncio.run(collect_evidence(connector, query("logs", "logs.search_page", {}, max_bytes=1)))
    assert too_small.error.code == "RESULT_TOO_LARGE"


def test_log_page_does_not_ignore_invalid_later_records(tmp_path: Path) -> None:
    write_logs(tmp_path / "orders.jsonl", [
        {"ts": "2026-12-24T10:01:00+08:00", "message": "entry"} for _ in range(3)
    ])
    with (tmp_path / "orders.jsonl").open("a", encoding="utf-8") as stream:
        stream.write("\n{broken")
    connector = LocalJsonlLogConnector(tmp_path, paths={"orders": "orders.jsonl"})
    result = asyncio.run(collect_evidence(connector, query("logs", "logs.search_page", {}, max_results=1)))
    assert result.error.code == "QUERY_FAILED"


def test_local_connectors_are_read_only() -> None:
    assert LocalJsonlLogConnector.read_only is True
    assert LocalConfigSnapshotConnector.read_only is True
    assert not hasattr(LocalJsonlLogConnector, "write")
    assert not hasattr(LocalConfigSnapshotConnector, "write")
