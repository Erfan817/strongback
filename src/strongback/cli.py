"""Strongback CLI 入口与子命令路由。"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from strongback import __version__
from strongback.server import run_sidecar_service
from strongback.store import EventStore, EventStoreError


def build_parser() -> argparse.ArgumentParser:
    """构建 Strongback 命令行参数解析器。"""
    parser = argparse.ArgumentParser(
        prog="strongback",
        description="Zero-dependency, event-sourced deterministic Agent Harness.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"strongback {__version__}",
    )
    subparsers = parser.add_subparsers(dest="command")

    # serve: 启动 Python 零依赖 HTTP + SSE Sidecar 服务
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

    for cmd in ("run", "skills", "knowledge", "eval"):
        subparsers.add_parser(cmd, help=f"{cmd} 子命令（Phase 2+ 接入）")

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

    print(f"[strongback] '{args.command}' is scaffolded and ready for Phase 2+ implementation.")
    return 0
