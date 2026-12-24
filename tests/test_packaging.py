"""打包入口输出编码的离线回归，不调用 PyInstaller 或真实服务。"""

from __future__ import annotations

import importlib.util
import io
from pathlib import Path

import pytest


def test_packaged_entry_forces_utf8_without_changing_plain_streams(monkeypatch: pytest.MonkeyPatch) -> None:
    path = Path(__file__).resolve().parents[1] / "packaging" / "sidecar_entry.py"
    spec = importlib.util.spec_from_file_location("strongback_packaged_entry", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    stdout = io.TextIOWrapper(io.BytesIO(), encoding="ascii")
    stderr = io.TextIOWrapper(io.BytesIO(), encoding="ascii")
    monkeypatch.setattr(module.sys, "stdout", stdout)
    monkeypatch.setattr(module.sys, "stderr", stderr)
    module.configure_stdio()
    assert stdout.encoding == stderr.encoding == "utf-8"
    assert stdout.errors == "backslashreplace"
    plain = io.StringIO()
    monkeypatch.setattr(module.sys, "stdout", plain)
    monkeypatch.setattr(module.sys, "stderr", None)
    module.configure_stdio()
    assert module.sys.stdout is plain
