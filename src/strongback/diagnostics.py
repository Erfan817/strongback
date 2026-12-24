"""从事件日志重建调查证据与假设，不调用模型或外部连接器。"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

from pydantic import Field, ValidationError

from strongback.connectors import ConnectorObservation, ConnectorQuery
from strongback.domain import DomainModel, Evidence, Hypothesis, Incident, NonEmptyText, TimeRange
from strongback.store import DIAGNOSTIC_EVENT_KINDS, EventStoreError

if TYPE_CHECKING:
    from strongback.store import Event


class TimelineEntry(DomainModel):
    """以证据查询窗口为边界的时间线条目。"""

    evidence_id: NonEmptyText
    time_range: TimeRange
    summary: NonEmptyText


class DiagnosisReport(DomainModel):
    """保留事实、主要假设、排除假设与不确定因素的诊断报告。"""

    root_cause_id: NonEmptyText
    evidence_ids: list[NonEmptyText] = Field(min_length=1)
    facts: list[NonEmptyText] = Field(min_length=1)
    excluded_hypothesis_ids: list[NonEmptyText] = Field(default_factory=list)
    uncertainties: list[NonEmptyText] = Field(default_factory=list)


class RemediationPlan(DomainModel):
    """仅保存建议，不授权也不执行配置或代码写操作。"""

    remediation_id: NonEmptyText
    diagnosis_id: NonEmptyText
    summary: NonEmptyText
    evidence_ids: list[NonEmptyText] = Field(min_length=1)


class ValidationCheck(DomainModel):
    """使用修复前后证据的同名顶层数值指标执行阈值检查。"""

    before_evidence_id: NonEmptyText
    after_evidence_id: NonEmptyText
    metric: NonEmptyText
    maximum: float


class ValidationPlan(DomainModel):
    """只读复查计划，查询必须晚于修复前证据窗口。"""

    validation_id: NonEmptyText
    remediation_id: NonEmptyText
    queries: dict[NonEmptyText, ConnectorQuery] = Field(min_length=1)
    checks: list[ValidationCheck] = Field(min_length=1)


class ValidationResult(DomainModel):
    """恢复结果由证据检查计算，不能由模型直接宣布。"""

    validation_id: NonEmptyText
    status: Literal["PASS", "FAIL", "INCONCLUSIVE"]
    evidence_ids: list[NonEmptyText]
    summary: NonEmptyText


@dataclass
class DiagnosticState:
    """只由事件重放得到的调查投影，不独立持久化。"""

    incident: Incident | None = None
    queries: dict[str, ConnectorQuery] = field(default_factory=dict)
    query_connectors: dict[str, str] = field(default_factory=dict)
    observations: dict[str, ConnectorObservation] = field(default_factory=dict)
    evidence: dict[str, Evidence] = field(default_factory=dict)
    hypotheses: dict[str, Hypothesis] = field(default_factory=dict)
    timeline: list[TimelineEntry] = field(default_factory=list)
    diagnosis: DiagnosisReport | None = None
    remediation: RemediationPlan | None = None
    validation_plan: ValidationPlan | None = None
    validation_result: ValidationResult | None = None
    last_seq: int = 0

    def to_dict(self) -> dict[str, object]:
        """导出供 REST/CLI 使用的独立 JSON 投影，不包含驱动配置或密码。"""
        return {
            "incident": self.incident.to_dict() if self.incident else None,
            "queries": {key: item.to_dict() for key, item in self.queries.items()},
            "query_connectors": dict(self.query_connectors),
            "observations": {key: item.to_dict() for key, item in self.observations.items()},
            "evidence": {key: item.to_dict() for key, item in self.evidence.items()},
            "hypotheses": {key: item.to_dict() for key, item in self.hypotheses.items()},
            "timeline": [item.to_dict() for item in self.timeline],
            "diagnosis": self.diagnosis.to_dict() if self.diagnosis else None,
            "remediation": self.remediation.to_dict() if self.remediation else None,
            "validation_plan": self.validation_plan.to_dict() if self.validation_plan else None,
            "validation_result": self.validation_result.to_dict() if self.validation_result else None,
            "last_seq": self.last_seq,
        }


def rebuild_diagnostic_state(events: Iterable[Event]) -> DiagnosticState:
    """按事件顺序验证并还原调查，拒绝重复 ID、非法来源和悬空引用。"""
    state = DiagnosticState()
    for event in events:
        state.last_seq = event.seq
        if event.kind not in DIAGNOSTIC_EVENT_KINDS:
            continue
        try:
            _apply_event(state, event)
        except (ValidationError, ValueError, KeyError, TypeError, AttributeError) as exc:
            # 校验异常可能携带原始输入，禁止在公开错误中包含其内容。
            raise EventStoreError(f"第 {event.seq} 条诊断事件 {event.kind} 契约非法") from exc
    return state


def _apply_event(state: DiagnosticState, event: Event) -> None:
    payload = event.payload
    if event.kind == "incident/created":
        if state.incident is not None or set(payload) != {"incident"}:
            raise ValueError("调查必须且只能创建一次")
        state.incident = Incident.model_validate(payload["incident"])
        return
    if state.incident is None:
        raise ValueError("必须先创建调查")

    if event.kind == "evidence/query":
        if set(payload) != {"connector", "query"}:
            raise ValueError("查询字段非法")
        connector = payload["connector"]
        if not isinstance(connector, str) or not connector.strip():
            raise ValueError("连接器名称不能为空")
        query = ConnectorQuery.model_validate(payload["query"])
        if query.query_id in state.queries:
            raise ValueError("查询 ID 重复")
        state.queries[query.query_id] = query
        state.query_connectors[query.query_id] = connector
    elif event.kind == "evidence/result":
        if set(payload) != {"observation"}:
            raise ValueError("结果字段非法")
        result = ConnectorObservation.model_validate(payload["observation"])
        query = state.queries[result.query_id]
        if result.query_id in state.observations:
            raise ValueError("查询结果重复")
        _validate_evidence(state, query, result)
        state.observations[result.query_id] = result
        state.evidence.update((item.evidence_id, item) for item in result.evidence)
    elif event.kind in {"hypothesis/created", "hypothesis/updated"}:
        if set(payload) != {"hypothesis"}:
            raise ValueError("假设字段非法")
        if state.diagnosis is not None:
            raise ValueError("诊断发布后不得修改其假设快照")
        hypothesis = Hypothesis.model_validate(payload["hypothesis"])
        exists = hypothesis.hypothesis_id in state.hypotheses
        if exists != (event.kind == "hypothesis/updated"):
            raise ValueError("假设创建或更新顺序非法")
        hypothesis.validate_references(list(state.evidence.values()))
        state.hypotheses[hypothesis.hypothesis_id] = hypothesis
    elif event.kind == "timeline/updated":
        if set(payload) != {"entries"} or not isinstance(payload["entries"], list):
            raise ValueError("时间线字段非法")
        entries = [TimelineEntry.model_validate(item) for item in payload["entries"]]
        if len({item.evidence_id for item in entries}) != len(entries):
            raise ValueError("时间线证据重复")
        for item in entries:
            if item.time_range != state.evidence[item.evidence_id].time_range:
                raise ValueError("时间线窗口与证据不一致")
        if entries != sorted(entries, key=lambda item: (item.time_range.start, item.evidence_id)):
            raise ValueError("时间线必须按时间排序")
        state.timeline = entries
    elif event.kind == "diagnosis/proposed":
        if set(payload) != {"diagnosis"} or state.diagnosis is not None:
            raise ValueError("诊断字段或顺序非法")
        report = DiagnosisReport.model_validate(payload["diagnosis"])
        _require_evidence(state, report.evidence_ids)
        root = state.hypotheses[report.root_cause_id]
        if not root.evidence_for or not set(root.evidence_for) <= set(report.evidence_ids):
            raise ValueError("根因报告必须包含假设的支持证据")
        if report.root_cause_id in report.excluded_hypothesis_ids:
            raise ValueError("主要根因不能同时被排除")
        for hypothesis_id in report.excluded_hypothesis_ids:
            counter = state.hypotheses[hypothesis_id].evidence_against
            if not counter or not set(counter) <= set(report.evidence_ids):
                raise ValueError("排除假设必须具备报告引用的反证")
        if any(not item.ok or item.next_cursor is not None for item in state.observations.values()) and not report.uncertainties:
            raise ValueError("查询失败必须保留不确定因素")
        state.diagnosis = report
    elif event.kind == "remediation/proposed":
        if set(payload) != {"remediation"} or state.remediation is not None or state.diagnosis is None:
            raise ValueError("修复建议字段或顺序非法")
        plan = RemediationPlan.model_validate(payload["remediation"])
        if plan.diagnosis_id != state.diagnosis.root_cause_id:
            raise ValueError("修复建议未关联根因")
        _require_evidence(state, plan.evidence_ids)
        state.remediation = plan
    elif event.kind == "validation/started":
        if set(payload) != {"plan"} or state.validation_plan is not None or state.remediation is None:
            raise ValueError("验证计划字段或顺序非法")
        plan = ValidationPlan.model_validate(payload["plan"])
        if plan.remediation_id != state.remediation.remediation_id:
            raise ValueError("验证计划未关联修复建议")
        ids = [query.query_id for query in plan.queries.values()]
        if len(ids) != len(set(ids)) or set(ids) & state.queries.keys():
            raise ValueError("验证查询 ID 重复")
        for check in plan.checks:
            before = state.evidence[check.before_evidence_id]
            if any(query.time_range.start <= before.time_range.end for query in plan.queries.values()):
                raise ValueError("验证查询必须晚于修复前窗口")
        state.validation_plan = plan
    elif event.kind == "validation/finished":
        if set(payload) != {"result"} or state.validation_result is not None:
            raise ValueError("验证结果字段或顺序非法")
        result = ValidationResult.model_validate(payload["result"])
        expected = evaluate_validation(state)
        if result != expected:
            raise ValueError("验证结果必须与证据检查一致")
        state.validation_result = result


def _require_evidence(state: DiagnosticState, ids: list[str]) -> None:
    if len(ids) != len(set(ids)) or not set(ids) <= state.evidence.keys():
        raise ValueError("证据引用重复或不存在")


def evaluate_validation(state: DiagnosticState) -> ValidationResult:
    """从已落盘查询与数值证据计算恢复状态，数据缺失时保留不确定结果。"""
    plan = state.validation_plan
    if plan is None:
        raise ValueError("验证尚未开始")
    queries = list(plan.queries.values())
    for connector, query in plan.queries.items():
        if (state.queries.get(query.query_id) != query
                or state.query_connectors.get(query.query_id) != connector):
            raise ValueError("验证查询与计划不一致")
    results = [state.observations.get(query.query_id) for query in queries]
    if any(result is None for result in results):
        raise ValueError("验证查询尚未完成")
    ids = [item.evidence_id for result in results if result is not None for item in result.evidence]
    status = "PASS"
    if any(not result.ok or result.next_cursor is not None for result in results if result is not None):
        status = "INCONCLUSIVE"
    else:
        for check in plan.checks:
            before = state.evidence[check.before_evidence_id]
            after = state.evidence.get(check.after_evidence_id)
            if after is None or after.evidence_id not in ids:
                status = "INCONCLUSIVE"
                break
            if (before.source_type, before.source_name, before.query_scope) != (
                after.source_type, after.source_name, after.query_scope,
            ):
                status = "INCONCLUSIVE"
                break
            if {before.provenance.connector, after.provenance.connector} & {"loki", "nacos"} or "source_binding" in before.content or "source_binding" in after.content:
                if (before.provenance.connector != after.provenance.connector
                        or before.query_type != after.query_type or not before.content.get("source_binding")
                        or before.content["source_binding"] != after.content.get("source_binding")):
                    status = "INCONCLUSIVE"
                    break
            # 同一来源可能返回多个分区或指标，数值比较前核对记录身份。
            identity_fields = ("topic", "partition") if before.source_type == "kafka" else (
                ("metric",) if before.source_type == "mysql" and (
                    before.query_type == "mysql.inspect_connections"
                    or "metric" in before.content or "metric" in after.content
                ) else ()
            )
            if any(key not in before.content or key not in after.content
                   or before.content[key] != after.content[key] for key in identity_fields):
                status = "INCONCLUSIVE"
                break
            previous, current = before.content.get(check.metric), after.content.get(check.metric)
            if any(type(value) not in {int, float} for value in (previous, current)):
                status = "INCONCLUSIVE"
                break
            if not (previous > check.maximum and current <= check.maximum):
                status = "FAIL"
    summaries = {"PASS": "修复后数值指标通过阈值检查", "FAIL": "修复后指标未满足恢复条件",
                 "INCONCLUSIVE": "验证证据不足或查询失败，无法确认恢复"}
    return ValidationResult(validation_id=plan.validation_id, status=status,
                            evidence_ids=ids, summary=summaries[status])


def _validate_evidence(
    state: DiagnosticState, query: ConnectorQuery, result: ConnectorObservation,
) -> None:
    if len(result.evidence) > query.max_results:
        raise ValueError("证据条数超过预算")
    ids = [item.evidence_id for item in result.evidence]
    if len(ids) != len(set(ids)) or set(ids) & state.evidence.keys():
        raise ValueError("证据 ID 必须在调查内唯一")
    for item in result.evidence:
        if (
            not item.redacted
            or item.source_type != query.source_type
            or item.source_name != query.source_name
            or item.query_type != query.query_type
            or item.time_range != query.time_range
            or item.query_scope != query.query_scope
            or item.provenance.query_id != query.query_id
            or item.provenance.connector != state.query_connectors[query.query_id]
        ):
            raise ValueError("证据脱敏状态或来源非法")
    size = len(json.dumps(
        [item.to_dict() for item in result.evidence], ensure_ascii=False, allow_nan=False,
    ).encode("utf-8"))
    if result.ok and size > query.max_bytes:
        raise ValueError("证据字节数超过预算")
    if result.stats is not None and (
        result.stats.evidence_count != len(result.evidence)
        or result.stats.result_bytes != (size if result.ok else 0)
    ):
        raise ValueError("查询审计规模与实际交付证据不一致")
