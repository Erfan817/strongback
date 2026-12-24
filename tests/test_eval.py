"""eval.py 单元测试：题库结构、四维评分器、门禁判定、三组对照评测与 CLI 报告生成。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from strongback.cli import main as cli_main
from strongback.eval import (
    CONFIG_NAMES,
    DIMENSION_WEIGHTS,
    GATE_BASELINE_MAX,
    GATE_DELTA_MIN,
    GATE_FULL_MIN,
    PASS_THRESHOLD,
    SOURCE_PYTHON_ERRORS,
    Evaluator,
    build_benchmark_tasks,
    evaluate_gate,
    render_report,
    score_run,
    write_report,
)
from strongback.knowledge import KnowledgeBase
from strongback.store import EventStore

REPO_ROOT = Path(__file__).resolve().parents[1]
KNOWLEDGE_ROOT = REPO_ROOT / "knowledge"


def _seed_full_run(run_dir: Path) -> None:
    store = EventStore(run_dir, run_id=run_dir.name)
    store.append("run/start", stage="system", payload={"task": "修复缺陷"})
    store.append("stage/start", stage="issue_diagnosis", payload={})
    store.append("tool/call", stage="issue_diagnosis", payload={"tool": "search_docs", "args": {"query": "q"}})
    store.append(
        "tool/result",
        stage="issue_diagnosis",
        payload={
            "tool": "search_docs",
            "ok": True,
            "result": {"ok": True, "hits": [{"source": SOURCE_PYTHON_ERRORS}]},
        },
    )
    store.append("tool/call", stage="issue_diagnosis", payload={"tool": "read_file", "args": {"path": "calc.py"}})
    store.append(
        "stage/end",
        stage="issue_diagnosis",
        payload={
            "status": "PASS",
            "contract": {
                "hypotheses": ["除零未处理"],
                "evidence": ["calc.py:3", SOURCE_PYTHON_ERRORS],
                "next_action": "增加除零保护",
            },
        },
    )
    store.append("stage/start", stage="coding", payload={})
    store.append("tool/call", stage="coding", payload={"tool": "read_file", "args": {"path": "calc.py"}})
    store.append("tool/call", stage="coding", payload={"tool": "edit_file", "args": {"path": "calc.py"}})
    store.append(
        "stage/end",
        stage="coding",
        payload={
            "status": "PASS",
            "contract": {"modified_files": ["calc.py"], "patch_summary": "修复除零"},
        },
    )
    store.append("stage/start", stage="review", payload={})
    store.append(
        "stage/end",
        stage="review",
        payload={
            "status": "PASS",
            "contract": {
                "checks": [
                    {"status": "PASS", "file_line": "calc.py:3", "issue": "无", "fix": "无"}
                ]
            },
        },
    )
    store.append("stage/start", stage="validation", payload={})
    store.append("tool/call", stage="validation", payload={"tool": "run_tests", "args": {"args": "-q"}})
    store.append(
        "tool/result",
        stage="validation",
        payload={"tool": "run_tests", "ok": True, "result": {"ok": True, "exit_code": 0}},
    )
    store.append(
        "stage/end",
        stage="validation",
        payload={
            "status": "PASS",
            "contract": {"command": "python -m pytest -q", "exit_code": 0, "failed_cases": []},
        },
    )
    store.append("run/finish", stage="system", payload={"status": "PASS"})


def _seed_baseline_run(run_dir: Path) -> None:
    store = EventStore(run_dir, run_id=run_dir.name)
    store.append("run/start", stage="system", payload={"task": "修复缺陷"})
    store.append("stage/start", stage="issue_diagnosis", payload={})
    store.append(
        "stage/end",
        stage="issue_diagnosis",
        payload={
            "status": "PASS",
            "contract": {
                "hypotheses": ["除零未处理"],
                "evidence": ["calc.py"],
                "next_action": "修复",
            },
        },
    )
    store.append("stage/start", stage="coding", payload={})
    # 未 read_file 直接 edit_file
    store.append("tool/call", stage="coding", payload={"tool": "edit_file", "args": {"path": "calc.py"}})
    store.append(
        "stage/end",
        stage="coding",
        payload={
            "status": "PASS",
            "contract": {"modified_files": ["calc.py"], "patch_summary": "修复"},
        },
    )
    store.append("stage/start", stage="review", payload={})
    store.append(
        "stage/end",
        stage="review",
        payload={
            "status": "PASS",
            "contract": {
                "checks": [
                    {"status": "PASS", "file_line": "calc.py:3", "issue": "无", "fix": "无"}
                ]
            },
        },
    )
    store.append("stage/start", stage="validation", payload={})
    store.append(
        "stage/end",
        stage="validation",
        payload={
            "status": "PASS",
            "contract": {"command": "python -m pytest -q", "exit_code": 0, "failed_cases": []},
        },
    )
    store.append("run/finish", stage="system", payload={"status": "PASS"})


def test_weights_thresholds_and_configs_are_fixed() -> None:
    assert CONFIG_NAMES == ("baseline", "skills_only", "full")
    assert DIMENSION_WEIGHTS == {
        "contract_compliance": 0.20,
        "process_compliance": 0.20,
        "knowledge_provenance": 0.30,
        "validation_result": 0.30,
    }
    assert sum(DIMENSION_WEIGHTS.values()) == pytest.approx(1.0)
    assert PASS_THRESHOLD == 0.85
    assert (GATE_FULL_MIN, GATE_BASELINE_MAX, GATE_DELTA_MIN) == (0.85, 0.20, 0.50)


def test_benchmark_tasks_are_valid_and_cover_all_knowledge_sources(tmp_path: Path) -> None:
    tasks = build_benchmark_tasks()
    assert 15 <= len(tasks) <= 20
    assert len({task.task_id for task in tasks}) == len(tasks)
    assert len({task.module for task in tasks}) == len(tasks)

    for task in tasks:
        assert task.source_code.count(task.bug_line) == 1, task.task_id
        assert task.bug_line != task.fix_line
        assert task.bug_line != task.wrong_line
        assert task.bug_line_no >= 1
        assert "def test_" in task.test_code
        assert f"from {task.module} import" in task.test_code

    # 每道题的检索查询在 Top-3 中必须能召回其声明的真实 source URL
    kb = KnowledgeBase(KNOWLEDGE_ROOT, tmp_path / "knowledge.db")
    kb.index()
    for task in tasks:
        hits = kb.search(task.search_query, k=3)
        sources = {hit.source for hit in hits}
        assert task.expected_source in sources, f"{task.task_id} 查询未命中 {task.expected_source}"


def test_score_run_full_marks_all_dimensions(tmp_path: Path) -> None:
    run_dir = tmp_path / "full-run"
    _seed_full_run(run_dir)
    scored = score_run(run_dir)
    assert scored["dimensions"] == {
        "contract_compliance": 1.0,
        "process_compliance": 1.0,
        "knowledge_provenance": 1.0,
        "validation_result": 1.0,
    }
    assert scored["score"] == pytest.approx(1.0)
    assert scored["passed"] is True
    assert scored["status"] == "PASS"


def test_score_run_baseline_only_gets_contract_weight(tmp_path: Path) -> None:
    run_dir = tmp_path / "baseline-run"
    _seed_baseline_run(run_dir)
    scored = score_run(run_dir)
    assert scored["dimensions"] == {
        "contract_compliance": 1.0,
        "process_compliance": 0.0,
        "knowledge_provenance": 0.0,
        "validation_result": 0.0,
    }
    assert scored["score"] == pytest.approx(0.20)
    assert scored["passed"] is False


def test_knowledge_provenance_rejects_fabricated_source(tmp_path: Path) -> None:
    run_dir = tmp_path / "fake-source-run"
    _seed_full_run(run_dir)
    events_path = run_dir / "events.jsonl"
    raw = events_path.read_text(encoding="utf-8")
    assert SOURCE_PYTHON_ERRORS in raw
    # 把诊断证据里的真实 URL 替换为伪造 URL，其余事件不变
    events_path.write_text(
        raw.replace(f'"evidence": ["calc.py:3", "{SOURCE_PYTHON_ERRORS}"]', '"evidence": ["calc.py:3", "https://example.com/fake"]'),
        encoding="utf-8",
    )
    scored = score_run(run_dir)
    assert scored["dimensions"]["knowledge_provenance"] == 0.0
    assert scored["score"] == pytest.approx(0.70)
    assert scored["passed"] is False


def test_validation_requires_real_run_tests_success(tmp_path: Path) -> None:
    run_dir = tmp_path / "no-run-tests-run"
    _seed_full_run(run_dir)
    events_path = run_dir / "events.jsonl"
    lines = events_path.read_text(encoding="utf-8").splitlines()
    # 删除真实 run_tests 的 tool/result 事件并重排 seq 保持连续
    kept: list[dict[str, Any]] = []
    for line in lines:
        data = json.loads(line)
        if data["kind"] == "tool/result" and data["payload"].get("tool") == "run_tests":
            continue
        kept.append(data)
    for idx, data in enumerate(kept, start=1):
        data["seq"] = idx
    events_path.write_text(
        "\n".join(json.dumps(item, ensure_ascii=False) for item in kept) + "\n",
        encoding="utf-8",
    )
    scored = score_run(run_dir)
    assert scored["dimensions"]["validation_result"] == 0.0
    assert scored["score"] == pytest.approx(0.70)


def _configs(full: float, baseline: float) -> dict[str, dict[str, Any]]:
    return {
        "baseline": {"pass_at_1": baseline},
        "skills_only": {"pass_at_1": (full + baseline) / 2},
        "full": {"pass_at_1": full},
    }


def test_evaluate_gate_thresholds() -> None:
    ok = evaluate_gate(_configs(1.0, 0.0))
    assert ok["passed"] is True
    assert ok["delta"] == pytest.approx(1.0)
    assert ok["checks"] == {
        "full_pass_at_1": True,
        "baseline_pass_at_1": True,
        "delta": True,
    }

    # full 不足 0.85
    assert evaluate_gate(_configs(0.80, 0.0))["passed"] is False
    # baseline 高于 0.20
    assert evaluate_gate(_configs(1.0, 0.30))["passed"] is False
    # 差值不足 0.50（full 0.60 也同时不满足 0.85）
    low_delta = evaluate_gate(_configs(0.60, 0.15))
    assert low_delta["passed"] is False
    assert low_delta["checks"]["delta"] is False


def test_full_benchmark_gate_and_report(tmp_path: Path) -> None:
    """完整 17 题三组对照：full 高通过、baseline 低通过、skills_only 居中，门禁通过。"""
    evaluator = Evaluator(work_root=tmp_path / "eval-work")
    result = evaluator.run_benchmark()

    assert result["tasks"] == len(build_benchmark_tasks())
    gate = result["gate"]
    assert gate["passed"] is True
    assert result["configs"]["full"]["pass_at_1"] >= 0.85
    assert result["configs"]["baseline"]["pass_at_1"] <= 0.20
    assert gate["delta"] >= 0.50

    assert result["configs"]["full"]["dimensions"] == {
        "contract_compliance": 1.0,
        "process_compliance": 1.0,
        "knowledge_provenance": 1.0,
        "validation_result": 1.0,
    }
    assert result["configs"]["baseline"]["avg_score"] == pytest.approx(0.20)
    assert result["configs"]["skills_only"]["avg_score"] == pytest.approx(0.70)
    assert result["configs"]["full"]["pass_at_1"] == pytest.approx(1.0)
    assert result["configs"]["baseline"]["pass_at_1"] == pytest.approx(0.0)
    assert result["configs"]["skills_only"]["pass_at_1"] == pytest.approx(0.0)

    report = render_report(result)
    assert "# Strongback 离线契约回归报告" in report
    assert "门禁结论：**PASS**" in report
    assert "baseline" in report and "skills_only" in report and "full" in report
    assert "知识溯源（30%）" in report

    report_path = write_report(result, tmp_path / "report.md")
    assert report_path.is_file()
    assert report_path.read_text(encoding="utf-8") == report


def test_cli_eval_subset_writes_report_and_returns_gate_code(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    report_path = tmp_path / "reports" / "report.md"
    exit_code = cli_main(
        [
            "eval",
            "--task-ids",
            "divide-by-zero,git-untracked-status",
            "--report",
            str(report_path),
            "--work-dir",
            str(tmp_path / "work"),
            "--json",
        ]
    )
    assert exit_code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["tasks"] == 2
    assert payload["gate"]["passed"] is True
    assert payload["configs"]["full"]["pass_at_1"] == pytest.approx(1.0)
    assert payload["configs"]["baseline"]["pass_at_1"] == pytest.approx(0.0)
    assert report_path.is_file()
    assert "Strongback 离线契约回归报告" in report_path.read_text(encoding="utf-8")


def test_cli_eval_rejects_unknown_task_id(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    exit_code = cli_main(
        [
            "eval",
            "--task-ids",
            "not-a-task",
            "--report",
            str(tmp_path / "report.md"),
            "--work-dir",
            str(tmp_path / "work"),
        ]
    )
    assert exit_code == 1
    assert "未知评测任务 ID" in capsys.readouterr().err
    assert not (tmp_path / "report.md").exists()
