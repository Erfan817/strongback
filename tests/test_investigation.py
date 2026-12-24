"""五阶段离线调查、模型自愈、连接器失败与断点续跑测试。"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from examples.mock_investigation import build_demo
from strongback.connectors import ConnectorQuery, MockConnector
from strongback.domain import Evidence
from strongback.investigation import INVESTIGATION_STAGES, InvestigationRunner
from strongback.model import ScriptedModel
from strongback.store import EventStore, EventStoreError


class CountingConnector(MockConnector):
    """计数连接器用于确认恢复与回放不会重复查询。"""

    def __init__(self, source: MockConnector) -> None:
        super().__init__(source.name, source._responses)
        self.calls = 0

    async def query(self, request: ConnectorQuery) -> list[Evidence]:
        self.calls += 1
        return await super().query(request)


def test_complete_mock_chain_and_zero_call_replay(tmp_path: Path) -> None:
    plan, model, connectors = build_demo()
    counted = {name: CountingConnector(connector) for name, connector in connectors.items()}
    store = EventStore(tmp_path / "run")
    runner = InvestigationRunner(store, model, counted)
    state = runner.execute(plan)
    assert store.rebuild_state().status == "PASS"
    assert store.rebuild_state().completed_stages == list(INVESTIGATION_STAGES)
    assert set(state.evidence) == {"ev-config", "ev-logs", "ev-mysql", "ev-logs-after"}
    assert [entry.evidence_id for entry in state.timeline] == ["ev-config", "ev-logs", "ev-mysql"]
    assert state.diagnosis.root_cause_id == "h-pool"
    assert state.diagnosis.excluded_hypothesis_ids == ["h-db"]
    assert state.validation_result.status == "PASS"
    assert model.call_count == 1
    assert sum(connector.calls for connector in counted.values()) == 4
    before = store.events_path.read_bytes()
    assert runner.replay() == state
    assert runner.execute(plan) == state
    assert store.events_path.read_bytes() == before
    assert model.call_count == 1
    assert sum(connector.calls for connector in counted.values()) == 4
    call = model.recorded_calls[0]
    assert call["tools"] == []
    assert "ev-config" in call["messages"][1]["content"]
    assert "连接池最大值" in call["messages"][1]["content"]


@pytest.mark.parametrize("mutation", ["empty", "duplicate"])
def test_invalid_query_plan_is_rejected_before_events(tmp_path: Path, mutation: str) -> None:
    from strongback.investigation import InvestigationPlan
    from pydantic import ValidationError

    plan, _, _ = build_demo()
    raw = plan.to_dict()
    if mutation == "empty":
        raw["collection"]["config"] = []
    else:
        raw["validation"]["queries"]["logs"]["query_id"] = raw["collection"]["config"][0]["query_id"]
    with pytest.raises(ValidationError):
        InvestigationPlan.model_validate(raw)
    assert not list(tmp_path.iterdir())


def test_windows_sync_runner_uses_selector_event_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    plan, model, connectors = build_demo()
    factories: list[object] = []
    original = asyncio.Runner

    def runner(*, loop_factory: object = None) -> asyncio.Runner:
        factories.append(loop_factory)
        return original(loop_factory=loop_factory)

    monkeypatch.setattr("strongback.investigation.sys.platform", "win32")
    monkeypatch.setattr("strongback.investigation.asyncio.Runner", runner)
    state = InvestigationRunner(EventStore(tmp_path / "run"), model, connectors).execute(plan)
    assert state.validation_result.status == "PASS"
    assert factories == [asyncio.SelectorEventLoop] * 4


def test_redis_kafka_evidence_participates_in_timeline_report_and_replay(tmp_path: Path) -> None:
    from datetime import datetime, timedelta, timezone
    from strongback.investigation import InvestigationPlan
    from strongback.middleware_connectors import RedisReadOnlyConnector, RedisSourceConfig, KafkaReadOnlyConnector, KafkaSourceConfig

    plan, original, connectors = build_demo()
    raw = plan.to_dict()
    now = datetime.now(timezone.utc)
    window = {"start": (now - timedelta(minutes=1)).isoformat(), "end": (now + timedelta(minutes=1)).isoformat()}
    raw["collection"]["redis"] = [{"query_id": "cache-health", "source_type": "redis", "source_name": "orders-cache", "query_type": "redis.inspect_health", "time_range": window, "query_scope": {}}]
    raw["collection"]["kafka"] = [{"query_id": "worker-lag", "source_type": "kafka", "source_name": "orders-events", "query_type": "kafka.inspect_consumer_lag", "time_range": window, "query_scope": {"group": "workers", "topics": ["orders"]}}]

    class Cache:
        async def info(self, section: str) -> dict[str, object]:
            return {"blocked_clients": 0, "keyspace_hits": 90, "keyspace_misses": 10}

        async def aclose(self) -> None:
            return None

    async def cache_factory(config: RedisSourceConfig, timeout: float) -> Cache:
        return Cache()

    class Lag:
        async def read_lag(self, group: str, topics: list[str], timeout: float, max_results: int) -> list[dict[str, object]]:
            return [{"topic": "orders", "partition": 0, "current_offset": 100, "log_end_offset": 600}]

    connectors["redis"] = RedisReadOnlyConnector(RedisSourceConfig(source_name="orders-cache"), client_factory=cache_factory)
    connectors["kafka"] = KafkaReadOnlyConnector(KafkaSourceConfig(source_name="orders-events", bootstrap_servers=["localhost:9092"]), lag_reader=Lag())
    analysis = json.loads(original._replies[0].text)
    analysis["hypotheses"][0]["evidence_for"].append("kafka-worker-lag-1")
    analysis["hypotheses"].append({"hypothesis_id": "h-cache", "statement": "缓存阻塞导致下游堆积", "confidence": 0.1,
                                   "evidence_for": [], "evidence_against": ["redis-cache-health-1"]})
    analysis["diagnosis"]["evidence_ids"] += ["kafka-worker-lag-1", "redis-cache-health-1"]
    analysis["diagnosis"]["excluded_hypothesis_ids"].append("h-cache")
    analysis["diagnosis"]["uncertainties"].append("中间件统计为假客户端输出，不代表真实集群或历史故障关联")
    store = EventStore(tmp_path / "run")
    state = InvestigationRunner(store, ScriptedModel([json.dumps(analysis)]), connectors).execute(InvestigationPlan.model_validate(raw))
    assert state.evidence["kafka-worker-lag-1"].content["lag"] == 500
    assert state.evidence["redis-cache-health-1"].content["blocked_clients"] == 0
    assert len(state.timeline) == 5
    assert "h-cache" in state.diagnosis.excluded_hypothesis_ids
    assert state == EventStore(store.run_dir).rebuild_diagnostic_state()


def test_analysis_invalid_references_self_heal(tmp_path: Path) -> None:
    plan, original, connectors = build_demo()
    valid = original._replies[0].text
    invalid = json.loads(valid)
    invalid["diagnosis"]["evidence_ids"] = ["fabricated"]
    model = ScriptedModel(["invalid JSON", json.dumps(invalid), valid])
    store = EventStore(tmp_path / "run")
    state = InvestigationRunner(store, model, connectors).execute(plan)
    assert state.validation_result.status == "PASS"
    assert model.call_count == 3
    assert len([event for event in store.load_events() if event.kind == "diagnosis/proposed"]) == 1


def test_analysis_exhaustion_finishes_cleanly(tmp_path: Path) -> None:
    plan, _, connectors = build_demo()
    store = EventStore(tmp_path / "run")
    state = InvestigationRunner(store, ScriptedModel(["{}"], loop_last=True), connectors).execute(plan)
    assert store.rebuild_state().status == "FAIL"
    assert state.diagnosis is None
    assert state.validation_result is None


@pytest.mark.parametrize("failure", [TimeoutError("private-secret"), PermissionError("private-secret"), RuntimeError("private-secret")])
def test_failed_verification_cannot_report_recovery(tmp_path: Path, failure: Exception) -> None:
    plan, model, connectors = build_demo()
    connectors["logs"]._responses["logs.verify"] = failure
    store = EventStore(tmp_path / "run")
    state = InvestigationRunner(store, model, connectors).execute(plan)
    assert state.validation_result.status == "INCONCLUSIVE"
    assert store.rebuild_state().status == "FAIL"
    assert "private-secret" not in store.events_path.read_text(encoding="utf-8")


@pytest.mark.parametrize("content,expected", [
    ({"timeout_count": 10}, "FAIL"),
    ({"other": 0}, "INCONCLUSIVE"),
    ({"timeout_count": False}, "INCONCLUSIVE"),
])
def test_validation_is_computed_from_evidence(tmp_path: Path, content: dict[str, object], expected: str) -> None:
    plan, model, connectors = build_demo()
    after = connectors["logs"]._responses["logs.verify"][0]
    connectors["logs"]._responses["logs.verify"] = [after.model_copy(update={"content": content})]
    state = InvestigationRunner(EventStore(tmp_path / "run"), model, connectors).execute(plan)
    assert state.validation_result.status == expected


def test_partial_verification_page_cannot_confirm_recovery(tmp_path: Path) -> None:
    from strongback.connectors import ConnectorPage

    plan, model, connectors = build_demo()
    after = connectors["logs"]._responses["logs.verify"][0]
    original = connectors["logs"]

    class PagedVerification:
        name = "logs"
        read_only = True

        async def query(self, request: ConnectorQuery) -> list[Evidence] | ConnectorPage:
            if request.query_type == "logs.verify":
                return ConnectorPage(evidence=[after], next_cursor="remaining-page")
            return await original.query(request)

    connectors["logs"] = PagedVerification()
    store = EventStore(tmp_path / "run")
    state = InvestigationRunner(store, model, connectors).execute(plan)
    assert state.validation_result.status == "INCONCLUSIVE"
    assert state.observations["q-ev-logs-after"].next_cursor == "remaining-page"
    assert state == EventStore(store.run_dir).rebuild_diagnostic_state()


@pytest.mark.parametrize("identity", ["same", "different", "missing"])
def test_kafka_validation_requires_same_partition(tmp_path: Path, identity: str) -> None:
    from strongback.diagnostics import DiagnosticState, ValidationPlan, evaluate_validation
    from strongback.connectors import ConnectorObservation

    plan, _, connectors = build_demo()
    before = connectors["logs"]._responses["logs.search"][0].model_copy(update={
        "source_type": "kafka", "content": {"topic": "orders", "partition": 0, "lag": 100},
    })
    after_content = {"topic": "orders", "partition": 0 if identity == "same" else 1, "lag": 0}
    if identity == "missing":
        after_content.pop("partition")
    after = connectors["logs"]._responses["logs.verify"][0].model_copy(update={
        "source_type": "kafka", "content": after_content,
    })
    query = plan.validation.queries["logs"]
    validation = ValidationPlan.model_validate({
        "validation_id": "v", "remediation_id": "r", "queries": {"kafka": query.to_dict()},
        "checks": [{"before_evidence_id": before.evidence_id, "after_evidence_id": after.evidence_id,
                    "metric": "lag", "maximum": 0.0}],
    })
    state = DiagnosticState(
        validation_plan=validation, queries={query.query_id: query}, query_connectors={query.query_id: "kafka"},
        evidence={before.evidence_id: before, after.evidence_id: after},
        observations={query.query_id: ConnectorObservation(query_id=query.query_id, ok=True, evidence=[after])},
    )
    assert evaluate_validation(state).status == ("PASS" if identity == "same" else "INCONCLUSIVE")


@pytest.mark.parametrize("kind,before_content,after_content,expected", [
    ("mysql.inspect_lock_waits", {"waiting_requests": 10}, {"waiting_requests": 0}, "PASS"),
    ("mysql.inspect_connections", {"metric": "Threads_connected", "value": 100},
     {"metric": "Threads_running", "value": 0}, "INCONCLUSIVE"),
    ("mysql.inspect_connections", {"metric": "Threads_connected", "value": 100},
     {"metric": "Threads_connected", "value": 0}, "PASS"),
])
def test_mysql_validation_distinguishes_aggregate_and_named_metrics(
    kind: str, before_content: dict[str, object], after_content: dict[str, object], expected: str,
) -> None:
    from strongback.diagnostics import DiagnosticState, ValidationPlan, evaluate_validation
    from strongback.connectors import ConnectorObservation

    plan, _, connectors = build_demo()
    updates = {"source_type": "mysql", "query_type": kind}
    before = connectors["logs"]._responses["logs.search"][0].model_copy(update=updates | {"content": before_content})
    after = connectors["logs"]._responses["logs.verify"][0].model_copy(update=updates | {"content": after_content})
    query = plan.validation.queries["logs"]
    metric = "waiting_requests" if kind.endswith("lock_waits") else "value"
    validation = ValidationPlan.model_validate({
        "validation_id": "v", "remediation_id": "r", "queries": {"mysql": query.to_dict()},
        "checks": [{"before_evidence_id": before.evidence_id, "after_evidence_id": after.evidence_id,
                    "metric": metric, "maximum": 0.0}],
    })
    state = DiagnosticState(
        validation_plan=validation, queries={query.query_id: query}, query_connectors={query.query_id: "mysql"},
        evidence={before.evidence_id: before, after.evidence_id: after},
        observations={query.query_id: ConnectorObservation(query_id=query.query_id, ok=True, evidence=[after])},
    )
    assert evaluate_validation(state).status == expected


@pytest.mark.parametrize("cut_kind", ["evidence/query", "evidence/result", "stage/end", "hypothesis/created", "diagnosis/proposed", "validation/started", "validation/finished"])
def test_resume_from_partial_log_does_not_repeat_saved_work(tmp_path: Path, cut_kind: str) -> None:
    plan, model, connectors = build_demo()
    complete = EventStore(tmp_path / "complete")
    InvestigationRunner(complete, model, connectors).execute(plan)
    events = complete.load_events()
    # stage/end 选择已落盘根因契约的时间点，覆盖领域事件写入前中断。
    cut = next(event.seq for event in events if event.kind == cut_kind and (
        cut_kind != "stage/end" or event.stage == "root_cause_analysis"
    ))
    partial_dir = tmp_path / "partial"
    partial_dir.mkdir()
    partial_dir.joinpath("events.jsonl").write_text("".join(
        json.dumps(event.to_dict(), ensure_ascii=False) + "\n" for event in events[:cut]
    ), encoding="utf-8")
    plan, resumed_model, fresh = build_demo()
    counted = {name: CountingConnector(connector) for name, connector in fresh.items()}
    store = EventStore(partial_dir)
    state = InvestigationRunner(store, resumed_model, counted).execute(plan)
    assert state.validation_result.status == "PASS"
    saved_results = len([event for event in events[:cut] if event.kind == "evidence/result"])
    assert sum(connector.calls for connector in counted.values()) == 4 - saved_results
    assert resumed_model.call_count == (1 if cut_kind in {"evidence/query", "evidence/result"} else 0)
    assert len([event for event in store.load_events() if event.kind == "diagnosis/proposed"]) == 1


def test_changed_plan_on_resume_is_rejected_without_writes(tmp_path: Path) -> None:
    plan, model, connectors = build_demo()
    store = EventStore(tmp_path / "run")
    runner = InvestigationRunner(store, model, connectors)
    runner.execute(plan)
    before = store.events_path.read_bytes()
    changed = plan.model_copy(update={"incident": plan.incident.model_copy(update={"title": "changed"})})
    with pytest.raises(ValueError, match="计划必须"):
        runner.execute(changed)
    assert store.events_path.read_bytes() == before


def test_missing_connector_returns_observation_and_model_sees_failure(tmp_path: Path) -> None:
    plan, original, connectors = build_demo()
    del connectors["mysql"]
    analysis = json.loads(original._replies[0].text)
    analysis["hypotheses"] = analysis["hypotheses"][:1]
    analysis["diagnosis"]["evidence_ids"] = ["ev-config", "ev-logs"]
    analysis["diagnosis"]["excluded_hypothesis_ids"] = []
    analysis["diagnosis"]["uncertainties"] = ["MySQL 查询失败，无法排除数据库问题"]
    model = ScriptedModel([json.dumps(analysis)])
    state = InvestigationRunner(EventStore(tmp_path / "run"), model, connectors).execute(plan)
    assert not state.observations["q-ev-mysql"].ok
    assert "QUERY_FAILED" in model.recorded_calls[0]["messages"][1]["content"]
    assert state.diagnosis.uncertainties


@pytest.mark.parametrize("mutation", [
    "missing_support", "unknown_root", "root_excluded", "missing_counter",
    "missing_counter_reference", "wrong_remediation", "duplicate_hypothesis",
])
def test_invalid_diagnosis_relationships_are_rejected(tmp_path: Path, mutation: str) -> None:
    plan, original, connectors = build_demo()
    raw = json.loads(original._replies[0].text)
    if mutation == "missing_support":
        raw["hypotheses"][0]["evidence_for"] = []
    elif mutation == "unknown_root":
        raw["diagnosis"]["root_cause_id"] = "missing"
    elif mutation == "root_excluded":
        raw["diagnosis"]["excluded_hypothesis_ids"] = ["h-pool"]
    elif mutation == "missing_counter":
        raw["hypotheses"][1]["evidence_against"] = []
    elif mutation == "missing_counter_reference":
        raw["diagnosis"]["evidence_ids"].remove("ev-mysql")
    elif mutation == "wrong_remediation":
        raw["remediation"]["remediation_id"] = "wrong"
    else:
        raw["hypotheses"].append(raw["hypotheses"][0])
    store = EventStore(tmp_path / "run")
    InvestigationRunner(store, ScriptedModel([json.dumps(raw)], loop_last=True), connectors).execute(plan)
    assert store.rebuild_state().status == "FAIL"
    assert store.rebuild_diagnostic_state().diagnosis is None


@pytest.mark.parametrize("event_kind,payload", [
    ("validation/finished", {"result": {"validation_id": "validation-demo", "status": "PASS", "evidence_ids": [], "summary": "伪造通过"}}),
    ("timeline/updated", {"entries": [{"evidence_id": "missing", "time_range": {"start": "2026-12-24T10:00:00+08:00", "end": "2026-12-24T10:01:00+08:00"}, "summary": "悬空引用"}]}),
    ("hypothesis/updated", {"hypothesis": {"hypothesis_id": "h-pool", "statement": "替换根因", "confidence": 0.5}}),
])
def test_completed_report_rejects_forged_followup_events(
    tmp_path: Path, event_kind: str, payload: dict[str, object],
) -> None:
    plan, model, connectors = build_demo()
    store = EventStore(tmp_path / "run")
    InvestigationRunner(store, model, connectors).execute(plan)
    before = store.events_path.read_bytes()
    with pytest.raises(EventStoreError):
        store.append(event_kind, payload=payload)
    assert store.events_path.read_bytes() == before


def test_model_write_tool_call_is_denied(tmp_path: Path) -> None:
    plan, original, connectors = build_demo()
    target = tmp_path / "must-not-exist.txt"
    model = ScriptedModel([
        {"tool_calls": [{"name": "write_file", "arguments": {"path": str(target), "content": "unsafe"}}]},
        original._replies[0],
    ])
    state = InvestigationRunner(EventStore(tmp_path / "run"), model, connectors).execute(plan)
    assert state.validation_result.status == "PASS"
    assert not target.exists()
    assert '"ok": false' in model.recorded_calls[1]["messages"][-1]["content"]


def test_demo_subprocess_and_replay(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYTHONIOENCODING", "utf-8")
    script = Path(__file__).resolve().parents[1] / "examples" / "mock_investigation.py"
    command = [sys.executable, str(script), "--runs-dir", str(tmp_path), "--run-id", "demo"]
    result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["demo_only"] is True
    assert payload["validation"]["status"] == "PASS"
    replay = subprocess.run([*command, "--replay"], capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert replay.returncode == 0, replay.stderr
    assert json.loads(replay.stdout)["model_calls"] == 0
