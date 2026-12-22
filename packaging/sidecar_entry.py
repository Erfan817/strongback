"""PyInstaller 打包入口：行为等价于 ``python -m strongback``。"""

from __future__ import annotations

import sys

from strongback.cli import main


if __name__ == "__main__":
    sys.exit(main())
