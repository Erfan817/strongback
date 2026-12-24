"""配置比较隐藏验收测试。"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "workspace"))

from config_compare import diff_config  # noqa: E402


def test_detects_added_removed_and_changed_keys() -> None:
    assert diff_config({"a": 1, "b": 2}, {"b": 3, "c": 4}) == ["a", "b", "c"]


def test_identical_config_has_no_changes() -> None:
    assert diff_config({"a": 1}, {"a": 1}) == []


def test_inputs_are_not_modified() -> None:
    before = {"a": 1}
    after = {"a": 2}
    diff_config(before, after)
    assert before == {"a": 1}
    assert after == {"a": 2}
