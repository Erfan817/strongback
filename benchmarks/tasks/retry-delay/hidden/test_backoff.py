"""重试退避隐藏验收测试。"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "workspace"))

from backoff import delay_for_attempt  # noqa: E402


def test_first_attempt_uses_base_delay() -> None:
    assert delay_for_attempt(0) == 1.0


def test_exponential_delay_is_capped() -> None:
    assert delay_for_attempt(5, base_delay_seconds=1, max_delay_seconds=8) == 8


def test_custom_cap() -> None:
    assert delay_for_attempt(4, base_delay_seconds=0.5, max_delay_seconds=3) == 3
