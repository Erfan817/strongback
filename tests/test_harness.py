"""harness.py 单元测试（覆盖 Loop、工具自愈、Context Budget、阶段隔离、resume 与 replay）。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from strongback.harness import AgentHarness, HarnessConfig, truncate_tool_output
from strongback.model import ScriptedModel
from strongback.store import EventStore


def test_truncate_tool_output_bounds() -> None:
    """验证超长工具输出按头尾各 1500 字符截断并保留提示。"""
    raw = "A" * 3000 + "MIDDLE" + "Z" * 3000
    bounded = truncate_tool_output(raw, limit=4000, keep_chars=1500)
    assert len(bounded) < len(raw)
    assert bounded.startswith("A" * 1500)
    assert bounded.endswith("Z" * 1500)
    assert "已截断" in bounded


def test_run_stage_self_heals_invalid_json_and_contract() -> None:
    """验证模型输出非法 JSON 与不合规契约时可自动自愈并写入完整事件链。"""
    model = ScriptedModel(
        [
            "这不是 JSON",
            '{"hypotheses": []}',
            '{"hypotheses": ["断言失败"], "evidence": ["tests/test_calc.py:12"], "next_action": "修复除零"}',
        ]
    )

    def validator(contract: dict[str, Any]) -> tuple[bool, str]:
        if not contract.get("hypotheses") or not contract.get("evidence") or not contract.get("next_action"):
            return False, "缺少 hypotheses / evidence / next_action"
        return True, ""

    import tempfile

    with tempfile.TemporaryDirectory() as tmpdir:
        harness = AgentHarness(Path(tmpdir), model, config=HarnessConfig(max_self_heal_retries=3))
        result = harness.run_stage(
            run_id="run-heal",
            stage="issue_diagnosis",
            task_prompt="排查除零错误",
            contract_validator=validator,
        )
        assert result.passed is True
        assert result.steps_used == 3
        assert result.contract["next_action"] == "修复除零"

        replay = harness.replay("run-heal")
        assert replay["ok"] is True
        assert replay["state"]["completed_stages"] == ["issue_diagnosis"]


def test_tool_exception_is_converted_to_observation_and_truncated() -> None:
    """验证工具抛异常不崩溃，且超长输出被截断后回喂模型。"""
    huge_payload = "X" * 6000
    model = ScriptedModel(
        [
            {
                "text": "调用工具",
                "tool_calls": [
                    {"name": "boom_tool", "arguments": {}, "call_id": "c1"},
                    {"name": "read_file", "arguments": {"path": "app.py"}, "call_id": "c2"},
                ],
            },
            '{"modified_files": ["app.py"], "patch_summary": "已修复"}',
        ]
    )

    def executor(name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "boom_tool":
            raise RuntimeError("模拟工具崩溃")
        return {"ok": True, "content": huge_payload}

    import tempfile

    with tempfile.TemporaryDirectory() as tmpdir:
        harness = AgentHarness(Path(tmpdir), model, tool_executor=executor)
        res = harness.run_stage("run-tool", "coding", "修复 app.py")
        assert res.passed is True

        # 验证上下文中已截断超长工具输出，且未透传上一阶段原始历史
        second_call_messages = model.recorded_calls[1]["messages"]
        tool_msgs = [m for m in second_call_messages if m.get("role") == "tool"]
        assert len(tool_msgs) == 2
        assistant_calls = [m for m in second_call_messages if m.get("role") == "assistant" and m.get("tool_calls")]
        assert len(assistant_calls) == 1
        serialized_calls = assistant_calls[0]["tool_calls"]
        assert all(call.get("id") and call.get("type") == "function" for call in serialized_calls)
        assert [message["tool_call_id"] for message in tool_msgs] == [
            call["id"] for call in serialized_calls
        ]
        assert "RuntimeError: 模拟工具崩溃" in tool_msgs[0]["content"]
        assert "已截断" in tool_msgs[1]["content"]


def test_stage_handoff_isolates_prior_history_and_resume_rebuilds_state() -> None:
    """验证阶段交接仅注入结构化契约，且 resume 能从事件日志恢复运行态。"""
    model = ScriptedModel(
        [
            '{"hypotheses": ["空指针"], "evidence": ["a.py:1"], "next_action": "判空"}',
            '{"modified_files": ["a.py"], "patch_summary": "增加判空"}',
        ]
    )

    import tempfile

    with tempfile.TemporaryDirectory() as tmpdir:
        harness = AgentHarness(Path(tmpdir), model)
        r1 = harness.run_stage("run-iso", "issue_diagnosis", "修复 a.py")
        assert r1.passed is True

        # 模拟进程崩溃停留在 coding 阶段
        store = EventStore(Path(tmpdir) / "run-iso", run_id="run-iso")
        store.append("stage/start", stage="coding", payload={})

        resumed = harness.resume("run-iso")
        assert resumed.status == "RUNNING"
        assert resumed.current_stage == "coding"
        assert resumed.retry_count == 1

        r2 = harness.run_stage(
            "run-iso",
            "coding",
            "修复 a.py",
            handoff_contract=r1.contract,
        )
        assert r2.passed is True
        coding_msgs = model.recorded_calls[1]["messages"]
        joined = json.dumps(coding_msgs, ensure_ascii=False)
        assert "上一阶段交接契约" in joined
        assert "空指针" in joined
