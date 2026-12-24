"""bench.py 单元测试：任务集加载、汇总统计、真实模型评测流程与报告渲染。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from strongback.bench import (
    BENCH_CONFIGS,
    BenchError,
    BenchRunner,
    BenchTask,
    TrialRecord,
    load_bench_tasks,
    render_bench_report,
    render_reliability_report,
    summarize_trials,
    write_bench_report,
    write_reliability_report,
)
from strongback.model import ModelReply
from strongback.cli import main


class _StageContractModel:
    """离线测试用假模型：按当前阶段返回合法契约 JSON，并报告固定 token 用量。"""

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.calls = 0

    def complete(self, messages: Any, tools: Any = None) -> ModelReply:
        self.calls += 1
        system_text = str(messages[0].get("content", ""))
        if "`issue_diagnosis`" in system_text:
            payload = {"hypotheses": ["缺陷"], "evidence": ["a.py"], "next_action": "修复"}
        elif "`coding`" in system_text:
            payload = {"modified_files": [], "patch_summary": "无需修改"}
        elif "`review`" in system_text:
            payload = {
                "checks": [
                    {"status": "PASS", "file_line": "a.py:1", "issue": "ok", "fix": "无"}
                ]
            }
        else:
            payload = {"command": "pytest", "exit_code": 0, "failed_cases": []}
        return ModelReply(
            text=json.dumps(payload, ensure_ascii=False),
            tokens_in=10,
            tokens_out=5,
        )


def _write_task(
    root: Path,
    task_id: str,
    *,
    failing: bool = False,
    prompt: str = "修复 add 函数",
) -> Path:
    task_dir = root / task_id
    workspace = task_dir / "workspace"
    hidden = task_dir / "hidden"
    workspace.mkdir(parents=True)
    hidden.mkdir(parents=True)
    (workspace / "a.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    expected = 999 if failing else 3
    (hidden / "test_hidden.py").write_text(
        "import sys\nfrom pathlib import Path\n"
        "sys.path.insert(0, str(Path.cwd()))\n"
        "from a import add\n\n"
        f"def test_add():\n    assert add(1, 2) == {expected}\n",
        encoding="utf-8",
    )
    task_json = {
        "id": task_id,
        "title": f"任务 {task_id}",
        "prompt": prompt,
        "tags": ["demo"],
    }
    (task_dir / "task.json").write_text(
        json.dumps(task_json, ensure_ascii=False), encoding="utf-8"
    )
    return task_dir


def test_load_bench_tasks_reads_metadata_and_filters(tmp_path: Path) -> None:
    _write_task(tmp_path, "t1")
    _write_task(tmp_path, "t2")

    tasks = load_bench_tasks(tmp_path)
    assert [task.task_id for task in tasks] == ["t1", "t2"]
    assert tasks[0].hidden_dir is not None
    assert tasks[0].test_command[:2] == ("{python}", "-m")

    filtered = load_bench_tasks(tmp_path, task_ids=["t2"])
    assert [task.task_id for task in filtered] == ["t2"]


def test_load_bench_tasks_rejects_invalid_sets(tmp_path: Path) -> None:
    with pytest.raises(BenchError):
        load_bench_tasks(tmp_path / "missing")

    valid_root = tmp_path / "valid"
    _write_task(valid_root, "only")
    with pytest.raises(BenchError, match="未知任务 ID"):
        load_bench_tasks(valid_root, task_ids=["nope"])

    broken_root = tmp_path / "broken-set"
    task_dir = _write_task(broken_root, "broken")
    (task_dir / "task.json").write_text(json.dumps({"id": "broken"}), encoding="utf-8")
    with pytest.raises(BenchError, match="title"):
        load_bench_tasks(broken_root)


def test_summarize_trials_computes_pass_metrics_and_averages() -> None:
    records = [
        TrialRecord("t1", "full", 1, True, "passed", 2.0, 10, 5, 4, 2, 0, 0, "PASS"),
        TrialRecord("t1", "full", 2, True, "passed", 4.0, 30, 15, 6, 3, 1, 1, "PASS"),
        TrialRecord("t2", "full", 1, False, "tests_failed", 6.0, 20, 10, 5, 1, 0, 0, "PASS"),
        TrialRecord("t2", "full", 2, True, "passed", 8.0, 10, 5, 4, 2, 0, 0, "PASS"),
    ]
    summary = summarize_trials(records, trials=2)
    assert summary["pass_at_1"] == pytest.approx(0.75)
    # t1 两次全过，t2 只过一次 => pass^2 = 0.5
    assert summary["pass_k"] == pytest.approx(0.5)
    assert summary["avg_tokens_in"] == pytest.approx(17.5)
    assert summary["avg_tokens_out"] == pytest.approx(8.75)
    assert summary["avg_duration_s"] == pytest.approx(5.0)
    assert summary["avg_tool_errors"] == pytest.approx(0.25)
    assert summary["failure_breakdown"]["tests_failed"] == 1
    assert summary["failure_breakdown"]["passed"] == 3


def test_summarize_trials_empty_returns_zeros() -> None:
    summary = summarize_trials([], trials=3)
    assert summary["pass_at_1"] == 0.0
    assert summary["pass_k"] == 0.0
    assert summary["total"] == 0


def test_bench_runner_end_to_end_with_fake_model(tmp_path: Path) -> None:
    tasks_dir = tmp_path / "tasks"
    _write_task(tasks_dir, "pass-task")
    _write_task(tasks_dir, "fail-task", failing=True)
    tasks = load_bench_tasks(tasks_dir)

    runner = BenchRunner(
        model_factory=_StageContractModel,
        model_label="fake-model",
        tasks=tasks,
        trials=2,
        configs=BENCH_CONFIGS,
        work_root=tmp_path / "work",
        skills_dir=Path("skills"),
        knowledge_dir=Path("knowledge"),
    )
    result = runner.run()

    assert result["model"] == "fake-model"
    assert result["trials"] == 2
    assert result["task_count"] == 2
    assert list(result["configs"]) == list(BENCH_CONFIGS)
    full = result["configs"]["full"]
    assert full["pass_at_1"] == pytest.approx(0.5)
    assert full["passed"] == 2
    assert full["avg_tokens_in"] == 40.0
    assert full["avg_tokens_out"] == 20.0
    assert full["failure_breakdown"]["tests_failed"] == 2
    assert result["reliability"]["runs"] == 16
    assert result["reliability"]["model_calls"] == 64
    assert result["reliability"]["tests_failed_runs"] == 8

    report = render_bench_report(result)
    assert "# Strongback 真实模型评测报告" in report
    assert "fake-model" in report
    assert "pass-task" in report and "fail-task" in report
    assert "knowledge_only" in report

    written = write_bench_report(result, tmp_path / "reports" / "bench.md")
    assert written.read_text(encoding="utf-8") == report

    rel = render_reliability_report(result)
    assert "# Strongback 模型路径可靠性报告" in rel
    assert "工具调用总数" in rel
    assert write_reliability_report(result, tmp_path / "reports" / "rel.md").is_file()


def test_bench_runner_rejects_invalid_arguments(tmp_path: Path) -> None:
    tasks_dir = tmp_path / "tasks"
    _write_task(tasks_dir, "t1")
    tasks = load_bench_tasks(tasks_dir)

    with pytest.raises(BenchError):
        BenchRunner(
            model_factory=_StageContractModel,
            model_label="fake",
            tasks=tasks,
            trials=0,
        )
    with pytest.raises(BenchError):
        BenchRunner(
            model_factory=_StageContractModel,
            model_label="fake",
            tasks=tasks,
            configs=("unknown",),
        )
    with pytest.raises(BenchError):
        BenchRunner(
            model_factory=_StageContractModel,
            model_label="fake",
            tasks=[],
        )


def test_cli_bench_writes_reports_with_monkeypatched_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    tasks_dir = tmp_path / "tasks"
    _write_task(tasks_dir, "t1")

    import strongback.cli as cli_module

    monkeypatch.setattr(cli_module, "OpenAICompatModel", _StageContractModel)

    report_path = tmp_path / "reports" / "bench.md"
    code = main(
        [
            "bench",
            "--model",
            "fake-cli-model",
            "--tasks-dir",
            str(tasks_dir),
            "--trials",
            "1",
            "--configs",
            "full",
            "--report",
            str(report_path),
        ]
    )
    assert code == 0
    out = capsys.readouterr().out
    assert "bench full: pass@1=1.00" in out
    assert report_path.is_file()
    assert (tmp_path / "reports" / "model-reliability.md").is_file()


def test_cli_bench_reports_missing_task_dir(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code = main(["bench", "--tasks-dir", str(tmp_path / "missing"), "--trials", "1"])
    assert code == 1
    assert "加载评测任务集失败" in capsys.readouterr().err


def test_render_bench_report_cost_column() -> None:
    result = {
        "model": "m",
        "trials": 1,
        "task_count": 1,
        "configs": {
            "full": {
                "total": 1,
                "passed": 1,
                "pass_at_1": 1.0,
                "pass_k": 1.0,
                "avg_tokens_in": 1_000_000.0,
                "avg_tokens_out": 0.0,
                "avg_duration_s": 1.0,
                "avg_model_calls": 4.0,
                "avg_tool_calls": 0.0,
                "avg_tool_errors": 0.0,
                "avg_retries": 0.0,
                "failure_breakdown": {
                    "passed": 1,
                    "tests_failed": 0,
                    "pipeline_error": 0,
                    "timeout": 0,
                    "error": 0,
                },
                "tasks": [],
            }
        },
        "reliability": {"runs": 1},
    }
    report = render_bench_report(result, price_in=2.0, price_out=4.0)
    assert "$2.0000" in report
    assert render_bench_report(result).count("| — |") == 1
