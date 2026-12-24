"""诊断事件持久化、故障拒绝、重启恢复与零外部调用 Replay 测试。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from strongback.connectors import ConnectorObservation, ConnectorQuery
from strongback.domain import Evidence, Hypothesis, Incident, TimeRange
from strongback.store import EventStore, EventStoreError


def seed_query(store: EventStore, query_id: str = "q-1") -> tuple[ConnectorQuery, Evidence]:
    """写入脱敏调查和查询，返回待保存的证据。"""
    window = TimeRange(start="2026-12-24T10:00:00+08:00", end="2026-12-24T10:05:00+08:00")
    if store.rebuild_diagnostic_state().incident is None:
        incident = Incident(
            incident_id="inc-1", title="请求超时", environment="staging", service="orders",
            time_range=window, symptoms=["HTTP 504"],
        )
        store.append("incident/created", "incident_intake", {"incident": incident.to_dict()})
    query = ConnectorQuery(
        query_id=query_id, source_type="mysql", source_name="orders-db",
        query_type="connections", time_range=window, query_scope={"service": "orders"},
    )
    store.append("evidence/query", "evidence_collection", {
        "connector": "mock-mysql", "query": query.to_dict(),
    })
    evidence = Evidence(
        evidence_id="ev-1", source_type=query.source_type, source_name=query.source_name,
        query_type=query.query_type, time_range=window, query_scope=query.query_scope,
        observed_at="2026-12-24T10:05:01+08:00", summary="连接池耗尽",
        content={"active": 100, "maximum": 100},
        provenance={"connector": "mock-mysql", "query_id": query_id},
        sensitivity="internal", redacted=True,
    )
    return query, evidence


def save_result(store: EventStore, query: ConnectorQuery, evidence: list[Evidence]) -> None:
    """通过标准 Observation 保存一次查询结果。"""
    result = ConnectorObservation(query_id=query.query_id, ok=True, evidence=evidence)
    store.append("evidence/result", "evidence_collection", {"observation": result.to_dict()})


def test_reopen_rebuilds_evidence_and_hypothesis_without_external_calls(tmp_path: Path) -> None:
    store = EventStore(tmp_path / "run")
    query, evidence = seed_query(store)
    save_result(store, query, [evidence])
    hypothesis = Hypothesis(
        hypothesis_id="h-1", statement="连接池耗尽", confidence=0.7, evidence_for=["ev-1"],
    )
    store.append("hypothesis/created", "root_cause_analysis", {"hypothesis": hypothesis.to_dict()})
    update = hypothesis.model_copy(update={"confidence": 0.9})
    store.append("hypothesis/updated", "root_cause_analysis", {"hypothesis": update.to_dict()})
    original = store.events_path.read_bytes()
    reopened = EventStore(store.run_dir)
    state = reopened.rebuild_diagnostic_state()
    assert state == store.rebuild_diagnostic_state()
    assert state.incident.incident_id == "inc-1"
    assert state.evidence == {"ev-1": evidence}
    assert state.hypotheses == {"h-1": update}
    assert state.observations[query.query_id].ok
    assert state.last_seq == 5
    assert reopened.events_path.read_bytes() == original
    assert [item.seq for item in reopened.load_events(after_seq=3)] == [4, 5]
    assert reopened.append("run/finish", payload={"status": "PASS"}).seq == 6


def test_pending_and_failed_queries_survive_replay(tmp_path: Path) -> None:
    store = EventStore(tmp_path / "run")
    query, _ = seed_query(store)
    assert query.query_id not in EventStore(store.run_dir).rebuild_diagnostic_state().observations
    result = ConnectorObservation.failure(query.query_id, "TIMEOUT", "连接器查询超时")
    store.append("evidence/result", payload={"observation": result.to_dict()})
    state = EventStore(store.run_dir).rebuild_diagnostic_state()
    assert state.observations[query.query_id].error.code == "TIMEOUT"
    assert state.evidence == {}
    assert state.hypotheses == {}


def test_empty_query_result_survives_replay(tmp_path: Path) -> None:
    store = EventStore(tmp_path / "run")
    query, _ = seed_query(store)
    save_result(store, query, [])
    assert store.rebuild_diagnostic_state().observations[query.query_id].evidence == []


@pytest.mark.parametrize("mutation", [
    {"redacted": False}, {"source_name": "other-db"},
    {"query_scope": {"service": "other"}}, {"source_type": "logs"},
    {"query_type": "locks"},
    {"time_range": {"start": "2026-12-24T10:00:00+08:00", "end": "2026-12-24T11:00:00+08:00"}},
    {"provenance": {"connector": "other", "query_id": "q-1"}},
    {"provenance": {"connector": "mock-mysql", "query_id": "other"}},
])
def test_invalid_evidence_never_reaches_disk(tmp_path: Path, mutation: dict[str, object]) -> None:
    store = EventStore(tmp_path / "run")
    query, evidence = seed_query(store)
    invalid = Evidence.model_validate(evidence.to_dict() | mutation)
    before = store.events_path.read_bytes()
    with pytest.raises(EventStoreError, match="契约非法"):
        save_result(store, query, [invalid])
    assert store.events_path.read_bytes() == before
    save_result(store, query, [evidence])
    assert store.load_events()[-1].seq == 3


@pytest.mark.parametrize("kind,hypothesis_id,refs", [
    ("hypothesis/created", "h-2", ["missing"]),
    ("hypothesis/created", "h-1", ["ev-1"]),
    ("hypothesis/updated", "missing", ["ev-1"]),
])
def test_rejects_dangling_and_duplicate_hypotheses(
    tmp_path: Path, kind: str, hypothesis_id: str, refs: list[str],
) -> None:
    store = EventStore(tmp_path / "run")
    query, evidence = seed_query(store)
    save_result(store, query, [evidence])
    first = Hypothesis(hypothesis_id="h-1", statement="耗尽", confidence=0.7, evidence_for=["ev-1"])
    store.append("hypothesis/created", payload={"hypothesis": first.to_dict()})
    invalid = Hypothesis(hypothesis_id=hypothesis_id, statement="耗尽", confidence=0.7, evidence_for=refs)
    with pytest.raises(EventStoreError, match="契约非法"):
        store.append(kind, payload={"hypothesis": invalid.to_dict()})


def test_duplicate_evidence_ids_across_queries_are_rejected(tmp_path: Path) -> None:
    store = EventStore(tmp_path / "run")
    first_query, first_evidence = seed_query(store)
    save_result(store, first_query, [first_evidence])
    second_query, duplicate = seed_query(store, "q-2")
    with pytest.raises(EventStoreError):
        save_result(store, second_query, [duplicate])


def test_duplicate_query_result_incident_and_query_are_rejected(tmp_path: Path) -> None:
    store = EventStore(tmp_path / "run")
    query, evidence = seed_query(store)
    events = store.load_events()
    for event in events:
        with pytest.raises(EventStoreError):
            store.append(event.kind, event.stage, event.payload)
    save_result(store, query, [evidence])
    with pytest.raises(EventStoreError):
        save_result(store, query, [evidence])


@pytest.mark.parametrize("budget", [{"max_results": 1}, {"max_bytes": 1}])
def test_replay_enforces_query_budgets(tmp_path: Path, budget: dict[str, int]) -> None:
    store = EventStore(tmp_path / "run")
    query, evidence = seed_query(store)
    # 模拟日志被外部工具篡改，重开与增量读取也必须校验完整历史。
    events = [event.to_dict() for event in store.load_events()]
    events[1]["payload"]["query"].update(budget)
    evidence_list = [evidence.to_dict()]
    if "max_results" in budget:
        evidence_list.append(evidence.to_dict() | {"evidence_id": "ev-2"})
    events.append({
        "schema_version": 1, "seq": 3, "ts": events[0]["ts"],
        "kind": "evidence/result", "stage": "evidence_collection",
        "payload": {"observation": {"query_id": query.query_id, "ok": True, "evidence": evidence_list}},
    })
    store.events_path.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
    with pytest.raises(EventStoreError, match="契约非法"):
        EventStore(store.run_dir)
    with pytest.raises(EventStoreError, match="契约非法"):
        store.load_events(after_seq=99)


def test_result_without_query_and_query_without_incident_are_rejected(tmp_path: Path) -> None:
    store = EventStore(tmp_path / "run")
    with pytest.raises(EventStoreError):
        store.append("evidence/query", payload={"connector": "mock", "query": {}})
    query, _ = seed_query(store)
    result = ConnectorObservation.failure("unknown", "TIMEOUT", "查询超时")
    with pytest.raises(EventStoreError):
        store.append("evidence/result", payload={"observation": result.to_dict()})
    assert query.query_id in store.rebuild_diagnostic_state().queries


@pytest.mark.parametrize("stats", [
    {"elapsed_ms": 1.0, "evidence_count": 99, "result_bytes": 1},
    {"elapsed_ms": 1.0, "evidence_count": 1, "result_bytes": 1},
])
def test_forged_query_stats_never_reach_event_log(tmp_path: Path, stats: dict[str, object]) -> None:
    store = EventStore(tmp_path / "run")
    query, evidence = seed_query(store)
    observation = ConnectorObservation.model_validate({
        "query_id": query.query_id, "ok": True, "evidence": [evidence.to_dict()], "stats": stats,
    })
    before = store.events_path.read_bytes()
    with pytest.raises(EventStoreError):
        store.append("evidence/result", payload={"observation": observation.to_dict()})
    assert store.events_path.read_bytes() == before


def test_invalid_payload_does_not_leak_original_data(tmp_path: Path) -> None:
    store = EventStore(tmp_path / "run")
    with pytest.raises(EventStoreError) as error:
        store.append("incident/created", payload={"incident": {"secret": "do-not-expose"}})
    assert "do-not-expose" not in str(error.value)
    assert not store.events_path.exists()
