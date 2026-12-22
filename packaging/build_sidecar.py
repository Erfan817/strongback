"""构建 Windows Sidecar 单文件可执行程序（PyInstaller --onefile）。"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path


def main() -> int:
    repo_root = Path(__file__).resolve().parents[1]
    entry = repo_root / "packaging" / "sidecar_entry.py"
    build_root = repo_root / "desktop" / "build"
    dist_path = build_root / "sidecar"
    work_path = build_root / "pyinstaller"
    spec_path = build_root / "pyinstaller"
    src_path = repo_root / "src"

    command = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onefile",
        "--console",
        "--name",
        "strongback-sidecar",
        "--paths",
        str(src_path),
        "--collect-submodules",
        "strongback",
        "--collect-all",
        "langgraph",
        "--collect-all",
        "langchain_core",
        "--copy-metadata",
        "langgraph",
        "--copy-metadata",
        "langchain-core",
        "--distpath",
        str(dist_path),
        "--workpath",
        str(work_path),
        "--specpath",
        str(spec_path),
        str(entry),
    ]
    print("[strongback] 构建 Sidecar:", " ".join(command))
    completed = subprocess.run(command, cwd=str(repo_root), check=False)
    if completed.returncode != 0:
        print(f"[strongback] Sidecar 构建失败，退出码 {completed.returncode}", file=sys.stderr)
        return completed.returncode

    exe_name = "strongback-sidecar.exe" if sys.platform == "win32" else "strongback-sidecar"
    exe_path = dist_path / exe_name
    if not exe_path.is_file():
        print(f"[strongback] 未找到 Sidecar 产物: {exe_path}", file=sys.stderr)
        return 1
    print(f"[strongback] Sidecar 构建完成: {exe_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
