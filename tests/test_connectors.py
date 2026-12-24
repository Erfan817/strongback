"""只读连接器的离线成功链路、故障注入与结果边界测试。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from strongback.connectors import (
    Connector, ConnectorObservation, ConnectorQuery, MockConnector, collect_evidence,
)
from strongback.domain import Evidence, Hypothesis
from strongback.store import EventStore


@pytest.fixture
def query_request() -> ConnectorQuery:
    return ConnectorQuery.model_validate({
        "query_id": "q-001", "source_type": "mysql", "source_name": "order-db",
        "query_type": "connections", "query_scope": {"service": "orders"},
        "time_range": {"start": "2026-12-24T10:00:00Z", "end": "2026-12-24T10:05:00Z"},
    })


@pytest.fixture
def evidence(query_request: ConnectorQuery) -> Evidence:
    return Evidence.model_validate({
        "evidence_id": "ev-001", "source_type": query_request.source_type,
        "source_name": query_request.source_name, "query_type": query_request.query_type,
        "query_scope": query_request.query_scope, "time_range": query_request.time_range,
        "observed_at": "2026-12-24T10:05:01Z", "summary": "连接数接近上限",
        "content": {"active": 99}, "sensitivity": "internal", "redacted": True,
        "provenance": {"connector": "mock-mysql", "query_id": query_request.query_id},
    })


def collect(connector: Connector, query_request: ConnectorQuery) -> ConnectorObservation:
    """使用标准库事件循环执行异步连接器，无需异步测试插件。"""
    return asyncio.run(collect_evidence(connector, query_request))


def test_mock_success_and_event_payload_round_trip(
    tmp_path: Path, query_request: ConnectorQuery, evidence: Evidence,
) -> None:
    connector = MockConnector("mock-mysql", {"connections": [evidence]})
    assert isinstance(connector, Connector)
    observation = collect(connector, query_request)
    assert observation.ok and observation.error is None
    hypothesis = Hypothesis(hypothesis_id="h-001", statement="连接池耗尽", confidence=0.8,
                            evidence_for=["ev-001"])
    hypothesis.validate_references(observation.evidence)
    # 使用现有 tool/result payload 验证存储往返，不引入诊断事件或旁路状态。
    store = EventStore(tmp_path / "run")
    store.append("tool/result", "evidence_collection", observation.to_dict())
    replayed = EventStore(tmp_path / "run").load_events()[0].payload
    assert ConnectorObservation.model_validate(replayed) == observation
    observation.evidence[0].content["active"] = 0
    assert collect(connector, query_request).evidence[0].content["active"] == 99


def test_empty_result_is_valid(query_request: ConnectorQuery) -> None:
    result = collect(MockConnector("mock", {"connections": []}), query_request)
    assert result.ok and result.evidence == []


@pytest.mark.parametrize("error,code", [
    (PermissionError("private-token"), "PERMISSION_DENIED"),
    (TimeoutError("private-token"), "TIMEOUT"),
    (RuntimeError("private-token"), "QUERY_FAILED"),
    (ValueError("private-token"), "QUERY_FAILED"),
])
def test_connector_errors_are_safe_observations(
    query_request: ConnectorQuery, error: Exception, code: str,
) -> None:
    result = collect(MockConnector("mock", {"connections": error}), query_request)
    assert not result.ok and result.error.code == code
    assert result.evidence == []
    assert "private-token" not in json.dumps(result.to_dict())


def test_unknown_mock_query_is_structured_failure(query_request: ConnectorQuery) -> None:
    assert collect(MockConnector("mock", {}), query_request).error.code == "QUERY_FAILED"


def test_write_connector_is_rejected_before_query(query_request: ConnectorQuery) -> None:
    class WriteConnector:
        name = "write"
        read_only = False

        async def query(self, query_request: ConnectorQuery) -> list[Evidence]:
            raise AssertionError("禁止执行写连接器")

    assert collect(WriteConnector(), query_request).error.code == "PERMISSION_DENIED"


def test_timeout_cancels_cooperative_connector(query_request: ConnectorQuery) -> None:
    class SlowConnector:
        name = "slow"
        read_only = True
        cancelled = False

        async def query(self, query_request: ConnectorQuery) -> list[Evidence]:
            try:
                await asyncio.sleep(30)
            finally:
                self.cancelled = True
            return []

    connector = SlowConnector()
    result = collect(connector, query_request.model_copy(update={"timeout_seconds": 0.01}))
    assert result.error.code == "TIMEOUT"
    assert connector.cancelled


def test_external_cancellation_is_not_converted_to_query_failure(query_request: ConnectorQuery) -> None:
    class CancelledConnector:
        name = "cancelled"
        read_only = True

        async def query(self, query_request: ConnectorQuery) -> list[Evidence]:
            raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        collect(CancelledConnector(), query_request)


@pytest.mark.parametrize("field,value", [
    ("source_type", "logs"), ("source_name", "other-db"), ("query_type", "locks"),
    ("query_scope", {"service": "other"}),
    ("time_range", {"start": "2026-12-24T11:00:00Z", "end": "2026-12-24T11:05:00Z"}),
    ("provenance", {"connector": "other", "query_id": "q-001"}),
    ("provenance", {"connector": "mock-mysql", "query_id": "other"}),
])
def test_mismatched_provenance_is_rejected(
    query_request: ConnectorQuery, evidence: Evidence, field: str, value: object,
) -> None:
    data = evidence.to_dict()
    data[field] = value
    result = collect(MockConnector("mock-mysql", {"connections": [Evidence.model_validate(data)]}), query_request)
    assert result.error.code == "INVALID_RESULT" and result.evidence == []


def test_duplicate_ids_and_mutated_evidence_are_revalidated(
    query_request: ConnectorQuery, evidence: Evidence,
) -> None:
    result = collect(MockConnector("mock-mysql", {"connections": [evidence, evidence]}), query_request)
    assert result.error.code == "INVALID_RESULT"
    evidence.content["bad"] = object()
    result = collect(MockConnector("mock-mysql", {"connections": [evidence]}), query_request)
    assert result.error.code == "INVALID_RESULT"


@pytest.mark.parametrize("response", [None, {}, [42], [{"evidence_id": "only-id"}]])
def test_invalid_result_returns_safe_error(query_request: ConnectorQuery, response: object) -> None:
    class InvalidConnector:
        name = "invalid"
        read_only = True

        async def query(self, query_request: ConnectorQuery) -> object:
            return response

    result = collect(InvalidConnector(), query_request)
    assert result.error.code == "INVALID_RESULT" and result.evidence == []


def test_unredacted_result_is_not_forwarded(query_request: ConnectorQuery, evidence: Evidence) -> None:
    evidence = evidence.model_copy(update={"redacted": False})
    result = collect(MockConnector("mock-mysql", {"connections": [evidence]}), query_request)
    assert result.error.code == "UNREDACTED_RESULT" and result.evidence == []


def test_result_limits_count_utf8_bytes(query_request: ConnectorQuery, evidence: Evidence) -> None:
    second = evidence.model_copy(update={"evidence_id": "ev-002"})
    connector = MockConnector("mock-mysql", {"connections": [evidence, second]})
    assert collect(connector, query_request.model_copy(update={"max_results": 1})).error.code == "RESULT_TOO_LARGE"
    connector = MockConnector("mock-mysql", {"connections": [evidence]})
    size = len(json.dumps([evidence.to_dict()], ensure_ascii=False, allow_nan=False).encode("utf-8"))
    assert collect(connector, query_request.model_copy(update={"max_bytes": size})).ok
    assert collect(connector, query_request.model_copy(update={"max_bytes": size - 1})).error.code == "RESULT_TOO_LARGE"


@pytest.mark.parametrize("updates", [
    {"timeout_seconds": 0}, {"timeout_seconds": float("inf")},
    {"timeout_seconds": True}, {"max_results": 0}, {"max_results": True},
    {"max_bytes": -1}, {"query_id": ""},
])
def test_invalid_query_budget_is_rejected(query_request: ConnectorQuery, updates: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        ConnectorQuery.model_validate(query_request.to_dict() | updates)


def test_query_stats_include_delivery_size_on_success_and_zero_on_failure(
    query_request: ConnectorQuery, evidence: Evidence,
) -> None:
    success = collect(MockConnector("mock-mysql", {"connections": [evidence]}), query_request)
    assert success.stats.elapsed_ms >= 0
    assert success.stats.evidence_count == 1
    assert success.stats.result_bytes == len(json.dumps([evidence.to_dict()], ensure_ascii=False).encode("utf-8"))
    failed = collect(MockConnector("mock-mysql", {"connections": RuntimeError("private")}), query_request)
    assert failed.stats.elapsed_ms >= 0
    assert failed.stats.evidence_count == failed.stats.result_bytes == 0
    legacy = ConnectorObservation.model_validate({"query_id": "legacy", "ok": True})
    assert legacy.stats is None


def test_failed_observation_cannot_offer_continuation() -> None:
    with pytest.raises(ValidationError):
        ConnectorObservation(query_id="q", ok=False, next_cursor="cursor",
                             error={"code": "TIMEOUT", "message": "超时"})
    assert ConnectorObservation.model_validate({"query_id": "old", "ok": True}).next_cursor is None


def test_observation_rejects_conflicting_outcomes(evidence: Evidence) -> None:
    with pytest.raises(ValidationError):
        ConnectorObservation(query_id="q", ok=False)
    with pytest.raises(ValidationError):
        ConnectorObservation(query_id="q", ok=True,
                             error={"code": "TIMEOUT", "message": "超时"})
    with pytest.raises(ValidationError):
        ConnectorObservation(query_id="q", ok=False, evidence=[evidence],
                             error={"code": "TIMEOUT", "message": "超时"})
