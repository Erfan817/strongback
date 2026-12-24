"""配置快照比较。"""

from __future__ import annotations


def diff_config(before: dict[str, object], after: dict[str, object]) -> list[str]:
    """返回发生变化的配置键。"""
    changed: list[str] = []
    for key in before:
        if key not in after or before[key] != after[key]:
            changed.append(key)
    return changed
