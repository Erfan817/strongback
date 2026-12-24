"""Strongback 真实模型能力评测器（bench）。

与 ``eval.py`` 的离线契约回归套件不同，本模块面向真实大模型：

- 任务集来自 ``benchmarks/tasks/<task_id>/`` 下的独立工作区快照与隐藏测试；
- 每个配置重复运行 N 次（trials），统计 pass@1、pass^k、平均 token、耗时、轮数与失败分类；
- 支持 ``baseline`` / ``skills_only`` / ``knowledge_only`` / ``full`` 四组消融配置；
- 不参与 CI 门禁，只产出可复现的评测报告。

本模块自身不发起网络请求，模型通过 ``model_factory`` 注入，便于离线单测。
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from strongback.knowledge import KnowledgeBase
from strongback.model import ModelProtocol
from strongback.pipelines import PipelineConfig, PipelineRunner
from strongback.skills import SkillLoader, default_knowledge_root, default_skills_root
from strongback.store import EventStore
from strongback.tools import ToolBox

# 四组消融配置：baseline 全关、skills_only 仅技能、knowledge_only 仅知识库、full 全开
BENCH_CONFIGS: tuple[str, ...] = ("baseline", "skills_only", "knowledge_only", "full")

# 失败分类
FAILURE_CATEGORIES: tuple[str, ...] = (
    "passed",
    "tests_failed",
    "pipeline_error",
    "timeout",
    "error",
)

DEFAULT_TASK_TIMEOUT: float = 300.0


class BenchError(ValueError):
    """评测任务集格式非法或评测配置错误。"""


@dataclass(frozen=True, slots=True)
class BenchTask:
    """单道能力评测任务：初始工作区快照、提示词与隐藏测试命令。"""

    task_id: str
    title: str
    prompt: str
    workspace_dir: Path
    hidden_dir: Path | None
    test_command: tuple[str, ...]
    tags: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        """转换为可序列化字典（不包含绝对路径）。"""
        return {
            "task_id": self.task_id,
            "title": self.title,
            "prompt": self.prompt,
            "test_command": list(self.test_command),
            "tags": list(self.tags),
        }


def load_bench_tasks(
    tasks_dir: Path | str,
    *,
    task_ids: Sequence[str] | None = None,
) -> list[BenchTask]:
    """从任务目录加载 ``<task_id>/task.json``，并按需筛选任务 ID。"""
    root = Path(tasks_dir)
    if not root.is_dir():
        raise BenchError(f"任务集目录不存在: {root}")

    tasks: list[BenchTask] = []
    for task_json in sorted(root.glob("*/task.json")):
        data = json.loads(task_json.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise BenchError(f"{task_json} 顶层必须为 JSON 对象")
        task_dir = task_json.parent
        task_id = data.get("id") or task_dir.name
        title = data.get("title")
        prompt = data.get("prompt")
        if not isinstance(task_id, str) or not task_id.strip():
            raise BenchError(f"{task_json} 缺少合法 id")
        if not isinstance(title, str) or not title.strip():
            raise BenchError(f"任务 {task_id} 缺少合法 title")
        if not isinstance(prompt, str) or not prompt.strip():
            raise BenchError(f"任务 {task_id} 缺少合法 prompt")

        workspace_dir = task_dir / "workspace"
        if not workspace_dir.is_dir():
            raise BenchError(f"任务 {task_id} 缺少 workspace/ 目录")

        raw_command = data.get("test_command", ["{python}", "-m", "pytest", "-q", "../hidden"])
        if (
            not isinstance(raw_command, list)
            or not raw_command
            or not all(isinstance(part, str) and part for part in raw_command)
        ):
            raise BenchError(f"任务 {task_id} 的 test_command 必须为非空字符串列表")

        hidden_dir = task_dir / "hidden"
        if not hidden_dir.is_dir():
            hidden_dir = None
        tags = data.get("tags", [])
        if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
            raise BenchError(f"任务 {task_id} 的 tags 必须为字符串列表")

        tasks.append(
            BenchTask(
                task_id=task_id,
                title=title,
                prompt=prompt,
                workspace_dir=workspace_dir,
                hidden_dir=hidden_dir,
                test_command=tuple(raw_command),
                tags=tuple(tags),
            )
        )

    if not tasks:
        raise BenchError(f"任务集目录下未找到任何 */task.json: {root}")
    by_id = {task.task_id: task for task in tasks}
    if len(by_id) != len(tasks):
        raise BenchError("任务集中存在重复的任务 id")

    if task_ids is None:
        return tasks
    wanted = list(task_ids)
    if not wanted:
        raise BenchError("task_ids 不能为空列表")
    missing = [task_id for task_id in wanted if task_id not in by_id]
    if missing:
        raise BenchError(f"未知任务 ID: {', '.join(missing)}")
    return [by_id[task_id] for task_id in wanted]


@dataclass(slots=True)
class TrialRecord:
    """单次试跑的原始记录。"""

    task_id: str
    config: str
    trial: int
    passed: bool
    failure_category: str
    duration_s: float
    tokens_in: int = 0
    tokens_out: int = 0
    model_calls: int = 0
    tool_calls: int = 0
    tool_errors: int = 0
    retries: int = 0
    status: str = ""
    error: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """转换为可序列化字典。"""
        return {
            "task_id": self.task_id,
            "config": self.config,
            "trial": self.trial,
            "passed": self.passed,
            "failure_category": self.failure_category,
            "duration_s": round(self.duration_s, 4),
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
            "tokens_total": self.tokens_in + self.tokens_out,
            "model_calls": self.model_calls,
            "tool_calls": self.tool_calls,
            "tool_errors": self.tool_errors,
            "retries": self.retries,
            "status": self.status,
            "error": self.error,
        }


def _extract_event_metrics(run_dir: Path) -> dict[str, int]:
    """从 events.jsonl 提取 token、模型调用与工具调用统计。"""
    store = EventStore(run_dir)
    if not store.events_path.exists():
        return {
            "tokens_in": 0,
            "tokens_out": 0,
            "model_calls": 0,
            "tool_calls": 0,
            "tool_errors": 0,
        }
    tokens_in = 0
    tokens_out = 0
    model_calls = 0
    tool_calls = 0
    tool_errors = 0
    for event in store.load_events():
        if event.kind == "model/reply":
            model_calls += 1
            tokens_in += int(event.payload.get("tokens_in", 0) or 0)
            tokens_out += int(event.payload.get("tokens_out", 0) or 0)
        elif event.kind == "tool/call":
            tool_calls += 1
        elif event.kind == "tool/result" and not event.payload.get("ok", False):
            tool_errors += 1
    return {
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "model_calls": model_calls,
        "tool_calls": tool_calls,
        "tool_errors": tool_errors,
    }


def summarize_trials(records: Sequence[TrialRecord], *, trials: int) -> dict[str, Any]:
    """把某配置下的多次试跑汇总为 pass@1、pass^k、均值指标与失败分类。"""
    if not records:
        return {
            "trials": trials,
            "total": 0,
            "passed": 0,
            "pass_at_1": 0.0,
            "pass_k": 0.0,
            "avg_tokens_in": 0.0,
            "avg_tokens_out": 0.0,
            "avg_tokens_total": 0.0,
            "avg_duration_s": 0.0,
            "avg_model_calls": 0.0,
            "avg_tool_calls": 0.0,
            "avg_tool_errors": 0.0,
            "avg_retries": 0.0,
            "failure_breakdown": {category: 0 for category in FAILURE_CATEGORIES},
        }

    total = len(records)
    passed = sum(1 for record in records if record.passed)

    by_task: dict[str, list[TrialRecord]] = {}
    for record in records:
        by_task.setdefault(record.task_id, []).append(record)
    solved_tasks = sum(1 for items in by_task.values() if all(item.passed for item in items))
    pass_k = solved_tasks / len(by_task) if by_task else 0.0

    breakdown = {category: 0 for category in FAILURE_CATEGORIES}
    for record in records:
        breakdown[record.failure_category] = breakdown.get(record.failure_category, 0) + 1

    def _avg(values: Sequence[float]) -> float:
        return round(sum(values) / len(values), 4) if values else 0.0

    return {
        "trials": trials,
        "total": total,
        "passed": passed,
        "pass_at_1": round(passed / total, 6),
        "pass_k": round(pass_k, 6),
        "avg_tokens_in": _avg([record.tokens_in for record in records]),
        "avg_tokens_out": _avg([record.tokens_out for record in records]),
        "avg_tokens_total": _avg([record.tokens_in + record.tokens_out for record in records]),
        "avg_duration_s": _avg([record.duration_s for record in records]),
        "avg_model_calls": _avg([record.model_calls for record in records]),
        "avg_tool_calls": _avg([record.tool_calls for record in records]),
        "avg_tool_errors": _avg([record.tool_errors for record in records]),
        "avg_retries": _avg([record.retries for record in records]),
        "failure_breakdown": breakdown,
    }


class BenchRunner:
    """真实模型能力评测执行器：按配置 × 任务 × trials 运行并汇总。"""

    def __init__(
        self,
        *,
        model_factory: Callable[[], ModelProtocol],
        model_label: str,
        tasks: Sequence[BenchTask],
        trials: int = 3,
        configs: Sequence[str] = BENCH_CONFIGS,
        work_root: Path | str | None = None,
        skills_dir: Path | str | None = None,
        knowledge_dir: Path | str | None = None,
        python_executable: str | None = None,
        task_timeout: float = DEFAULT_TASK_TIMEOUT,
    ) -> None:
        if trials < 1:
            raise BenchError("trials 必须 >= 1")
        unknown = [name for name in configs if name not in BENCH_CONFIGS]
        if unknown:
            raise BenchError(f"未知评测配置: {', '.join(unknown)}")
        if not configs:
            raise BenchError("configs 不能为空")
        if not tasks:
            raise BenchError("任务列表不能为空")

        self.model_factory = model_factory
        self.model_label = model_label
        self.tasks = list(tasks)
        self.trials = trials
        self.configs = tuple(configs)
        self.work_root = Path(work_root) if work_root is not None else None
        self.skills_dir = Path(skills_dir) if skills_dir is not None else default_skills_root()
        self.knowledge_dir = (
            Path(knowledge_dir) if knowledge_dir is not None else default_knowledge_root()
        )
        self.python_executable = python_executable
        self.task_timeout = task_timeout

    def _run_hidden_tests(self, task: BenchTask, workspace: Path, hidden: Path | None, trial_root: Path) -> tuple[bool, str]:
        """在试跑工作区执行隐藏测试，返回 (是否通过, 错误摘要)。"""
        if hidden is not None:
            target_hidden = trial_root / "hidden"
            if target_hidden.exists():
                shutil.rmtree(target_hidden)
            shutil.copytree(hidden, target_hidden)
        command = [
            part.replace("{python}", self.python_executable or sys.executable)
            for part in task.test_command
        ]
        try:
            completed = subprocess.run(
                command,
                cwd=workspace,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self.task_timeout,
                shell=False,
            )
        except subprocess.TimeoutExpired:
            return False, "隐藏测试超时"
        except OSError as exc:
            return False, f"隐藏测试启动失败: {exc}"
        if completed.returncode == 0:
            return True, ""
        tail = (completed.stdout + "\n" + completed.stderr).strip().splitlines()[-20:]
        return False, "\n".join(tail)

    def _run_one(
        self,
        task: BenchTask,
        config_name: str,
        trial: int,
        *,
        root: Path,
        skill_loader: SkillLoader,
        knowledge_base: KnowledgeBase,
    ) -> TrialRecord:
        trial_root = root / config_name / task.task_id / f"trial-{trial}"
        workspace = trial_root / "workspace"
        shutil.copytree(task.workspace_dir, workspace)
        runs_root = trial_root / "runs"
        run_id = f"{config_name}-{task.task_id}-{trial}"

        use_skills = config_name in {"skills_only", "full"}
        use_knowledge = config_name in {"knowledge_only", "full"}

        toolbox = ToolBox(
            workspace,
            knowledge_base=knowledge_base if use_knowledge else None,
            python_executable=self.python_executable,
            disabled_tools=frozenset() if use_knowledge else frozenset({"search_docs"}),
        )
        model = self.model_factory()
        runner = PipelineRunner(
            runs_root,
            model,
            toolbox,
            skill_loader=skill_loader,
            config=PipelineConfig(
                max_retries=2,
                max_steps_per_stage=8,
                require_approval=False,
                enable_skills=use_skills,
                enable_knowledge=use_knowledge,
                enable_mcp=config_name == "full",
            ),
        )

        started = time.perf_counter()
        error: str | None = None
        status = ""
        retries = 0
        category = "passed"
        passed = False
        try:
            result = runner.execute(run_id, task.prompt)
            status = result.status
            retries = result.retry_count
            error = result.error
            if status != "PASS":
                category = "pipeline_error"
            else:
                hidden_dir = task.hidden_dir
                if hidden_dir is None:
                    # 未提供 hidden/ 时退回任务目录自身作为隐藏测试来源
                    hidden_dir = None
                tests_passed, test_error = self._run_hidden_tests(task, workspace, hidden_dir, trial_root)
                if tests_passed:
                    passed = True
                    category = "passed"
                else:
                    category = "tests_failed"
                    error = test_error
        except Exception as exc:  # noqa: BLE001 - 单次试跑失败不阻断整体评测
            category = "error"
            error = f"{type(exc).__name__}: {exc}"
        duration = time.perf_counter() - started

        metrics = _extract_event_metrics(runs_root / run_id)
        return TrialRecord(
            task_id=task.task_id,
            config=config_name,
            trial=trial,
            passed=passed,
            failure_category=category,
            duration_s=duration,
            tokens_in=metrics["tokens_in"],
            tokens_out=metrics["tokens_out"],
            model_calls=metrics["model_calls"],
            tool_calls=metrics["tool_calls"],
            tool_errors=metrics["tool_errors"],
            retries=retries,
            status=status,
            error=error,
        )

    def run(self, *, task_ids: Sequence[str] | None = None) -> dict[str, Any]:
        """运行完整评测并返回结构化结果。"""
        selected = list(self.tasks)
        if task_ids is not None:
            wanted = list(task_ids)
            by_id = {task.task_id: task for task in selected}
            missing = [task_id for task_id in wanted if task_id not in by_id]
            if missing:
                raise BenchError(f"未知任务 ID: {', '.join(missing)}")
            selected = [by_id[task_id] for task_id in wanted]

        def _execute(root: Path) -> dict[str, Any]:
            skill_loader = SkillLoader(self.skills_dir)
            knowledge_base = KnowledgeBase(self.knowledge_dir, root / "knowledge.db")
            knowledge_base.index()

            configs: dict[str, dict[str, Any]] = {}
            all_records: dict[str, list[TrialRecord]] = {}
            for config_name in self.configs:
                records: list[TrialRecord] = []
                for task in selected:
                    for trial in range(1, self.trials + 1):
                        records.append(
                            self._run_one(
                                task,
                                config_name,
                                trial,
                                root=root,
                                skill_loader=skill_loader,
                                knowledge_base=knowledge_base,
                            )
                        )
                all_records[config_name] = records
                summary = summarize_trials(records, trials=self.trials)
                summary["tasks"] = [record.to_dict() for record in records]
                configs[config_name] = summary

            reliability = _summarize_reliability(all_records)
            return {
                "model": self.model_label,
                "trials": self.trials,
                "task_count": len(selected),
                "task_ids": [task.task_id for task in selected],
                "configs": configs,
                "reliability": reliability,
            }

        if self.work_root is not None:
            self.work_root.mkdir(parents=True, exist_ok=True)
            return _execute(self.work_root)
        with tempfile.TemporaryDirectory(prefix="strongback-bench-") as tmp_dir:
            return _execute(Path(tmp_dir))


def _summarize_reliability(records_by_config: dict[str, list[TrialRecord]]) -> dict[str, Any]:
    """汇总模型调用次数、工具错误率与失败分类，供可靠性报告使用。"""
    records = [record for items in records_by_config.values() for record in items]
    model_calls = sum(record.model_calls for record in records)
    tool_calls = sum(record.tool_calls for record in records)
    tool_errors = sum(record.tool_errors for record in records)
    pipeline_errors = sum(1 for record in records if record.failure_category == "pipeline_error")
    tests_failed = sum(1 for record in records if record.failure_category == "tests_failed")
    return {
        "runs": len(records),
        "model_calls": model_calls,
        "tool_calls": tool_calls,
        "tool_errors": tool_errors,
        "tool_error_rate": round(tool_errors / tool_calls, 6) if tool_calls else 0.0,
        "pipeline_error_runs": pipeline_errors,
        "tests_failed_runs": tests_failed,
    }


def _format_cost(summary: dict[str, Any], price_in: float | None, price_out: float | None) -> str:
    """按每百万 token 单价估算平均单次试跑成本（单位：美元）。"""
    if price_in is None and price_out is None:
        return "—"
    pin = price_in or 0.0
    pout = price_out or 0.0
    cost = summary["avg_tokens_in"] / 1_000_000 * pin + summary["avg_tokens_out"] / 1_000_000 * pout
    return f"${cost:.4f}"


def render_bench_report(
    result: dict[str, Any],
    *,
    price_in: float | None = None,
    price_out: float | None = None,
) -> str:
    """将评测结果渲染为 Markdown 报告。"""
    generated_at = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    configs = result["configs"]
    reliability = result.get("reliability", {})
    lines: list[str] = [
        "# Strongback 真实模型评测报告",
        "",
        f"- 生成时间：{generated_at}",
        f"- 模型：`{result['model']}`",
        f"- 任务数：{result['task_count']}",
        f"- 每组试跑次数（trials）：{result['trials']}",
        "- 评测方式：真实模型驱动四阶段流水线 + 任务隐藏测试（独立于模型输出）",
        "",
        "## 1. 配置汇总",
        "",
        "| 配置 | pass@1 | pass^k | 通过/总数 | 平均 token (入/出) | 平均耗时 (s) | 平均模型调用 | 平均工具调用 | 工具错误 | 平均重试 | 单次成本 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for config_name, summary in configs.items():
        lines.append(
            f"| {config_name} | {summary['pass_at_1']:.2f} | {summary['pass_k']:.2f} "
            f"| {summary['passed']}/{summary['total']} "
            f"| {summary['avg_tokens_in']:.0f}/{summary['avg_tokens_out']:.0f} "
            f"| {summary['avg_duration_s']:.2f} | {summary['avg_model_calls']:.1f} "
            f"| {summary['avg_tool_calls']:.1f} | {summary['avg_tool_errors']:.1f} "
            f"| {summary['avg_retries']:.1f} "
            f"| {_format_cost(summary, price_in, price_out)} |"
        )

    lines.extend(
        [
            "",
            "## 2. 失败分类",
            "",
            "| 配置 | passed | tests_failed | pipeline_error | timeout | error |",
            "|---|---:|---:|---:|---:|---:|",
        ]
    )
    for config_name, summary in configs.items():
        breakdown = summary["failure_breakdown"]
        lines.append(
            f"| {config_name} | {breakdown.get('passed', 0)} | {breakdown.get('tests_failed', 0)} "
            f"| {breakdown.get('pipeline_error', 0)} | {breakdown.get('timeout', 0)} "
            f"| {breakdown.get('error', 0)} |"
        )

    lines.extend(
        [
            "",
            "## 3. 逐任务明细",
            "",
            "| 配置 | 任务 ID | trial | 通过 | 分类 | 状态 | token(入/出) | 耗时 (s) | 模型调用 | 工具错误 |",
            "|---|---|---:|---|---|---|---:|---:|---:|---:|",
        ]
    )
    for config_name, summary in configs.items():
        for task in summary["tasks"]:
            lines.append(
                f"| {config_name} | {task['task_id']} | {task['trial']} "
                f"| {'PASS' if task['passed'] else 'FAIL'} | {task['failure_category']} "
                f"| {task['status']} | {task['tokens_in']}/{task['tokens_out']} "
                f"| {task['duration_s']:.2f} | {task['model_calls']} | {task['tool_errors']} |"
            )

    lines.extend(
        [
            "",
            "## 4. 运行可靠性",
            "",
            f"- 总试跑数：{reliability.get('runs', 0)}",
            f"- 模型调用总数：{reliability.get('model_calls', 0)}",
            f"- 工具调用总数：{reliability.get('tool_calls', 0)}，失败 {reliability.get('tool_errors', 0)} 次"
            f"（失败率 {reliability.get('tool_error_rate', 0.0):.2%}）",
            f"- 流水线未通过试跑：{reliability.get('pipeline_error_runs', 0)}",
            f"- 隐藏测试未通过试跑：{reliability.get('tests_failed_runs', 0)}",
            "",
            "## 5. 失败案例摘录",
            "",
        ]
    )
    failures = 0
    for config_name, summary in configs.items():
        for task in summary["tasks"]:
            if task["passed"] or not task.get("error"):
                continue
            failures += 1
            if failures > 20:
                break
            snippet = str(task["error"]).replace("\n", " ")[:240]
            lines.append(
                f"- `{config_name}` / `{task['task_id']}` / trial {task['trial']} "
                f"[{task['failure_category']}]：{snippet}"
            )
        if failures > 20:
            break
    if failures == 0:
        lines.append("- 无失败案例。")

    lines.extend(
        [
            "",
            "> 本报告由真实模型评测生成，任务隐藏测试独立于模型输出。"
            "离线契约回归套件请见 `reports/report.md`，两者不可混用。",
            "",
        ]
    )
    return "\n".join(lines)


def write_bench_report(
    result: dict[str, Any],
    output_path: Path | str,
    *,
    price_in: float | None = None,
    price_out: float | None = None,
) -> Path:
    """写出真实模型评测报告并返回路径。"""
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        render_bench_report(result, price_in=price_in, price_out=price_out),
        encoding="utf-8",
        newline="\n",
    )
    return path


def render_reliability_report(result: dict[str, Any]) -> str:
    """渲染独立的模型可靠性报告（``reports/model-reliability.md``）。"""
    generated_at = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    reliability = result.get("reliability", {})
    lines = [
        "# Strongback 模型路径可靠性报告",
        "",
        f"- 生成时间：{generated_at}",
        f"- 模型：`{result['model']}`",
        f"- 试跑总数：{reliability.get('runs', 0)}",
        f"- 任务数：{result['task_count']}，每组 trials：{result['trials']}",
        "",
        "| 指标 | 数值 |",
        "|---|---:|",
        f"| 模型调用总数 | {reliability.get('model_calls', 0)} |",
        f"| 工具调用总数 | {reliability.get('tool_calls', 0)} |",
        f"| 工具调用失败数 | {reliability.get('tool_errors', 0)} |",
        f"| 工具调用失败率 | {reliability.get('tool_error_rate', 0.0):.2%} |",
        f"| 流水线未通过试跑数 | {reliability.get('pipeline_error_runs', 0)} |",
        f"| 隐藏测试未通过试跑数 | {reliability.get('tests_failed_runs', 0)} |",
        "",
        "> 该报告基于 `strongback bench` 的真实模型试跑事件统计；"
        "离线单测覆盖请求构造、响应解析与非法 JSON 自愈边界。",
        "",
    ]
    return "\n".join(lines)


def write_reliability_report(result: dict[str, Any], output_path: Path | str) -> Path:
    """写出模型可靠性报告并返回路径。"""
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_reliability_report(result), encoding="utf-8", newline="\n")
    return path
