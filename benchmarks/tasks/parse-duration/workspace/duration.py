"""运行时长配置解析。"""

from __future__ import annotations


def parse_duration(value: str | int | float | None) -> float | None:
    """将时长配置转换成秒。"""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str):
        raise ValueError("时长必须是字符串或数字")

    raw = value.strip().lower()
    if not raw:
        return 0.0
    return float(raw)
