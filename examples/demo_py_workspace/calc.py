"""演示工作区：包含一个待排查的除零缺陷的简单计算模块。"""

from __future__ import annotations


def safe_divide(numerator: float, denominator: float) -> float:
    """返回 numerator / denominator；当前实现未处理 denominator 为 0 的情况。"""
    return numerator / denominator


def average(values: list[float]) -> float:
    """返回列表平均值；空列表应返回 0.0。"""
    if not values:
        return 0.0
    total = 0.0
    for value in values:
        total += value
    return safe_divide(total, len(values))


def percent(part: float, whole: float) -> float:
    """返回百分比；whole 为 0 时返回 0.0。"""
    if whole == 0:
        return 0.0
    return safe_divide(part, whole) * 100.0
