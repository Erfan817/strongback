"""Strongback CLI 入口与子命令路由。"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from strongback import __version__
from strongback.knowledge import KnowledgeBase, KnowledgeError
from strongback.model import ModelError, OpenAICompatModel, ScriptedModel
from strongback.pipelines import PipelineConfig, PipelineRunner
from strongback.server import run_sidecar_service
from strongback.skills import SkillError, SkillLoader, default_skills_root
from strongback.store import EventStore, EventStoreError
from strongback.tools import ApprovalGate, ToolBox


def build_parser() -> argparse.ArgumentParser:
    """构建 Strongback 命令行参数解析器。"""
    parser = argparse.ArgumentParser(
        prog="strongback",
        description="Event-sourced deterministic Agent Harness orchestrated by LangGraph.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"strongback {__version__}",
    )
    subparsers = parser.add_subparsers(dest="command")

    # serve: 启动 Python HTTP + SSE Sidecar 服务
    serve_parser = subparsers.add_parser(
        "serve",
        help="启动本地 HTTP REST + SSE Sidecar 服务",
    )
    serve_parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="监听主机地址（默认 127.0.0.1）",
    )
    serve_parser.add_argument(
        "--port",
        type=int,
        default=0,
        help="监听端口（默认 0，由操作系统分配可用端口）",
    )
    serve_parser.add_argument(
        "--parent-pid",
        type=int,
        default=None,
        help="父进程 PID，父进程退出时自动回收 Sidecar",
    )
    serve_parser.add_argument(
        "--runs-dir",
        default="runs",
        help="运行事件日志根目录（默认 runs）",
    )
    serve_parser.add_argument(
        "--auto-run",
        action="store_true",
        help="创建 Run 后自动在后台执行四阶段流水线（配合 STRONGBACK_SCRIPT 离线剧本）",
    )
    serve_parser.add_argument(
        "--mcp-config",
        default=None,
        help="MCP Server 配置文件路径（mcp_servers.json）",
    )
    serve_parser.add_argument(
        "--skills-dir",
        default=None,
        help="Skills 根目录（默认自动定位）",
    )
    serve_parser.add_argument(
        "--knowledge-dir",
        default=None,
        help="知识库目录（默认自动定位）",
    )
    serve_parser.add_argument(
        "--knowledge-db",
        default=None,
        help="知识库 SQLite 索引路径（默认位于知识库目录下）",
    )

    # trace: 查看事件时间线
    trace_parser = subparsers.add_parser(
        "trace",
        help="查看指定 Run 的事件时间线",
    )
    trace_parser.add_argument("--run-id", required=True, help="目标任务 ID")
    trace_parser.add_argument("--runs-dir", default="runs", help="运行日志根目录")
    trace_parser.add_argument("--verbose", action="store_true", help="输出完整事件载荷")
    trace_parser.add_argument("--json", dest="as_json", action="store_true", help="以 JSON 格式输出")

    # replay: 零模型调用离线重放
    replay_parser = subparsers.add_parser(
        "replay",
        help="离线重放指定 Run 的完整事件与重建状态（0 模型调用）",
    )
    replay_parser.add_argument("--run-id", required=True, help="目标任务 ID")
    replay_parser.add_argument("--runs-dir", default="runs", help="运行日志根目录")
    replay_parser.add_argument("--json", dest="as_json", action="store_true", help="以 JSON 格式输出")

    # resume: 从 events.jsonl 重建并校验断点续跑状态
    resume_parser = subparsers.add_parser(
        "resume",
        help="从 events.jsonl 重建运行状态以便续跑",
    )
    resume_parser.add_argument("--run-id", required=True, help="目标任务 ID")
    resume_parser.add_argument("--runs-dir", default="runs", help="运行日志根目录")
    resume_parser.add_argument("--allow-shell", action="store_true", help="允许执行测试命令")
    resume_parser.add_argument("--json", dest="as_json", action="store_true", help="以 JSON 格式输出")

    # skills: 查看两段式 Skills Catalog / 指定阶段注入内容 / 单个 Skill 正文
    skills_parser = subparsers.add_parser(
        "skills",
        help="查看 Skills Catalog、指定阶段命中正文或单个 Skill 详情",
    )
    skills_parser.add_argument(
        "--skills-dir",
        default=None,
        help="Skills 根目录（默认自动定位仓库 skills/）",
    )
    skills_parser.add_argument("--stage", default=None, help="渲染指定阶段的 System Prompt 注入内容")
    skills_parser.add_argument("--name", default=None, help="查看指定 Skill 的完整正文")
    skills_parser.add_argument("--json", dest="as_json", action="store_true", help="以 JSON 格式输出")

    # knowledge: 构建 FTS5 索引或执行 BM25 检索
    knowledge_parser = subparsers.add_parser(
        "knowledge",
        help="构建 SQLite FTS5 知识库索引或执行 BM25 检索",
    )
    knowledge_parser.add_argument(
        "--knowledge-dir",
        default=None,
        help="知识库目录（默认自动定位仓库 knowledge/）",
    )
    knowledge_parser.add_argument("--db", default=None, help="SQLite 索引文件路径")
    knowledge_parser.add_argument("--rebuild", action="store_true", help="重建 FTS5 索引并输出统计")
    knowledge_parser.add_argument("--query", "-q", default=None, help="检索查询语句")
    knowledge_parser.add_argument("--k", type=int, default=3, help="返回 Top-k 条命中（默认 3）")
    knowledge_parser.add_argument("--json", dest="as_json", action="store_true", help="以 JSON 格式输出")

    # run: 执行四阶段排障流水线（离线 --script 剧本或环境变量配置的真实模型）
    run_parser = subparsers.add_parser(
        "run",
        help="在指定工作区执行四阶段排障流水线",
    )
    run_parser.add_argument("--task", required=True, help="排障任务描述")
    run_parser.add_argument("--workspace", required=True, help="待排障工作区目录")
    run_parser.add_argument("--run-id", default=None, help="Run ID（默认自动生成）")
    run_parser.add_argument("--runs-dir", default="runs", help="运行日志根目录")
    run_parser.add_argument(
        "--script",
        default=None,
        help="离线剧本 JSON 文件（ScriptedModel 预设回复列表）",
    )
    run_parser.add_argument("--max-retries", type=int, default=2, help="最大回退重试次数（默认 2）")
    run_parser.add_argument("--max-steps", type=int, default=8, help="单阶段最大步数（默认 8）")
    run_parser.add_argument(
        "--auto-approve",
        action="store_true",
        help="跳过交互式审批（仅用于离线演示/自动化）",
    )
    run_parser.add_argument("--json", dest="as_json", action="store_true", help="以 JSON 格式输出")

    investigate_parser = subparsers.add_parser("investigate", help="按显式计划运行本地文件只读调查")
    investigate_parser.add_argument("--workspace", required=True, help="登记文件所在的工作区")
    investigate_parser.add_argument("--plan", required=True, help="工作区内的 InvestigationPlan JSON 路径")
    investigate_parser.add_argument("--sources", required=True, help="工作区内的连接器登记 JSON 路径")
    investigate_parser.add_argument("--allow-remote-http", action="store_true", help="允许查询已核对登记的 Loki 和 Nacos HTTPS 服务")
    investigate_parser.add_argument("--script", required=True, help="工作区内的 ScriptedModel JSON 回复列表路径")
    investigate_parser.add_argument("--run-id", required=True, help="运行 ID")
    investigate_parser.add_argument("--runs-dir", default="runs", help="运行日志根目录")
    investigate_parser.add_argument("--replay", action="store_true", help="只读重建，不读取数据源和模型剧本")
    investigate_parser.add_argument("--json", dest="as_json", action="store_true", help="输出完整调查投影")

    eval_parser = subparsers.add_parser(
        "eval",
        help="运行 baseline / skills_only / full 三组对照评测并生成报告",
    )
    eval_parser.add_argument(
        "--report",
        default="reports/report.md",
        help="Markdown 报告输出路径（默认 reports/report.md）",
    )
    eval_parser.add_argument(
        "--work-dir",
        default=None,
        help="评测临时工作目录（默认使用系统临时目录并在结束后清理）",
    )
    eval_parser.add_argument(
        "--task-ids",
        default=None,
        help="仅运行指定任务 ID（逗号分隔）",
    )
    eval_parser.add_argument(
        "--skills-dir",
        default=None,
        help="Skills 根目录（默认自动定位仓库 skills/）",
    )
    eval_parser.add_argument(
        "--knowledge-dir",
        default=None,
        help="知识库目录（默认自动定位仓库 knowledge/）",
    )
    eval_parser.add_argument("--json", dest="as_json", action="store_true", help="以 JSON 格式输出汇总")

    bench_parser = subparsers.add_parser(
        "bench",
        help="使用真实模型运行能力评测（独立于离线契约回归套件，不参与 CI 门禁）",
    )
    bench_parser.add_argument(
        "--model",
        default=None,
        help="模型名称（默认读取 STRONGBACK_MODEL，否则 gpt-4o-mini）",
    )
    bench_parser.add_argument("--base-url", default=None, help="OpenAI 兼容接口 Base URL")
    bench_parser.add_argument("--api-key", default=None, help="API Key（默认读取 OPENAI_API_KEY）")
    bench_parser.add_argument(
        "--tasks-dir",
        default="benchmarks/tasks",
        help="评测任务集目录（默认 benchmarks/tasks）",
    )
    bench_parser.add_argument("--task-ids", default=None, help="仅运行指定任务 ID（逗号分隔）")
    bench_parser.add_argument("--trials", type=int, default=3, help="每组配置的试跑次数（默认 3）")
    bench_parser.add_argument(
        "--configs",
        default=",".join(("baseline", "skills_only", "knowledge_only", "full")),
        help="逗号分隔的配置列表（默认四组消融配置）",
    )
    bench_parser.add_argument(
        "--report",
        default="reports/bench.md",
        help="真实模型评测报告输出路径（默认 reports/bench.md）",
    )
    bench_parser.add_argument(
        "--reliability-report",
        default=None,
        help="模型可靠性报告输出路径（默认与 --report 同目录的 model-reliability.md）",
    )
    bench_parser.add_argument("--work-dir", default=None, help="评测工作目录（默认系统临时目录）")
    bench_parser.add_argument("--timeout", type=float, default=300.0, help="单任务隐藏测试超时秒数")
    bench_parser.add_argument("--price-in", type=float, default=None, help="输入 token 单价（美元/百万）")
    bench_parser.add_argument("--price-out", type=float, default=None, help="输出 token 单价（美元/百万）")
    bench_parser.add_argument("--skills-dir", default=None, help="Skills 根目录")
    bench_parser.add_argument("--knowledge-dir", default=None, help="知识库目录")
    bench_parser.add_argument("--json", dest="as_json", action="store_true", help="以 JSON 格式输出汇总")

    return parser


def _handle_trace(run_id: str, runs_dir: str, *, verbose: bool, as_json: bool) -> int:
    store = EventStore(Path(runs_dir) / run_id, run_id=run_id)
    if not store.events_path.exists():
        print(f"[ERROR] 未找到任务日志: {store.events_path}", file=sys.stderr)
        return 1
    try:
        events = store.load_events()
    except EventStoreError as exc:
        print(f"[ERROR] 事件日志校验失败: {exc}", file=sys.stderr)
        return 1

    if as_json:
        print(json.dumps([e.to_dict() for e in events], ensure_ascii=False, indent=2))
        return 0

    for ev in events:
        line = f"#{ev.seq:02d} [{ev.ts}] {ev.kind} ({ev.stage})"
        if verbose:
            line = f"{line} {json.dumps(ev.payload, ensure_ascii=False)}"
        print(line)
    return 0


def _handle_replay(run_id: str, runs_dir: str, *, as_json: bool) -> int:
    store = EventStore(Path(runs_dir) / run_id, run_id=run_id)
    if not store.events_path.exists():
        print(f"[ERROR] 未找到任务日志: {store.events_path}", file=sys.stderr)
        return 1
    try:
        events = store.load_events()
        state = store.rebuild_state()
    except EventStoreError as exc:
        print(f"[ERROR] 离线回放失败: {exc}", file=sys.stderr)
        return 1

    payload = {
        "run_id": run_id,
        "offline_replay": True,
        "model_calls": 0,
        "events": [e.to_dict() for e in events],
        "state": {
            "status": state.status,
            "current_stage": state.current_stage,
            "completed_stages": list(state.completed_stages),
            "retry_count": state.retry_count,
            "last_seq": state.last_seq,
            "total_tokens": state.total_tokens,
        },
    }
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    print(f"OFFLINE REPLAY · 0 API CALLS · run_id={run_id} · status={state.status}")
    for ev in events:
        print(f"#{ev.seq:02d} {ev.kind} ({ev.stage})")
    return 0


def _handle_resume(run_id: str, runs_dir: str, *, as_json: bool) -> int:
    store = EventStore(Path(runs_dir) / run_id, run_id=run_id)
    if not store.events_path.exists():
        print(f"[ERROR] 未找到任务日志: {store.events_path}", file=sys.stderr)
        return 1
    try:
        state = store.rebuild_state()
    except EventStoreError as exc:
        print(f"[ERROR] 状态重建失败: {exc}", file=sys.stderr)
        return 1

    if state.is_terminal:
        print(f"[INFO] 任务 {run_id} 已处于终态 ({state.status})，无需续跑。")
        return 0

    if state.status == "RUNNING" and state.current_stage is not None:
        store.append(
            "stage/retry",
            stage=state.current_stage,
            payload={"to_stage": state.current_stage, "reason": "cli_resume"},
        )
        state = store.rebuild_state()

    summary = {
        "run_id": run_id,
        "status": state.status,
        "current_stage": state.current_stage,
        "completed_stages": list(state.completed_stages),
        "last_seq": state.last_seq,
    }
    if as_json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print(
            f"[strongback] resume ready: run_id={run_id} status={state.status} "
            f"current_stage={state.current_stage} completed={state.completed_stages}"
        )
    return 0


def _handle_skills(
    skills_dir: str | None,
    *,
    stage: str | None,
    name: str | None,
    as_json: bool,
) -> int:
    loader = SkillLoader(Path(skills_dir) if skills_dir else default_skills_root())
    try:
        if name is not None:
            skill = loader.get(name)
            if skill is None:
                print(f"[ERROR] 未找到 Skill: {name}", file=sys.stderr)
                return 1
            payload = {
                "name": skill.name,
                "description": skill.description,
                "stages": list(skill.stages),
                "body": skill.body,
                "path": str(skill.path),
            }
            if as_json:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                print(f"# {skill.name} [{', '.join(skill.stages)}]\n{skill.body}")
            return 0

        if stage is not None:
            system_prompt = loader.build_stage_system_prompt(stage)
            matched = [s.name for s in loader.load_for_stage(stage)]
            if as_json:
                print(
                    json.dumps(
                        {
                            "stage": stage,
                            "matched": matched,
                            "system_prompt": system_prompt,
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                )
            else:
                print(system_prompt)
            return 0

        catalog = loader.catalog()
    except SkillError as exc:
        print(f"[ERROR] Skills 加载失败: {exc}", file=sys.stderr)
        return 1

    if as_json:
        print(json.dumps({"skills": catalog}, ensure_ascii=False, indent=2))
        return 0
    print(loader.render_catalog())
    return 0


def _handle_knowledge(
    knowledge_dir: str | None,
    db_path: str | None,
    *,
    rebuild: bool,
    query: str | None,
    k: int,
    as_json: bool,
) -> int:
    kb = KnowledgeBase(knowledge_dir, db_path)
    try:
        if rebuild:
            stats = kb.index()
            if as_json:
                print(json.dumps(stats, ensure_ascii=False, indent=2))
            else:
                print(
                    f"[strongback] knowledge indexed: documents={stats['documents']} "
                    f"chunks={stats['chunks']} db={stats['db_path']}"
                )
            if query is None:
                return 0

        if query is not None:
            hits = kb.search(query, k=k)
            if as_json:
                print(
                    json.dumps(
                        {"query": query, "hits": [hit.to_dict() for hit in hits]},
                        ensure_ascii=False,
                        indent=2,
                    )
                )
            else:
                print(kb.format_hits(hits))
            return 0
    except KnowledgeError as exc:
        print(f"[ERROR] 知识库操作失败: {exc}", file=sys.stderr)
        return 1

    stats = kb.stats()
    if as_json:
        print(json.dumps(stats, ensure_ascii=False, indent=2))
    else:
        print(
            f"[strongback] knowledge dir={kb.knowledge_dir} documents={stats['documents']} "
            f"indexed={stats['indexed']} db={stats['db_path']}"
        )
    return 0


def _load_run_model(script_path: str | None) -> Any:
    """加载 run 子命令使用的模型：离线剧本优先，否则使用 OpenAI 兼容端点。"""
    if script_path is not None:
        script_file = Path(script_path)
        if not script_file.is_file():
            raise ModelError(f"未找到离线剧本文件: {script_file}")
        try:
            data = json.loads(script_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ModelError(f"离线剧本解析失败: {exc}") from exc
        if not isinstance(data, list):
            raise ModelError("离线剧本顶层必须为 JSON 数组（每项是一条模型回复）")
        return ScriptedModel(data)
    return OpenAICompatModel()


def _make_console_gate(auto_approve: bool) -> ApprovalGate:
    """构造 CLI 审批通道：--auto-approve 直接放行，否则在终端交互询问。"""

    def gate(stage: str, tool: str, args: dict[str, Any]) -> bool:
        if auto_approve:
            return True
        print(f"\n[审批] 阶段 {stage} 请求执行高危工具 {tool}")
        print(f"       参数: {json.dumps(args, ensure_ascii=False)}")
        try:
            answer = input("是否允许执行？[y/N] ").strip().lower()
        except EOFError:
            return False
        return answer in {"y", "yes"}

    return gate


def _handle_run(args: argparse.Namespace) -> int:
    run_id = args.run_id or f"run_{int(time.time() * 1000)}"
    try:
        model = _load_run_model(args.script)
    except ModelError as exc:
        print(f"[ERROR] 模型初始化失败: {exc}", file=sys.stderr)
        return 1

    try:
        toolbox = ToolBox(args.workspace, require_approval=True)
    except Exception as exc:  # noqa: BLE001 - CLI 边界统一转错误提示
        print(f"[ERROR] 工作区初始化失败: {exc}", file=sys.stderr)
        return 1

    runner = PipelineRunner(
        args.runs_dir,
        model,
        toolbox,
        config=PipelineConfig(
            max_retries=args.max_retries,
            max_steps_per_stage=args.max_steps,
            require_approval=True,
        ),
    )
    result = runner.execute(run_id, args.task, approval_gate=_make_console_gate(args.auto_approve))

    payload = {
        "run_id": result.run_id,
        "status": result.status,
        "completed_stages": result.completed_stages,
        "retry_count": result.retry_count,
        "error": result.error,
    }
    if args.as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(
            f"[strongback] run_id={result.run_id} status={result.status} "
            f"completed={result.completed_stages} retries={result.retry_count}"
        )
        if result.error:
            print(f"[strongback] error: {result.error}", file=sys.stderr)
    return 0 if result.status == "PASS" else 1


def _handle_eval(args: argparse.Namespace) -> int:
    """运行分层评测、写出 Markdown 报告，并按门禁结论返回退出码。"""
    from strongback.eval import Evaluator, write_report

    task_ids: list[str] | None = None
    if args.task_ids:
        task_ids = [item.strip() for item in args.task_ids.split(",") if item.strip()]

    evaluator = Evaluator(
        work_root=args.work_dir,
        skills_dir=args.skills_dir,
        knowledge_dir=args.knowledge_dir,
    )
    try:
        result = evaluator.run_benchmark(task_ids=task_ids)
    except (ValueError, OSError) as exc:
        print(f"[ERROR] 评测执行失败: {exc}", file=sys.stderr)
        return 1

    report_path = write_report(result, args.report)
    gate = result["gate"]
    if args.as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        for config_name, item in result["configs"].items():
            dims = item["dimensions"]
            print(
                f"[strongback] eval {config_name}: pass@1={item['pass_at_1']:.2f} "
                f"avg={item['avg_score']:.2f} "
                f"contract={dims['contract_compliance']:.2f} "
                f"process={dims['process_compliance']:.2f} "
                f"knowledge={dims['knowledge_provenance']:.2f} "
                f"validation={dims['validation_result']:.2f}"
            )
        print(
            f"[strongback] eval gate: {'PASS' if gate['passed'] else 'FAIL'} "
            f"(full={gate['full_pass_at_1']:.2f}, baseline={gate['baseline_pass_at_1']:.2f}, "
            f"delta={gate['delta']:.2f}) report={report_path}"
        )
    return 0 if gate["passed"] else 1


def _handle_bench(args: argparse.Namespace) -> int:
    """运行真实模型能力评测并写出评测报告与可靠性报告。"""
    from strongback.bench import (
        BenchError,
        BenchRunner,
        load_bench_tasks,
        write_bench_report,
        write_reliability_report,
    )

    task_ids: list[str] | None = None
    if args.task_ids:
        task_ids = [item.strip() for item in args.task_ids.split(",") if item.strip()]
    configs = [item.strip() for item in args.configs.split(",") if item.strip()]

    try:
        tasks = load_bench_tasks(args.tasks_dir, task_ids=task_ids)
    except (BenchError, OSError, json.JSONDecodeError) as exc:
        print(f"[ERROR] 加载评测任务集失败: {exc}", file=sys.stderr)
        return 1

    model_label = args.model or os.environ.get("STRONGBACK_MODEL") or "gpt-4o-mini"

    def _factory() -> OpenAICompatModel:
        return OpenAICompatModel(
            base_url=args.base_url,
            api_key=args.api_key,
            model=model_label,
        )

    try:
        runner = BenchRunner(
            model_factory=_factory,
            model_label=model_label,
            tasks=tasks,
            trials=args.trials,
            configs=configs,
            work_root=args.work_dir,
            skills_dir=args.skills_dir,
            knowledge_dir=args.knowledge_dir,
            task_timeout=args.timeout,
        )
        result = runner.run()
    except (BenchError, ModelError, OSError) as exc:
        print(f"[ERROR] 真实模型评测失败: {exc}", file=sys.stderr)
        return 1

    report_path = write_bench_report(
        result,
        args.report,
        price_in=args.price_in,
        price_out=args.price_out,
    )
    reliability_path = args.reliability_report
    if reliability_path is None:
        reliability_path = str(Path(args.report).with_name("model-reliability.md"))
    write_reliability_report(result, reliability_path)

    if args.as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        for config_name, summary in result["configs"].items():
            print(
                f"[strongback] bench {config_name}: pass@1={summary['pass_at_1']:.2f} "
                f"pass^k={summary['pass_k']:.2f} "
                f"tokens={summary['avg_tokens_total']:.0f} "
                f"duration={summary['avg_duration_s']:.2f}s "
                f"tool_errors={summary['avg_tool_errors']:.1f}"
            )
        print(
            f"[strongback] bench model={model_label} tasks={result['task_count']} "
            f"trials={result['trials']} report={report_path} reliability={reliability_path}"
        )
    return 0


def _handle_investigate(args: argparse.Namespace) -> int:
    """运行本地显式计划，命令默认不连接模型外网、不执行任何修复。"""
    from strongback.investigation import InvestigationPlan, InvestigationRunner
    from strongback.local_connectors import LocalConnectorConfig, build_local_connectors
    from strongback.pipelines import load_scripted_model_from_file
    from strongback.tools import SandboxError, Workspace

    if not args.run_id or any(character not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-" for character in args.run_id):
        print("[ERROR] run-id 仅允许英文字母、数字、下划线和连字符", file=sys.stderr)
        return 1
    try:
        store = EventStore(Path(args.runs_dir) / args.run_id)
        if args.replay:
            if not store.events_path.exists():
                raise ValueError("未找到可回放的调查日志")
            state = store.rebuild_diagnostic_state()
        else:
            workspace = Workspace(args.workspace)
            plan = InvestigationPlan.model_validate_json(workspace.resolve_safe(args.plan).read_text(encoding="utf-8"))
            sources = LocalConnectorConfig.model_validate_json(workspace.resolve_safe(args.sources).read_text(encoding="utf-8"))
            model = load_scripted_model_from_file(workspace.resolve_safe(args.script))
            if (sources.loki or sources.nacos) and not args.allow_remote_http:
                print("[ERROR] 请核对登记的 Loki / Nacos 地址后显式传入 --allow-remote-http", file=sys.stderr)
                return 1
            connectors = build_local_connectors(workspace, sources)
            state = InvestigationRunner(store, model, connectors).execute(plan)
        payload = {
            "run_id": args.run_id, "status": store.rebuild_state().status,
            "offline_replay": args.replay,
            "observations": {key: item.to_dict() for key, item in state.observations.items()},
            "incident": state.incident.to_dict() if state.incident else None,
            "evidence": {key: item.to_dict() for key, item in state.evidence.items()},
            "timeline": [item.to_dict() for item in state.timeline],
            "hypotheses": {key: item.to_dict() for key, item in state.hypotheses.items()},
            "diagnosis": state.diagnosis.to_dict() if state.diagnosis else None,
            "remediation": state.remediation.to_dict() if state.remediation else None,
            "validation": state.validation_result.to_dict() if state.validation_result else None,
        }
        if args.as_json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(f"只读调查 {args.run_id} 状态 {payload['status']}，证据 {len(state.evidence)} 条")
            if state.validation_result:
                print(state.validation_result.summary)
        return 0 if payload["status"] == "PASS" else 1
    except (OSError, ValueError, SandboxError, EventStoreError, ModelError):
        print("[ERROR] 本地调查失败，请检查计划、登记路径、剧本和事件契约", file=sys.stderr)
        return 1


def main(argv: Sequence[str] | None = None) -> int:
    """CLI 主入口函数。"""
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help()
        return 0

    if args.command == "serve":
        return run_sidecar_service(
            host=args.host,
            port=args.port,
            parent_pid=args.parent_pid,
            runs_root=args.runs_dir,
            auto_run=args.auto_run,
            mcp_servers_path=args.mcp_config,
            skills_root=args.skills_dir,
            knowledge_dir=args.knowledge_dir,
            knowledge_db=args.knowledge_db,
        )
    if args.command == "trace":
        return _handle_trace(
            args.run_id,
            args.runs_dir,
            verbose=args.verbose,
            as_json=args.as_json,
        )
    if args.command == "replay":
        return _handle_replay(args.run_id, args.runs_dir, as_json=args.as_json)
    if args.command == "resume":
        return _handle_resume(args.run_id, args.runs_dir, as_json=args.as_json)
    if args.command == "skills":
        return _handle_skills(
            args.skills_dir,
            stage=args.stage,
            name=args.name,
            as_json=args.as_json,
        )
    if args.command == "knowledge":
        return _handle_knowledge(
            args.knowledge_dir,
            args.db,
            rebuild=args.rebuild,
            query=args.query,
            k=args.k,
            as_json=args.as_json,
        )
    if args.command == "run":
        return _handle_run(args)
    if args.command == "investigate":
        return _handle_investigate(args)
    if args.command == "eval":
        return _handle_eval(args)
    if args.command == "bench":
        return _handle_bench(args)

    print(f"[strongback] '{args.command}' is scaffolded and ready for Phase 3+ implementation.")
    return 0
