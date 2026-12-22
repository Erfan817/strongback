"""pipelines.py 单元测试：四阶段闭环、契约校验、有界回退、审批挂起与断点续跑。"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from strongback.model import ModelReply, ScriptedModel, ToolCallRequest
from strongback.pipelines import (
    PipelineConfig,
    PipelineRunner,
    review_is_blocked,
    validate_contract,
    validation_failed,
)
from strongback.store import EventStore
from strongback.tools import ToolBox

REPO_ROOT = Path(__file__).resolve().parents[1]
DEMO_WORKSPACE = REPO_ROOT / "examples" / "demo_py_workspace"

DIAGNOSIS_JSON = json.dumps(
    {
        "hypotheses": ["safe_divide 未处理除零导致 ZeroDivisionError"],
        "evidence": ["calc.py:7", "tests/test_calc.py:18"],
        "next_action": "在 safe_divide 中增加 denominator == 0 返回 0.0 的保护",
    },
    ensure_ascii=False,
)
CODING_JSON = json.dumps(
    {"modified_files": ["calc.py"], "patch_summary": "safe_divide 增加除零保护"},
    ensure_ascii=False,
)
REVIEW_PASS_JSON = json.dumps(
    {
        "checks": [
            {"status": "PASS", "file_line": "calc.py:7", "issue": "无", "fix": "无需修复"}
        ]
    },
    ensure_ascii=False,
)
REVIEW_BLOCK_JSON = json.dumps(
    {
        "checks": [
            {
                "status": "BLOCK",
                "file_line": "calc.py:7",
                "issue": "仍缺少除零保护",
                "fix": "增加 denominator == 0 分支",
            }
        ]
    },
    ensure_ascii=False,
)
VALIDATION_PASS_JSON = json.dumps(
    {"command": "python -m pytest -q", "exit_code": 0, "failed_cases": []},
    ensure_ascii=False,
)
VALIDATION_FAIL_JSON = json.dumps(
    {
        "command": "python -m pytest -q",
        "exit_code": 1,
        "failed_cases": ["tests/test_calc.py::test_safe_divide_by_zero_returns_zero"],
    },
    ensure_ascii=False,
)


@pytest.fixture()
def demo_copy(tmp_path: Path) -> Path:
    if not DEMO_WORKSPACE.is_dir():
        pytest.skip("examples/demo_py_workspace 不存在")
    target = tmp_path / "demo"
    shutil.copytree(DEMO_WORKSPACE, target)
    return target


def test_validate_contract_rules() -> None:
    ok, _ = validate_contract("issue_diagnosis", json.loads(DIAGNOSIS_JSON))
    assert ok is True
    assert validate_contract("issue_diagnosis", {"hypotheses": []})[0] is False
    assert validate_contract("coding", {"modified_files": "calc.py", "patch_summary": "x"})[0] is False
    assert validate_contract("review", {"checks": [{"status": "MAYBE"}]})[0] is False
    assert validate_contract("validation", {"command": "pytest", "exit_code": "0", "failed_cases": []})[0] is False
    assert review_is_blocked(json.loads(REVIEW_BLOCK_JSON)) is True
    assert review_is_blocked(json.loads(REVIEW_PASS_JSON)) is False
    assert validation_failed(json.loads(VALIDATION_FAIL_JSON)) is True
    assert validation_failed(json.loads(VALIDATION_PASS_JSON)) is False


def test_full_pipeline_runs_four_stages_and_passes(demo_copy: Path, tmp_path: Path) -> None:
    """完整四阶段闭环：诊断 → 修复工具调用 → 审查 → 验证通过。"""
    runs_root = tmp_path / "runs"
    model = ScriptedModel(
        [
            DIAGNOSIS_JSON,
            {
                "text": "开始修复",
                "tool_calls": [
                    ToolCallRequest(name="read_file", arguments={"path": "calc.py"}, call_id="c1"),
                    ToolCallRequest(
                        name="edit_file",
                        arguments={
                            "path": "calc.py",
                            "old_string": "    return numerator / denominator",
                            "new_string": "    if denominator == 0:\n        return 0.0\n    return numerator / denominator",
                        },
                        call_id="c2",
                    ),
                ],
            },
            CODING_JSON,
            REVIEW_PASS_JSON,
            {"text": "运行测试", "tool_calls": [ToolCallRequest(name="run_tests", arguments={"args": "-q"}, call_id="c3")]},
            VALIDATION_PASS_JSON,
        ]
    )
    runner = PipelineRunner(runs_root, model, ToolBox(demo_copy))
    result = runner.execute("run-full", "修复 safe_divide 除零缺陷")

    assert result.status == "PASS"
    assert result.completed_stages == ["issue_diagnosis", "coding", "review", "validation"]
    assert result.retry_count == 0
    assert "if denominator == 0:" in (demo_copy / "calc.py").read_text(encoding="utf-8")

    events = EventStore(runs_root / "run-full", run_id="run-full").load_events()
    kinds = [e.kind for e in events]
    assert kinds.count("stage/start") == 4
    assert kinds.count("stage/end") == 4
    assert "tool/call" in kinds and "tool/result" in kinds
    assert kinds[-1] == "run/finish"
    assert events[-1].payload["status"] == "PASS"

    # 阶段隔离：coding 的输入只含上一阶段结构化契约，不携带 issue_diagnosis 原始回复文本
    coding_call = model.recorded_calls[1]
    coding_user = coding_call["messages"][1]["content"]
    assert "hypotheses" in coding_user and "traceback-diagnose" not in coding_user
    # 阶段工具 Schema 按 ACL 过滤
    coding_tools = {t["name"] for t in (coding_call["tools"] or [])}
    assert coding_tools == {"read_file", "list_files", "search_docs", "edit_file", "write_file"}


def test_review_block_rolls_back_to_coding_and_retries(demo_copy: Path, tmp_path: Path) -> None:
    """Review 返回 BLOCK 触发回退 Coding；第二次 Review 通过后进入 Validation。"""
    runs_root = tmp_path / "runs"
    model = ScriptedModel(
        [
            DIAGNOSIS_JSON,
            CODING_JSON,
            REVIEW_BLOCK_JSON,
            CODING_JSON,
            REVIEW_PASS_JSON,
            VALIDATION_PASS_JSON,
        ]
    )
    runner = PipelineRunner(
        runs_root,
        model,
        ToolBox(demo_copy),
        config=PipelineConfig(max_retries=2, max_steps_per_stage=4),
    )
    result = runner.execute("run-retry", "修复缺陷")

    assert result.status == "PASS"
    assert result.retry_count == 1
    assert result.completed_stages == ["issue_diagnosis", "coding", "review", "validation"]

    events = EventStore(runs_root / "run-retry", run_id="run-retry").load_events()
    retries = [e for e in events if e.kind == "stage/retry"]
    assert len(retries) == 1
    assert retries[0].stage == "review"
    assert retries[0].payload["to_stage"] == "coding"
    assert retries[0].payload["reason"] == "review_blocked"
    assert [e.kind for e in events].count("stage/start") == 6

    # 回退后的 coding 输入包含阻断反馈（Review 契约）
    second_coding_user = model.recorded_calls[3]["messages"][1]["content"]
    assert "仍缺少除零保护" in second_coding_user


def test_retry_exhaustion_finishes_gracefully_as_fail(demo_copy: Path, tmp_path: Path) -> None:
    """连续 BLOCK 超过 max_retries=2 后体面终止为 FAIL，模型不再被继续调用。"""
    runs_root = tmp_path / "runs"
    model = ScriptedModel(
        [
            DIAGNOSIS_JSON,
            CODING_JSON,
            REVIEW_BLOCK_JSON,
            CODING_JSON,
            REVIEW_BLOCK_JSON,
            CODING_JSON,
            REVIEW_BLOCK_JSON,
        ]
    )
    runner = PipelineRunner(
        runs_root,
        model,
        ToolBox(demo_copy),
        config=PipelineConfig(max_retries=2, max_steps_per_stage=4),
    )
    result = runner.execute("run-fail", "修复缺陷")

    assert result.status == "FAIL"
    assert result.retry_count == 2
    assert result.error is not None and "最大回退重试次数" in result.error

    store = EventStore(runs_root / "run-fail", run_id="run-fail")
    state = store.rebuild_state()
    assert state.status == "FAIL"
    assert state.is_terminal
    assert model.call_count == 7
    kinds = [e.kind for e in store.load_events()]
    assert kinds.count("stage/retry") == 2
    assert kinds[-1] == "run/finish"


def test_validation_failure_also_rolls_back(demo_copy: Path, tmp_path: Path) -> None:
    runs_root = tmp_path / "runs"
    model = ScriptedModel(
        [
            DIAGNOSIS_JSON,
            CODING_JSON,
            REVIEW_PASS_JSON,
            VALIDATION_FAIL_JSON,
            CODING_JSON,
            REVIEW_PASS_JSON,
            VALIDATION_PASS_JSON,
        ]
    )
    runner = PipelineRunner(
        runs_root,
        model,
        ToolBox(demo_copy),
        config=PipelineConfig(max_retries=2, max_steps_per_stage=4),
    )
    result = runner.execute("run-val-retry", "修复缺陷")
    assert result.status == "PASS"
    assert result.retry_count == 1
    retries = [e for e in EventStore(runs_root / "run-val-retry").load_events() if e.kind == "stage/retry"]
    assert retries[0].payload["reason"] == "validation_failed"
    assert retries[0].payload["to_stage"] == "coding"


def test_approval_gate_rejection_feeds_back_without_side_effect(demo_copy: Path, tmp_path: Path) -> None:
    """审批拒绝时写入被拦截，拒绝原因转为工具 Observation 回喂模型后可继续收敛。"""
    runs_root = tmp_path / "runs"
    model = ScriptedModel(
        [
            DIAGNOSIS_JSON,
            {
                "text": "尝试写入",
                "tool_calls": [
                    ToolCallRequest(
                        name="write_file",
                        arguments={"path": "calc.py", "content": "broken"},
                        call_id="w1",
                    )
                ],
            },
            CODING_JSON,
            REVIEW_PASS_JSON,
            VALIDATION_PASS_JSON,
        ]
    )
    gate_calls: list[tuple[str, str]] = []

    def gate(stage: str, tool: str, _args: dict[str, Any]) -> bool:
        gate_calls.append((stage, tool))
        return False

    runner = PipelineRunner(
        runs_root,
        model,
        ToolBox(demo_copy),
        config=PipelineConfig(max_steps_per_stage=4),
    )
    result = runner.execute("run-approval", "修复缺陷", approval_gate=gate)

    assert gate_calls == [("coding", "write_file")]
    assert "def safe_divide" in (demo_copy / "calc.py").read_text(encoding="utf-8")
    assert result.status == "PASS"

    events = EventStore(runs_root / "run-approval", run_id="run-approval").load_events()
    tool_results = [e for e in events if e.kind == "tool/result"]
    assert tool_results and tool_results[0].payload["ok"] is False
    assert "[APPROVAL]" in tool_results[0].payload["result"]["error"]


def test_resume_skips_completed_stages_idempotently(demo_copy: Path, tmp_path: Path) -> None:
    """模拟诊断阶段完成后崩溃，续跑仅执行剩余阶段，已完成阶段不重复执行。"""
    runs_root = tmp_path / "runs"
    run_dir = runs_root / "run-resume"
    seed_store = EventStore(run_dir, run_id="run-resume")
    seed_store.append("run/start", stage="system", payload={"task": "修复缺陷"})
    seed_store.append("stage/start", stage="issue_diagnosis", payload={})
    seed_store.append(
        "stage/end",
        stage="issue_diagnosis",
        payload={"status": "PASS", "contract": json.loads(DIAGNOSIS_JSON)},
    )
    # 模拟在 coding 阶段中途崩溃（有 stage/start 无 stage/end）
    seed_store.append("stage/start", stage="coding", payload={})

    model = ScriptedModel(
        [
            CODING_JSON,
            REVIEW_PASS_JSON,
            VALIDATION_PASS_JSON,
        ]
    )
    runner = PipelineRunner(
        runs_root,
        model,
        ToolBox(demo_copy),
        config=PipelineConfig(max_steps_per_stage=4),
    )
    result = runner.execute("run-resume", "修复缺陷")

    assert result.status == "PASS"
    events = EventStore(run_dir, run_id="run-resume").load_events()
    stage_starts = [e.stage for e in events if e.kind == "stage/start"]
    assert stage_starts.count("issue_diagnosis") == 1
    assert stage_starts.count("coding") == 2  # 原始崩溃一次 + resume 一次
    assert stage_starts.count("review") == 1
    assert stage_starts.count("validation") == 1
    # 续跑时 coding 的交接契约来自重建出的诊断阶段输出
    assert "hypotheses" in model.recorded_calls[0]["messages"][1]["content"]

    # 终态任务再次 execute 不会触发任何模型调用
    calls_before = model.call_count
    again = runner.execute("run-resume", "修复缺陷")
    assert again.status == "PASS"
    assert model.call_count == calls_before


def test_replay_is_zero_model_calls(demo_copy: Path, tmp_path: Path) -> None:
    runs_root = tmp_path / "runs"
    model = ScriptedModel([DIAGNOSIS_JSON, CODING_JSON, REVIEW_PASS_JSON, VALIDATION_PASS_JSON])
    runner = PipelineRunner(
        runs_root,
        model,
        ToolBox(demo_copy),
        config=PipelineConfig(max_steps_per_stage=4),
    )
    runner.execute("run-replay", "修复缺陷")
    calls_before = model.call_count

    replay = runner.replay("run-replay")
    assert replay["ok"] is True
    assert replay["state"]["status"] == "PASS"
    assert len(replay["events"]) == replay["state"]["last_seq"]
    assert model.call_count == calls_before


def test_feature_flags_disable_skills_knowledge_and_mcp(demo_copy: Path, tmp_path: Path) -> None:
    """baseline 配置关闭 Skills / 知识库时，System Prompt 不含 Skill 正文且 search_docs 被隐藏。"""
    runs_root = tmp_path / "runs"
    model = ScriptedModel([DIAGNOSIS_JSON, CODING_JSON, REVIEW_PASS_JSON, VALIDATION_PASS_JSON])
    toolbox = ToolBox(demo_copy, disabled_tools=frozenset({"search_docs"}))
    runner = PipelineRunner(
        runs_root,
        model,
        toolbox,
        config=PipelineConfig(
            max_steps_per_stage=4,
            enable_skills=False,
            enable_knowledge=False,
            enable_mcp=False,
        ),
    )
    result = runner.execute("run-baseline", "修复缺陷")
    assert result.status == "PASS"

    first_call = model.recorded_calls[0]
    system_prompt = first_call["messages"][0]["content"]
    assert "traceback-diagnose" not in system_prompt
    assert "可用 Skills 目录" not in system_prompt
    tool_names = {t["name"] for t in (first_call["tools"] or [])}
    assert "search_docs" not in tool_names
    assert {"read_file", "list_files"} <= tool_names
