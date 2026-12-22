"""Strongback 内置本地 Mock MCP Server（纯 Python 标准库，按换行分隔 JSON-RPC 2.0 通信）。

用法：``python -m strongback.mock_mcp_server``。仅供离线单测与演示，不访问网络与文件系统。
提供的工具：
- ``get_issue``（readOnlyHint=true）：根据 issue_id 返回示例工单。
- ``add_comment``（写类型）：向示例工单追加评论，写入进程内存。
- ``slow_tool``（readOnlyHint=true）：睡眠指定秒数，用于测试客户端超时。
"""

from __future__ import annotations

import json
import sys
import time
from typing import Any, TextIO

PROTOCOL_VERSION = "2025-06-18"

_ISSUES: dict[str, dict[str, Any]] = {
    "ISSUE-42": {
        "id": "ISSUE-42",
        "title": "safe_divide 在除数为 0 时抛出 ZeroDivisionError",
        "status": "open",
        "comments": [],
    },
    "ISSUE-7": {
        "id": "ISSUE-7",
        "title": "pytest 收集阶段导入路径错误",
        "status": "open",
        "comments": [],
    },
}

_TOOLS: list[dict[str, Any]] = [
    {
        "name": "get_issue",
        "description": "按 issue_id 查询示例工单详情（只读）。",
        "inputSchema": {
            "type": "object",
            "properties": {"issue_id": {"type": "string"}},
            "required": ["issue_id"],
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "add_comment",
        "description": "向示例工单追加评论（写操作）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "issue_id": {"type": "string"},
                "comment": {"type": "string"},
            },
            "required": ["issue_id", "comment"],
        },
        "annotations": {"readOnlyHint": False},
    },
    {
        "name": "slow_tool",
        "description": "睡眠指定秒数后返回，用于测试超时控制（只读）。",
        "inputSchema": {
            "type": "object",
            "properties": {"seconds": {"type": "number"}},
            "required": [],
        },
        "annotations": {"readOnlyHint": True},
    },
]


def _text_result(text: str, *, is_error: bool = False) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


def _handle_tool_call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    if name == "get_issue":
        issue_id = str(arguments.get("issue_id", ""))
        issue = _ISSUES.get(issue_id)
        if issue is None:
            return _text_result(f"未找到工单: {issue_id}", is_error=True)
        return _text_result(json.dumps(issue, ensure_ascii=False))

    if name == "add_comment":
        issue_id = str(arguments.get("issue_id", ""))
        comment = arguments.get("comment")
        issue = _ISSUES.get(issue_id)
        if issue is None:
            return _text_result(f"未找到工单: {issue_id}", is_error=True)
        if not isinstance(comment, str) or not comment.strip():
            return _text_result("comment 不能为空", is_error=True)
        issue["comments"].append(comment)
        return _text_result(
            json.dumps(
                {"id": issue_id, "comments_count": len(issue["comments"]), "comment": comment},
                ensure_ascii=False,
            )
        )

    if name == "slow_tool":
        seconds = arguments.get("seconds", 2.0)
        try:
            delay = min(max(float(seconds), 0.0), 30.0)
        except (TypeError, ValueError):
            return _text_result("seconds 必须为数字", is_error=True)
        time.sleep(delay)
        return _text_result(f"slept {delay}")

    return _text_result(f"未知工具: {name}", is_error=True)


def handle_message(message: dict[str, Any]) -> dict[str, Any] | None:
    """处理单条 JSON-RPC 报文，返回响应字典（通知类消息返回 None）。"""
    method = message.get("method")
    request_id = message.get("id")
    params = message.get("params") if isinstance(message.get("params"), dict) else {}

    if not isinstance(method, str):
        if "id" in message:
            return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32600, "message": "Invalid Request"}}
        return None

    # 通知不需要响应
    if method.startswith("notifications/") or "id" not in message:
        return None

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "strongback-mock-mcp", "version": "0.1.0"},
            },
        }

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": request_id, "result": {"tools": _TOOLS}}

    if method == "tools/call":
        name = params.get("name")
        arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        if not isinstance(name, str) or not name:
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": -32602, "message": "tools/call 缺少工具名"},
            }
        return {"jsonrpc": "2.0", "id": request_id, "result": _handle_tool_call(name, arguments)}

    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def serve(stdin: TextIO | None = None, stdout: TextIO | None = None) -> int:
    """从 stdin 逐行读取报文并向 stdout 写回响应，直到 stdin 关闭。"""
    in_stream = stdin or sys.stdin
    out_stream = stdout or sys.stdout
    for raw_line in in_stream:
        line = raw_line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            response: dict[str, Any] | None = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": "Parse error"},
            }
        else:
            if not isinstance(message, dict):
                response = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32600, "message": "Invalid Request"},
                }
            else:
                response = handle_message(message)
        if response is not None:
            out_stream.write(json.dumps(response, ensure_ascii=False) + "\n")
            out_stream.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(serve())
