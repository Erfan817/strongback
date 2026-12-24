"""五阶段只读调查执行器，使用事件日志恢复并通过数值证据验证恢复。"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Mapping
from typing import Any, Self, TypedDict

from langgraph.graph import END, START, StateGraph
from pydantic import Field, ValidationError, model_validator

from strongback.connectors import Connector, ConnectorObservation, ConnectorQuery, collect_evidence
from strongback.diagnostics import (
    DiagnosticState, DiagnosisReport, RemediationPlan, TimelineEntry, ValidationPlan,
    evaluate_validation, rebuild_diagnostic_state,
)
from strongback.domain import DomainModel, Hypothesis, Incident
from strongback.harness import AgentHarness
from strongback.model import ModelProtocol
from strongback.store import Event, EventStore, EventStoreError

INVESTIGATION_STAGES = (
    "incident_intake", "evidence_collection", "timeline_correlation",
    "root_cause_analysis", "remediation_validation",
)


class InvestigationPlan(DomainModel):
    """显式查询计划，数据源名称只从调用方注册表解析。"""

    incident: Incident
    collection: dict[str, list[ConnectorQuery]] = Field(min_length=1)
    validation: ValidationPlan

    @model_validator(mode="after")
    def validate_query_plan(self) -> Self:
        """在创建运行前拒绝空查询和跨阶段重复的查询 ID。"""
        if any(not queries for queries in self.collection.values()):
            raise ValueError("每个采集数据源必须包含查询")
        collection = [query for queries in self.collection.values() for query in queries]
        validation = list(self.validation.queries.values())
        ids = [query.query_id for query in [*collection, *validation]]
        if len(ids) != len(set(ids)):
            raise ValueError("调查计划中的 query_id 必须唯一")
        return self


class AnalysisContract(DomainModel):
    """根因阶段仅输出结构化报告，不允许调用写工具。"""

    hypotheses: list[Hypothesis] = Field(min_length=1)
    diagnosis: DiagnosisReport
    remediation: RemediationPlan


class _GraphState(TypedDict):
    """LangGraph 只保存路由控制，业务数据全部从日志重建。"""

    failed: bool


class InvestigationRunner:
    """运行显式查询计划，根因分析复用有界自愈的 AgentHarness。"""

    def __init__(self, store: EventStore, model: ModelProtocol,
                 connectors: Mapping[str, Connector]) -> None:
        self.store = store
        self.model = model
        self.connectors = dict(connectors)
        self._expected_remediation_id: str | None = None

    def execute(self, plan: InvestigationPlan) -> DiagnosticState:
        """执行或恢复调查，已保存查询结果和模型契约不会再次执行。"""
        plan = InvestigationPlan.model_validate(plan.to_dict())
        self._expected_remediation_id = plan.validation.remediation_id
        runtime = self.store.rebuild_state()
        starts = [event for event in self.store.load_events() if event.kind == "run/start"]
        if starts:
            if starts[0].payload.get("investigation_plan") != plan.to_dict():
                raise ValueError("恢复时的调查计划必须与日志一致")
        else:
            self.store.append("run/start", payload={"investigation_plan": plan.to_dict(), "mode": "read_only"})
        if runtime.is_terminal:
            return self.store.rebuild_diagnostic_state()
        graph = StateGraph(_GraphState)
        for stage in INVESTIGATION_STAGES:
            graph.add_node(stage, lambda state, stage=stage: self._stage(stage, plan))
        graph.add_edge(START, INVESTIGATION_STAGES[0])
        for index, stage in enumerate(INVESTIGATION_STAGES):
            following = INVESTIGATION_STAGES[index + 1] if index + 1 < len(INVESTIGATION_STAGES) else END
            graph.add_conditional_edges(stage, lambda state: state["failed"], {True: END, False: following})
        graph.compile().invoke({"failed": False})
        if not self.store.rebuild_state().is_terminal:
            state = self.store.rebuild_diagnostic_state()
            status = "PASS" if state.validation_result and state.validation_result.status == "PASS" else "FAIL"
            self.store.append("run/finish", payload={"status": status})
        return self.store.rebuild_diagnostic_state()

    def replay(self) -> DiagnosticState:
        """仅重建日志，不调用模型或连接器。"""
        return self.store.rebuild_diagnostic_state()

    def _stage(self, stage: str, plan: InvestigationPlan) -> _GraphState:
        runtime = self.store.rebuild_state()
        state = self.replay()
        if stage == "root_cause_analysis":
            if not runtime.is_stage_completed(stage):
                result = AgentHarness(
                    self.store.run_dir.parent, self.model,
                    store_factory=lambda run_id: self.store,
                ).run_stage(
                    self.store.run_id, stage, plan.incident.title,
                    handoff_contract=runtime.stage_outputs.get("timeline_correlation"),
                    system_prompt=(
                        "你是只读故障调查助手。仅根据交接证据输出 JSON，禁止执行写操作。"
                        "hypotheses 为 Hypothesis 列表，diagnosis 包含 root_cause_id、evidence_ids、"
                        "facts、excluded_hypothesis_ids、uncertainties。remediation 包含 remediation_id、"
                        "diagnosis_id（根因假设 ID）、summary、evidence_ids。"
                        "每个根因必须有支持证据，排除假设必须有反证。查询失败属于不确定因素。"
                        "修复建议不代表已执行修复。"
                        f"remediation_id 必须为 {plan.validation.remediation_id}。"
                        "Hypothesis 必须包含 hypothesis_id、statement、confidence、evidence_for、"
                        "evidence_against，可包含 predictions、next_queries。"
                    ),
                    tools=[], contract_validator=self._validate_analysis,
                )
                if not result.passed:
                    if not self.store.rebuild_state().is_terminal:
                        self.store.append("run/finish", payload={"status": "FAIL", "reason": "根因契约未通过"})
                    return {"failed": True}
            contract = AnalysisContract.model_validate(self.store.rebuild_state().stage_outputs[stage])
            self._save_analysis(contract)
            return {"failed": False}
        if runtime.is_stage_completed(stage):
            return {"failed": False}
        if runtime.current_stage != stage:
            self.store.append("stage/start", stage)
        if stage == "incident_intake":
            if state.incident is None:
                self.store.append("incident/created", stage, {"incident": plan.incident.to_dict()})
            output = {"incident": plan.incident.to_dict()}
        elif stage == "evidence_collection":
            for connector, queries in plan.collection.items():
                for query in queries:
                    self._query(connector, query, stage)
            current = self.replay()
            output = {"evidence_ids": list(current.evidence), "failed_queries": [
                key for key, result in current.observations.items() if not result.ok
            ]}
        elif stage == "timeline_correlation":
            entries = sorted([
                TimelineEntry(evidence_id=item.evidence_id, time_range=item.time_range, summary=item.summary)
                for item in state.evidence.values()
            ], key=lambda item: (item.time_range.start, item.evidence_id))
            if not state.timeline:
                self.store.append("timeline/updated", stage, {"entries": [item.to_dict() for item in entries]})
            output = {"entries": [item.to_dict() for item in entries], "observations": [
                {"query_id": result.query_id, "ok": result.ok, "next_cursor": result.next_cursor,
                 "error": result.error.to_dict() if result.error else None,
                 "evidence": [{"evidence_id": item.evidence_id, "summary": item.summary,
                               "source_type": item.source_type, "source_name": item.source_name,
                               "time_range": item.time_range.to_dict(), "content": item.content}
                              for item in result.evidence]}
                for result in state.observations.values()
            ]}
        else:
            if state.validation_plan is None:
                self.store.append("validation/started", stage, {"plan": plan.validation.to_dict()})
            for connector, query in plan.validation.queries.items():
                self._query(connector, query, stage)
            current = self.replay()
            result = current.validation_result or evaluate_validation(current)
            if current.validation_result is None:
                self.store.append("validation/finished", stage, {"result": result.to_dict()})
            output = {"result": result.to_dict()}
        self.store.append("stage/end", stage, {"status": "PASS", "contract": output})
        return {"failed": False}

    def _query(self, connector_name: str, query: ConnectorQuery, stage: str) -> None:
        state = self.replay()
        if query.query_id in state.observations:
            return
        if query.query_id not in state.queries:
            self.store.append("evidence/query", stage, {"connector": connector_name, "query": query.to_dict()})
        connector = self.connectors.get(connector_name)
        if connector is None or connector.name != connector_name:
            result = ConnectorObservation.failure(query.query_id, "QUERY_FAILED", "连接器未注册或名称不一致")
        else:
            # aiomysql 在 Windows 默认 Proactor 循环升级 TLS 时可能触发 WinError 87。
            factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
            with asyncio.Runner(loop_factory=factory) as runner:
                result = runner.run(collect_evidence(connector, query))
        try:
            self.store.append("evidence/result", stage, {"observation": result.to_dict()})
        except EventStoreError:
            # 跨查询重复 ID 等调查级冲突也必须成为可审计 Observation。
            rejected = ConnectorObservation.failure(query.query_id, "INVALID_RESULT", "证据与调查中的既有数据冲突")
            self.store.append("evidence/result", stage, {"observation": rejected.to_dict()})

    def _analysis_events(self, contract: AnalysisContract) -> list[tuple[str, dict[str, Any]]]:
        state = self.replay()
        events: list[tuple[str, dict[str, Any]]] = []
        for hypothesis in contract.hypotheses:
            existing = state.hypotheses.get(hypothesis.hypothesis_id)
            if existing is None:
                events.append(("hypothesis/created", {"hypothesis": hypothesis.to_dict()}))
            elif existing != hypothesis:
                raise ValueError("恢复时假设与已保存契约不一致")
        if state.diagnosis is None:
            events.append(("diagnosis/proposed", {"diagnosis": contract.diagnosis.to_dict()}))
        if state.remediation is None:
            events.append(("remediation/proposed", {"remediation": contract.remediation.to_dict()}))
        return events

    def _validate_analysis(self, raw: dict[str, Any]) -> tuple[bool, str]:
        try:
            contract = AnalysisContract.model_validate(raw)
            if contract.remediation.remediation_id != self._expected_remediation_id:
                raise ValueError("修复建议必须对应验证计划")
            ids = [item.hypothesis_id for item in contract.hypotheses]
            if len(ids) != len(set(ids)):
                raise ValueError("假设 ID 重复")
            events = self.store.load_events()
            for kind, payload in self._analysis_events(contract):
                events.append(Event(seq=len(events) + 1, ts=events[-1].ts,
                                    kind=kind, stage="root_cause_analysis", payload=payload))
            rebuild_diagnostic_state(events)
        except (ValidationError, EventStoreError, ValueError):
            return False, "根因报告字段、证据引用或假设关系非法，请按契约修正"
        return True, ""

    def _save_analysis(self, contract: AnalysisContract) -> None:
        for kind, payload in self._analysis_events(contract):
            self.store.append(kind, "root_cause_analysis", payload)
