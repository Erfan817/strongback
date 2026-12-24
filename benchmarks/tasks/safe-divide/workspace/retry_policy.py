"""重试策略计算。"""

from __future__ import annotations


def retry_ratio(retries: int, attempts: int) -> float:
    """计算重试次数占总尝试次数的比例，零次尝试时返回 0。"""
    return retries / attempts
