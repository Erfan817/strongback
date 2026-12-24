"""EventStore 事件溯源、断点重建、重试重置与审批状态单元测试。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from strongback.store import Event, EventStore, EventStoreError


def test_append_and_monotonic_seq(tmp_path: Path) -> None:
    """验证连续写入 5 条事件时 seq 严格递增且每行均为合法 JSON。"""
    store = EventStore(tmp_path / "run-001")
    kinds = [
        ("run/start", "system", {"issue": "ZeroDivisionError in calc.py"}),
        ("stage/start", "issue_diagnosis", {"skill": "traceback-diagnose"}),
        ("tool/call", "issue_diagnosis", {"tool": "read_file", "path": "calc.py"}),
        ("tool/result", "issue_diagnosis", {"ok": True, "lines": 20}),
        ("stage/end", "issue_diagnosis", {"status": "PASS", "contract": {"hypotheses": ["div by 0"]}}),
    ]

    written = [store.append(k, s, p) for k, s, p in kinds]
    assert [e.seq for e in written] == [1, 2, 3, 4, 5]

    lines = store.events_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 5
    parsed = [json.loads(line) for line in lines]
    assert [item["seq"] for item in parsed] == [1, 2, 3, 4, 5]
    assert all(item["schema_version"] == 1 for item in parsed)


def test_reopen_store_continues_seq_and_rebuilds_state(tmp_path: Path) -> None:
    """模拟阶段 2 中途崩溃后新进程重新加载，验证已完成阶段可幂等跳过且 seq 顺延。"""
    run_dir = tmp_path / "run-crash"
    store1 = EventStore(run_dir)
    store1.append("run/start", "system", {"issue": "pytest fails"})
    store1.append("stage/start", "issue_diagnosis", {})
    store1.append("model/reply", "issue_diagnosis", {"tokens": 120})
    store1.append(
        "stage/end",
        "issue_diagnosis",
        {"status": "PASS", "contract": {"evidence": ["src/app.py"]}},
    )
    store1.append("stage/start", "coding", {})
    # 模拟此处进程被 kill -9，未写入 coding 的 stage/end 与 run/finish

    store2 = EventStore(run_dir)
    state = store2.rebuild_state()

    assert state.status == "RUNNING"
    assert not state.is_terminal
    assert state.is_stage_completed("issue_diagnosis")
    assert not state.is_stage_completed("coding")
    assert state.current_stage == "coding"
    assert state.stage_outputs["issue_diagnosis"] == {"evidence": ["src/app.py"]}
    assert state.total_tokens == 120
    assert state.last_seq == 5

    next_event = store2.append("tool/call", "coding", {"tool": "edit_file"})
    assert next_event.seq == 6


def test_stage_retry_resets_downstream_stages(tmp_path: Path) -> None:
    """验证 Review 打回触发 stage/retry 后，保留诊断完成态并重置 Coding 及下游阶段。"""
    store = EventStore(tmp_path / "run-retry")
    store.append("run/start", "system", {})
    store.append("stage/start", "issue_diagnosis", {})
    store.append("stage/end", "issue_diagnosis", {"status": "PASS", "contract": {"ok": True}})
    store.append("stage/start", "coding", {})
    store.append("stage/end", "coding", {"status": "PASS", "contract": {"files": ["a.py"]}})
    store.append("stage/start", "review", {})
    store.append(
        "stage/retry",
        "review",
        {"to_stage": "coding", "reason": "Missing edge case for empty input"},
    )

    state = store.rebuild_state()
    assert state.retry_count == 1
    assert state.last_retry_reason == "Missing edge case for empty input"
    assert state.is_stage_completed("issue_diagnosis")
    assert not state.is_stage_completed("coding")
    assert not state.is_stage_completed("review")
    assert "coding" not in state.stage_outputs
    assert state.current_stage == "coding"


def test_approval_suspend_and_resolve_state(tmp_path: Path) -> None:
    """验证桌面端人工审批挂起与恢复的状态流转。"""
    store = EventStore(tmp_path / "run-approval")
    store.append("run/start", "system", {})
    store.append("stage/start", "validation", {})
    store.append(
        "approval/requested",
        "validation",
        {"approval_id": "apr-1", "tool": "run_tests", "args": {"cmd": "pytest -q"}},
    )

    waiting_state = store.rebuild_state()
    assert waiting_state.status == "WAITING_APPROVAL"
    assert waiting_state.pending_approval is not None
    assert waiting_state.pending_approval["approval_id"] == "apr-1"
    assert waiting_state.pending_approval["tool"] == "run_tests"

    store.append(
        "approval/resolved",
        "validation",
        {"approval_id": "apr-1", "approved": True},
    )
    resumed_state = store.rebuild_state()
    assert resumed_state.status == "RUNNING"
    assert resumed_state.pending_approval is None


def test_load_events_incremental_after_seq(tmp_path: Path) -> None:
    """验证 SSE 断线重连场景下按 after_seq 增量拉取事件。"""
    store = EventStore(tmp_path / "run-sse")
    store.append("run/start", "system", {})
    store.append("stage/start", "issue_diagnosis", {})
    store.append("tool/call", "issue_diagnosis", {"tool": "list_files"})
    store.append("tool/result", "issue_diagnosis", {"ok": True})

    delta = store.load_events(after_seq=2)
    assert [e.seq for e in delta] == [3, 4]


def test_corrupted_jsonl_or_broken_seq_raises(tmp_path: Path) -> None:
    """验证日志损坏或序列号跳号时抛出 EventStoreError，杜绝静默脏状态。"""
    bad_json_dir = tmp_path / "bad-json"
    bad_json_dir.mkdir()
    (bad_json_dir / "events.jsonl").write_text("{broken json\n", encoding="utf-8")
    with pytest.raises(EventStoreError, match="JSON 解析失败"):
        EventStore(bad_json_dir)

    bad_seq_dir = tmp_path / "bad-seq"
    bad_seq_dir.mkdir()
    bad_line = json.dumps(
        {
            "seq": 2,
            "ts": "2026-12-21T14:50:00+08:00",
            "kind": "run/start",
            "stage": "system",
            "payload": {},
        }
    )
    (bad_seq_dir / "events.jsonl").write_text(bad_line + "\n", encoding="utf-8")
    with pytest.raises(EventStoreError, match="序列号不连续"):
        EventStore(bad_seq_dir)


def test_legacy_events_upgrade_in_memory_without_rewriting(tmp_path: Path) -> None:
    """旧日志仅在内存补齐版本，追加新事件后允许混合版本回放。"""
    legacy = {
        "seq": 1, "ts": "2026-12-21T14:50:00+08:00", "kind": "run/start",
        "stage": "system", "payload": {"issue": "旧运行"},
    }
    path = tmp_path / "events.jsonl"
    original = json.dumps(legacy, ensure_ascii=False) + "\n"
    path.write_text(original, encoding="utf-8")
    store = EventStore(tmp_path)
    assert store.load_events()[0].schema_version == 1
    assert store.load_events()[0].to_dict()["schema_version"] == 1
    assert path.read_text(encoding="utf-8") == original
    assert store.append("run/finish").seq == 2
    assert store.rebuild_state().status == "PASS"
    assert "schema_version" not in json.loads(path.read_text(encoding="utf-8").splitlines()[0])
    assert Event.from_dict(legacy | {"schema_version": 0}).schema_version == 1


@pytest.mark.parametrize("version", [-1, 2, True, "1", None, 1.0])
def test_rejects_unsupported_event_versions(version: object) -> None:
    with pytest.raises(EventStoreError, match="schema_version"):
        Event.from_dict({"schema_version": version})


def test_diagnostic_events_require_explicit_version() -> None:
    with pytest.raises(EventStoreError, match="schema_version"):
        Event.from_dict({"kind": "incident/created"})


def test_invalid_json_never_advances_sequence(tmp_path: Path) -> None:
    store = EventStore(tmp_path)
    with pytest.raises(EventStoreError, match="JSON"):
        store.append("run/start", payload={"value": float("nan")})
    assert store.append("run/start").seq == 1


def test_event_payload_does_not_share_nested_input(tmp_path: Path) -> None:
    store = EventStore(tmp_path)
    payload = {"nested": {"value": "原值"}}
    event = store.append("run/start", payload=payload)
    payload["nested"]["value"] = "新值"
    assert event.payload["nested"]["value"] == "原值"
