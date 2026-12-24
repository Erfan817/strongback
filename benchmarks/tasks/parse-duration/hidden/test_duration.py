"""时长解析隐藏验收测试。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "workspace"))

from duration import parse_duration  # noqa: E402


def test_numeric_seconds() -> None:
    assert parse_duration("2.5") == 2.5
    assert parse_duration(3) == 3.0


def test_unit_suffixes() -> None:
    assert parse_duration("250ms") == 0.25
    assert parse_duration("3s") == 3.0
    assert parse_duration("2m") == 120.0


def test_empty_and_none() -> None:
    assert parse_duration("") is None
    assert parse_duration(None) is None


def test_invalid_value_raises() -> None:
    with pytest.raises(ValueError):
        parse_duration("soon")
