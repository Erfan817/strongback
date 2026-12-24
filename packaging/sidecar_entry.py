"""PyInstaller 打包入口：行为等价于 ``python -m strongback``。"""

from __future__ import annotations

import sys

from strongback.cli import main


def configure_stdio() -> None:
    """打包入口统一 UTF-8 管道输出，避免 Windows 本地代码页破坏 JSON。"""
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")


if __name__ == "__main__":
    configure_stdio()
    sys.exit(main())
