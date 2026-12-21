"""Strongback CLI 入口与子命令路由。"""

from __future__ import annotations

import argparse
from collections.abc import Sequence

from strongback import __version__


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

    for cmd in ("run", "resume", "trace", "replay", "skills", "knowledge", "eval"):
        subparsers.add_parser(cmd, help=f"{cmd} subcommand (Phase 1+ implementation)")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI 主入口函数。"""
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help()
        return 0
    print(f"[strongback] '{args.command}' is scaffolded and ready for Phase 1+ implementation.")
    return 0
