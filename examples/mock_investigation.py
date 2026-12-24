"""配置变更导致连接池耗尽的离线示例，所有证据与模型答案均为预置。"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from strongback.connectors import ConnectorQuery, MockConnector
from strongback.diagnostics import ValidationCheck, ValidationPlan
from strongback.domain import Evidence, Hypothesis, Incident, TimeRange
from strongback.investigation import InvestigationPlan, InvestigationRunner
from strongback.model import ScriptedModel
from strongback.store import EventStore


def build_demo() -> tuple[InvestigationPlan, ScriptedModel, dict[str, MockConnector]]:
    """构造脱敏合成场景，不连接真实系统、不执行任何修复。"""
    incident = Incident(
        incident_id="inc-demo-pool", title="配置变更后订单服务请求超时",
        environment="demo", service="orders",
        time_range=TimeRange(start="2026-12-24T10:00:00+08:00", end="2026-12-24T10:10:00+08:00"),
        symptoms=["HTTP 504 增加", "数据库连接获取超时"], correlation_keys=["service", "config_version"],
    )
    definitions = [
        ("config", "config.diff", "config", "orders-config", "ev-config", "10:00:00", "10:01:00",
         "10:00 配置发布将连接池最大值从 20 降为 2", {"pool_max_before": 20, "pool_max_after": 2}),
        ("logs", "logs.search", "logs", "orders-log", "ev-logs", "10:02:00", "10:05:00",
         "配置发布后出现连接池等待超时，计数 120", {"timeout_count": 120, "pool_active": 2, "pool_max": 2}),
        ("mysql", "mysql.inspect_connections", "mysql", "orders-db", "ev-mysql", "10:03:00", "10:05:00",
         "MySQL 连接余量充足且没有锁等待", {"connections": 12, "maximum": 200, "lock_waits": 0}),
        ("logs", "logs.verify", "logs", "orders-log", "ev-logs-after", "10:20:00", "10:25:00",
         "预置回滚后窗口内连接池超时计数为 0", {"timeout_count": 0, "pool_active": 5, "pool_max": 20}),
    ]
    collection: dict[str, list[ConnectorQuery]] = {}
    responses: dict[str, dict[str, list[Evidence]]] = {}
    queries: dict[str, ConnectorQuery] = {}
    for connector, query_type, source_type, source_name, eid, start, end, summary, content in definitions:
        query = ConnectorQuery(
            query_id=f"q-{eid}", source_type=source_type, source_name=source_name, query_type=query_type,
            time_range=TimeRange(start=f"2026-12-24T{start}+08:00", end=f"2026-12-24T{end}+08:00"),
            query_scope={"service": "orders", "environment": "demo"},
        )
        queries[eid] = query
        evidence = Evidence(
            evidence_id=eid, source_type=source_type, source_name=source_name,
            query_type=query_type, time_range=query.time_range, query_scope=query.query_scope,
            observed_at=query.time_range.end, summary=summary, content=content,
            provenance={"connector": connector, "query_id": query.query_id},
            sensitivity="internal", redacted=True,
        )
        responses.setdefault(connector, {})[query_type] = [evidence]
        if eid != "ev-logs-after":
            collection.setdefault(connector, []).append(query)
    validation = ValidationPlan(
        validation_id="validation-demo", remediation_id="remediation-demo",
        queries={"logs": queries["ev-logs-after"]},
        checks=[ValidationCheck(before_evidence_id="ev-logs", after_evidence_id="ev-logs-after",
                                metric="timeout_count", maximum=0.0)],
    )
    root = Hypothesis(
        hypothesis_id="h-pool", statement="连接池上限误降为 2 导致请求等待超时", confidence=0.92,
        evidence_for=["ev-config", "ev-logs"], predictions=["恢复连接池上限后超时减少"],
    )
    excluded = Hypothesis(
        hypothesis_id="h-db", statement="MySQL 全局连接耗尽或锁等待", confidence=0.05,
        evidence_against=["ev-mysql"],
    )
    analysis = {
        "hypotheses": [root.to_dict(), excluded.to_dict()],
        "diagnosis": {
            "root_cause_id": root.hypothesis_id, "evidence_ids": ["ev-config", "ev-logs", "ev-mysql"],
            "facts": ["配置发布降低了连接池上限", "错误发生在配置发布后", "MySQL 仍有连接余量"],
            "excluded_hypothesis_ids": [excluded.hypothesis_id],
            "uncertainties": ["全部内容为合成预置数据，不能证明真实模型或生产环境诊断能力"],
        },
        "remediation": {
            "remediation_id": "remediation-demo", "diagnosis_id": root.hypothesis_id,
            "summary": "建议经审批恢复连接池上限到 20；示例未执行回滚，仅读取预置恢复证据",
            "evidence_ids": ["ev-config", "ev-logs"],
        },
    }
    return (
        InvestigationPlan(incident=incident, collection=collection, validation=validation),
        ScriptedModel([json.dumps(analysis, ensure_ascii=False)]),
        {name: MockConnector(name, values) for name, values in responses.items()},
    )


def main() -> int:
    """运行或回放演示，JSON 输出可供核对报告与恢复状态。"""
    parser = argparse.ArgumentParser(description="只读 Mock 排障演示，不连接真实数据源")
    parser.add_argument("--runs-dir", default="runs")
    parser.add_argument("--run-id", default="mock-investigation")
    parser.add_argument("--replay", action="store_true")
    args = parser.parse_args()
    if not args.run_id or any(character not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-" for character in args.run_id):
        parser.error("run-id 仅允许英文字母、数字、下划线和连字符")
    plan, model, connectors = build_demo()
    store = EventStore(Path(args.runs_dir) / args.run_id)
    runner = InvestigationRunner(store, model, connectors)
    if args.replay and not store.events_path.exists():
        parser.error("未找到可回放的日志")
    state = runner.replay() if args.replay else runner.execute(plan)
    print(json.dumps({
        "demo_only": True, "model_calls": model.call_count,
        "status": store.rebuild_state().status, "evidence_ids": list(state.evidence),
        "timeline": [item.to_dict() for item in state.timeline],
        "diagnosis": state.diagnosis.to_dict() if state.diagnosis else None,
        "remediation": state.remediation.to_dict() if state.remediation else None,
        "validation": state.validation_result.to_dict() if state.validation_result else None,
    }, ensure_ascii=False, indent=2))
    return 0 if state.validation_result and state.validation_result.status == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
