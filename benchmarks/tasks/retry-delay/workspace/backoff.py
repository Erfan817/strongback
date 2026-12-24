"""重试退避时间计算。"""

from __future__ import annotations


def delay_for_attempt(
    attempt: int,
    *,
    base_delay_seconds: float = 1.0,
    max_delay_seconds: float = 8.0,
) -> float:
    """返回指定重试序号的指数退避时间。"""
    if attempt < 0:
        raise ValueError("attempt 不能小于 0")
    return base_delay_seconds * (2**attempt)
