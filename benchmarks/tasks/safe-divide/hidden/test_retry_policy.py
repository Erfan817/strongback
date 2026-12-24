"""重试策略隐藏验收测试。"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "workspace"))

from retry_policy import retry_ratio  # noqa: E402


def test_retry_ratio_normal() -> None:
    assert retry_ratio(2, 5) == 0.4


def test_retry_ratio_zero_attempts() -> None:
    assert retry_ratio(0, 0) == 0.0


def test_retry_ratio_no_retries() -> None:
    assert retry_ratio(0, 3) == 0.0
