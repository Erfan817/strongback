"""mcp_client.py 单元测试：标准库 stdio JSON-RPC 2.0、Stage ACL、审批挂起与事件落盘。"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

from strongback.harness import AgentHarness
from strongback.mcp_client import (
    MCPError,
    MCPServerConfig,
    StdioMCPClient,
    load_mcp_server_configs,
    register_mcp_server,
)
from strongback.model import ScriptedModel, ToolCallRequest
from strongback.store import EventStore
from strongback.tools import ToolBox

REPO_ROOT = Path(__file__).resolve().parents[1]
PYTHONPATH_VALUE = os.environ.get("PYTHONPATH") or str(REPO_ROOT / "src")


def _mock_config(**overrides: Any) -> MCPServerConfig:
    data: dict[str, Any] = {
        "name": "mock",
        "command": sys.executable,
        "args": ["-m", "strongback.mock_mcp_server"],
        "env": {"PYTHONPATH": PYTHONPATH_VALUE, "PYTHONUTF8": "1"},
        "access": "read",
    }
    data.update(overrides)
    return MCPServerConfig.from_dict(data)


@pytest.fixture()
def mcp_client():
    client = StdioMCPClient(_mock_config(), call_timeout=5.0)
    client.connect()
    try:
        yield client
    finally:
        client.close()


@pytest.fixture()
def workspace(tmp_path: Path) -> Path:
    root = tmp_path / "ws"
    root.mkdir()
    (root / "calc.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    return root


def test_connect_handshake_and_list_tools(mcp_client: StdioMCPClient) -> None:
    """initialize 握手成功，serverInfo 可读，tools/list 返回带命名空间与 access 的工具。"""
    assert mcp_client.server_info.get("name") == "strongback-mock-mcp"
    assert mcp_client.protocol_version

    tools = mcp_client.list_tools()
    by_name = {tool["name"]: tool for tool in tools}
    assert set(by_name) == {
        "mcp.mock.get_issue",
        "mcp.mock.add_comment",
        "mcp.mock.slow_tool",
    }
    assert by_name["mcp.mock.get_issue"]["access"] == "read"
    assert by_name["mcp.mock.add_comment"]["access"] == "write"
    assert by_name["mcp.mock.slow_tool"]["input_schema"]["type"] == "object"

    # 当 Server 配置为 access=write 时，所有工具一律按写类型处理
    strict_client = StdioMCPClient(_mock_config(access="write"), call_timeout=5.0)
    try:
        strict_client.connect()
        assert {t["access"] for t in strict_client.list_tools()} == {"write"}
    finally:
        strict_client.close()


def test_call_tool_success_and_structured_error(mcp_client: StdioMCPClient) -> None:
    ok = mcp_client.call_tool("get_issue", {"issue_id": "ISSUE-42"})
    assert ok["ok"] is True
    assert ok["text"] and "ZeroDivisionError" in ok["text"]
    assert ok["server"] == "mock" and ok["tool"] == "get_issue"

    # 带命名空间前缀调用同样可解析
    prefixed = mcp_client.call_tool("mcp.mock.get_issue", {"issue_id": "ISSUE-7"})
    assert prefixed["ok"] is True and "pytest" in prefixed["text"]

    missing = mcp_client.call_tool("get_issue", {"issue_id": "ISSUE-404"})
    assert missing["ok"] is False
    assert "未找到工单" in missing["error"]

    comment = mcp_client.call_tool("add_comment", {"issue_id": "ISSUE-7", "comment": "已复现"})
    assert comment["ok"] is True
    assert '"comments_count": 1' in comment["text"]


def test_call_tool_timeout_is_structured(mcp_client: StdioMCPClient) -> None:
    slow = mcp_client.call_tool("slow_tool", {"seconds": 1.5}, timeout=0.2)
    assert slow["ok"] is False
    assert "[MCP]" in slow["error"]
    assert "超时" in slow["error"]

    # 超时后客户端仍可继续使用
    fast = mcp_client.call_tool("slow_tool", {"seconds": 0.01}, timeout=5.0)
    assert fast["ok"] is True


def test_server_crash_is_reported_not_raised(mcp_client: StdioMCPClient) -> None:
    proc = mcp_client._proc
    assert proc is not None
    proc.kill()
    proc.wait(timeout=5)

    result = mcp_client.call_tool("get_issue", {"issue_id": "ISSUE-42"})
    assert result["ok"] is False
    assert "[MCP]" in result["error"]

    mcp_client.close()
    # close() 之后底层协议请求抛 MCPError，而 call_tool 仍将异常转为结构化失败
    with pytest.raises(MCPError):
        mcp_client._request("tools/list", {}, timeout=1.0)
    after_close = mcp_client.call_tool("get_issue", {"issue_id": "ISSUE-42"})
    assert after_close["ok"] is False and "[MCP]" in after_close["error"]


def test_register_mcp_tools_respects_stage_acl_and_approval(
    mcp_client: StdioMCPClient,
    workspace: Path,
) -> None:
    """只读 MCP 工具全阶段可用；写类型仅在 coding 暴露且必须经审批门放行。"""
    box = ToolBox(workspace)
    count = register_mcp_server(box, mcp_client)
    assert count == 3
    assert "mcp.mock.get_issue" in box.tool_names

    # 只读阶段允许执行只读 MCP 工具，无需审批
    read_res = box.execute("issue_diagnosis", "mcp.mock.get_issue", {"issue_id": "ISSUE-42"})
    assert read_res["ok"] is True
    assert "ZeroDivisionError" in read_res["text"]

    # 只读阶段拦截写类型 MCP 工具
    for stage in ("issue_diagnosis", "review", "validation"):
        blocked = box.execute(stage, "mcp.mock.add_comment", {"issue_id": "ISSUE-42", "comment": "x"})
        assert blocked["ok"] is False
        assert "[ACL]" in blocked["error"]

    # coding 阶段写类型工具需要审批；拒绝时不执行
    gate_calls: list[tuple[str, str]] = []

    def deny(stage: str, tool: str, _args: dict[str, Any]) -> bool:
        gate_calls.append((stage, tool))
        return False

    denied = box.execute(
        "coding",
        "mcp.mock.add_comment",
        {"issue_id": "ISSUE-42", "comment": "未批准"},
        approval_gate=deny,
    )
    assert denied["ok"] is False and "[APPROVAL]" in denied["error"]
    assert gate_calls == [("coding", "mcp.mock.add_comment")]

    # 审批通过后正常执行
    approved = box.execute(
        "coding",
        "mcp.mock.add_comment",
        {"issue_id": "ISSUE-42", "comment": "批准后写入"},
        approval_gate=lambda _s, _t, _a: {"approved": True, "reason": "ok"},
    )
    assert approved["ok"] is True
    assert '"comments_count": 1' in approved["text"]

    # 阶段 Schema 过滤：issue_diagnosis 只看到只读 MCP 工具
    diag_names = {s["name"] for s in box.schemas("issue_diagnosis") if s["name"].startswith("mcp.")}
    assert diag_names == {"mcp.mock.get_issue", "mcp.mock.slow_tool"}
    coding_names = {s["name"] for s in box.schemas("coding") if s["name"].startswith("mcp.")}
    assert "mcp.mock.add_comment" in coding_names


def test_harness_logs_mcp_calls_to_event_log(mcp_client: StdioMCPClient, tmp_path: Path) -> None:
    """MCP 调用经过 ToolBox 与 Harness，入参与返回完整落盘 events.jsonl。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    box = ToolBox(workspace)
    register_mcp_server(box, mcp_client)

    model = ScriptedModel(
        [
            {
                "text": "查询工单",
                "tool_calls": [
                    ToolCallRequest(name="mcp.mock.get_issue", arguments={"issue_id": "ISSUE-42"}, call_id="m1")
                ],
            },
            json.dumps(
                {
                    "hypotheses": ["除零导致崩溃"],
                    "evidence": ["calc.py:7", "ISSUE-42"],
                    "next_action": "在 safe_divide 中增加除零保护",
                },
                ensure_ascii=False,
            ),
        ]
    )
    harness = AgentHarness(
        tmp_path / "runs",
        model,
        tool_executor=lambda name, args: box.execute("issue_diagnosis", name, args),
    )
    result = harness.run_stage("run-mcp", "issue_diagnosis", "排查除零报错")
    assert result.passed is True

    events = EventStore(tmp_path / "runs" / "run-mcp", run_id="run-mcp").load_events()
    calls = [e for e in events if e.kind == "tool/call"]
    results = [e for e in events if e.kind == "tool/result"]
    assert calls and calls[0].payload["tool"] == "mcp.mock.get_issue"
    assert calls[0].payload["args"] == {"issue_id": "ISSUE-42"}
    assert results and results[0].payload["ok"] is True
    assert "ZeroDivisionError" in results[0].payload["result"]["text"]

    # 模型第二轮输入包含 MCP 返回 Observation
    second_messages = model.recorded_calls[1]["messages"]
    tool_msgs = [m for m in second_messages if m.get("role") == "tool"]
    assert tool_msgs and "ZeroDivisionError" in tool_msgs[0]["content"]


