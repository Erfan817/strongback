"""排障领域对象的校验、证据引用与 JSON 往返测试。"""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from strongback.domain import Evidence, Hypothesis, Incident, TimeRange


def make_evidence(**updates: object) -> Evidence:
    """生成只包含脱敏数据的合法证据。"""
    data = {
        "evidence_id": "ev-001",
        "source_type": "mysql",
        "source_name": "order-db",
        "query_type": "connections",
        "time_range": {"start": "2026-12-24T10:00:00+08:00", "end": "2026-12-24T10:05:00+08:00"},
        "query_scope": {"service": "orders"},
        "observed_at": "2026-12-24T10:05:01+08:00",
        "summary": "连接数接近上限",
        "content": {"active": 99, "maximum": 100},
        "provenance": {"connector": "mock-mysql", "query_id": "q-001"},
        "sensitivity": "internal",
        "redacted": True,
    }
    data.update(updates)
    return Evidence.model_validate(data)


def test_incident_round_trip() -> None:
    incident = Incident(
        incident_id="inc-001", title="请求超时", service="orders", environment="staging",
        time_range=make_evidence().time_range, symptoms=["HTTP 504"],
        correlation_keys=["trace_id"],
    )
    assert Incident.model_validate(incident.to_dict()) == incident
    assert Incident.model_validate_json(incident.model_dump_json()) == incident
    assert json.loads(json.dumps(incident.to_dict()))["incident_id"] == "inc-001"


@pytest.mark.parametrize("start,end", [
    ("2026-12-24T10:00:00", "2026-12-24T11:00:00+08:00"),
    ("2026-12-24T12:00:00+08:00", "2026-12-24T11:00:00+08:00"),
    ("invalid", "2026-12-24T11:00:00+08:00"),
    (True, "2026-12-24T11:00:00+08:00"),
])
def test_time_range_rejects_invalid_boundaries(start: object, end: object) -> None:
    with pytest.raises(ValidationError):
        TimeRange.model_validate({"start": start, "end": end})


def test_time_range_compares_instants_across_timezones() -> None:
    window = TimeRange(start="2026-12-24T10:00:00+08:00", end="2026-12-24T02:00:00Z")
    assert window.start == window.end


@pytest.mark.parametrize("updates", [
    {"evidence_id": " "}, {"observed_at": "2026-12-24T10:05:00"},
    {"redacted": "true"}, {"sensitivity": "unknown"},
    {"provenance": {"connector": "mock", "query_id": ""}},
    {"content": {"value": float("nan")}},
    {"query_scope": {"nested": [float("inf")]}},
    {"content": {"value": object()}}, {"unknown": True},
])
def test_evidence_rejects_missing_or_invalid_metadata(updates: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        make_evidence(**updates)


def test_evidence_round_trip_keeps_provenance_and_returns_independent_data() -> None:
    evidence = make_evidence()
    data = evidence.to_dict()
    assert Evidence.model_validate(data) == evidence
    assert Evidence.model_validate_json(evidence.model_dump_json()) == evidence
    data["content"]["active"] = 0
    assert evidence.content["active"] == 99
    assert evidence.provenance.query_id == "q-001"
    assert evidence.redacted is True


@pytest.mark.parametrize("confidence", [-0.01, 1.01, float("nan"), float("inf"), True, "0.5"])
def test_hypothesis_rejects_invalid_confidence(confidence: object) -> None:
    with pytest.raises(ValidationError):
        Hypothesis(hypothesis_id="h-001", statement="连接池耗尽", confidence=confidence)


def test_hypothesis_checks_support_and_counter_evidence() -> None:
    hypothesis = Hypothesis(
        hypothesis_id="h-001", statement="连接池耗尽", confidence=0.8,
        evidence_for=["ev-001"], predictions=["活跃连接接近上限"],
    )
    hypothesis.validate_references([make_evidence()])
    assert Hypothesis.model_validate(hypothesis.to_dict()) == hypothesis
    with pytest.raises(ValueError, match="不存在"):
        hypothesis.validate_references([])
    with pytest.raises(ValueError, match="唯一"):
        hypothesis.validate_references([make_evidence(), make_evidence()])
    with pytest.raises(ValidationError, match="不得重叠"):
        Hypothesis(hypothesis_id="h", statement="假设", confidence=0.5,
                   evidence_for=["ev-001"], evidence_against=["ev-001"])


def test_incident_rejects_empty_symptoms() -> None:
    with pytest.raises(ValidationError):
        Incident(incident_id="inc", title="超时", environment="staging", service="orders",
                 time_range=make_evidence().time_range, symptoms=[])
