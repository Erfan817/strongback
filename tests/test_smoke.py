"""Phase 0 基础冒烟测试。"""

from __future__ import annotations

from strongback import __version__
from strongback.cli import main


def test_version_and_cli_help() -> None:
    assert __version__ == "0.1.0"
    assert main([]) == 0
