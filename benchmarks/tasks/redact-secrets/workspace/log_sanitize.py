"""日志字段脱敏。"""

from __future__ import annotations

import re

_SECRET_PATTERN = re.compile(r"\b(password|token)=(\S+)")


def redact_secrets(line: str) -> str:
    """替换日志中的敏感字段值。"""
    return _SECRET_PATTERN.sub(r"\1=[REDACTED]", line)