def test_load_mcp_server_configs_forms_and_validation(tmp_path: Path) -> None:
    path = tmp_path / "mcp_servers.json"
    path.write_text(
        json.dumps(
            {
                "servers": [
                    {"name": "mock", "command": sys.executable, "args": ["-m", "x"], "access": "read"},
                    {"name": "writer", "command": "python", "access": "write", "env": {"K": "V"}},
                ]
            }
        ),
        encoding="utf-8",
    )
    configs = load_mcp_server_configs(path)
    assert [c.name for c in configs] == ["mock", "writer"]
    assert configs[1].access == "write"
    assert configs[1].env == {"K": "V"}

    # 兼容 Claude Desktop 风格 mcpServers 字典
    claude_style = tmp_path / "claude_style.json"
    claude_style.write_text(
        json.dumps({"mcpServers": {"m": {"command": "python", "args": ["-m", "y"]}}}),
        encoding="utf-8",
    )
    assert [c.name for c in load_mcp_server_configs(claude_style)] == ["m"]

    missing = tmp_path / "missing.json"
    assert load_mcp_server_configs(missing) == []

    bad = tmp_path / "bad.json"
    bad.write_text(
        json.dumps([{"name": "dup", "command": "x"}, {"name": "dup", "command": "y"}]),
        encoding="utf-8",
    )
    with pytest.raises(MCPError):
        load_mcp_server_configs(bad)

    bad_access = tmp_path / "bad_access.json"
    bad_access.write_text(json.dumps([{"name": "a", "command": "x", "access": "admin"}]), encoding="utf-8")
    with pytest.raises(MCPError):
        load_mcp_server_configs(bad_access)
