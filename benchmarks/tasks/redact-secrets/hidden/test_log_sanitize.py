"""日志脱敏隐藏验收测试。"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "workspace"))

from log_sanitize import redact_secrets  # noqa: E402


def test_redacts_secret_values() -> None:
    assert redact_secrets("password=hunter2 token=abc") == (
        "password=[REDACTED] token=[REDACTED]"
    )


def test_field_names_are_case_insensitive_and_allow_spaces() -> None:
    assert redact_secrets("API_KEY = xyz Password = q") == (
        "API_KEY = [REDACTED] Password = [REDACTED]"
    )


def test_preserves_non_secret_fields() -> None:
    assert redact_secrets("service=orders status=500") == "service=orders status=500"
