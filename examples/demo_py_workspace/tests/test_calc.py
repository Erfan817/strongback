"""演示工作区测试：其中 test_safe_divide_by_zero_returns_zero 因 calc.py 未处理除零而失败。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from calc import average, percent, safe_divide  # noqa: E402


def test_safe_divide_normal() -> None:
    assert safe_divide(10, 2) == 5


def test_safe_divide_by_zero_returns_zero() -> None:
    assert safe_divide(10, 0) == 0.0


def test_average() -> None:
    assert average([2, 4, 6]) == 4
    assert average([]) == 0.0


def test_percent() -> None:
    assert percent(1, 4) == pytest.approx(25.0)
    assert percent(1, 0) == 0.0
