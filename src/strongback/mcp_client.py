"""Strongback stdio MCP Client：基于标准库 subprocess + JSON-RPC 2.0 的外部工具接入。

协议要点：
- 通过 ``stdin``/``stdout`` 传输**换行分隔**的 JSON-RPC 2.0 报文（每行一条完整 JSON）。
- 生命周期：``connect()`` 发送 ``initialize`` 并等待响应，随后发送 ``notifications/initialized``；
  ``list_tools()`` 调用 ``tools/list``；``call_tool()`` 调用 ``tools/call``。
- 外部工具以命名空间 ``mcp.<server>.<tool>`` 注册进 :class:`~strongback.tools.ToolBox`，
  按 ``access``（read / write）复用 Stage ACL 与审批挂起；所有调用经 Harness 事件日志落盘。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from strongback.store import DEFAULT_STAGE_ORDER

PROTOCOL_VERSION = "2025-06-18"
DEFAULT_CALL_TIMEOUT = 15.0
MCP_TOOL_NAMESPACE = "mcp"


class MCPError(RuntimeError):
    """MCP 协议通信失败、进程退出或响应非法时抛出的异常。"""


@dataclass(frozen=True, slots=True)
class MCPServerConfig:
    """单个 MCP Server 的启动与权限配置（来自 mcp_servers.json）。"""

    name: str
    command: str
    args: tuple[str, ...] = ()
    cwd: str | None = None
    env: dict[str, str] = field(default_factory=dict)
    access: str = "read"

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> MCPServerConfig:
        """从配置字典解析并校验字段。"""
        name = data.get("name")
        if not isinstance(name, str) or not name.strip():
            raise MCPError("MCP Server 配置缺少合法 name")
        command = data.get("command")
        if not isinstance(command, str) or not command.strip():
            raise MCPError(f"MCP Server {name!r} 缺少合法 command")
        raw_args = data.get("args", [])
        if raw_args is None:
            raw_args = []
        if not isinstance(raw_args, list) or not all(isinstance(a, str) for a in raw_args):
            raise MCPError(f"MCP Server {name!r} 的 args 必须为字符串列表")
        raw_env = data.get("env", {})
        if raw_env is None:
            raw_env = {}
        if not isinstance(raw_env, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in raw_env.items()
        ):
            raise MCPError(f"MCP Server {name!r} 的 env 必须为字符串字典")
        access = str(data.get("access", "read")).lower()
        if access not in {"read", "write"}:
            raise MCPError(f"MCP Server {name!r} 的 access 仅支持 read/write，实际值: {access!r}")
        cwd = data.get("cwd")
        if cwd is not None and not isinstance(cwd, str):
            raise MCPError(f"MCP Server {name!r} 的 cwd 必须为字符串")
        return cls(
            name=name.strip(),
            command=command.strip(),
            args=tuple(raw_args),
            cwd=cwd,
            env=dict(raw_env),
            access=access,
        )


def load_mcp_server_configs(path: Path | str) -> list[MCPServerConfig]:
    """读取 mcp_servers.json：支持顶层数组或 ``{"servers": [...]}`` 两种形态。"""
    config_path = Path(path)
    if not config_path.is_file():
        return []
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise MCPError(f"MCP 配置文件解析失败 {config_path}: {exc}") from exc

    if isinstance(data, dict):
        if data.get("mcpServers") and isinstance(data["mcpServers"], dict):
            # 兼容 Claude Desktop 风格：{"mcpServers": {"name": {...}}}
            entries: list[dict[str, Any]] = []
            for server_name, raw in data["mcpServers"].items():
                if not isinstance(raw, dict):
                    raise MCPError(f"mcpServers[{server_name!r}] 必须为对象")
                entries.append({"name": server_name, **raw})
            data = entries
        elif "servers" in data:
            data = data["servers"]

    if not isinstance(data, list):
        raise MCPError("MCP 配置文件顶层必须为数组或包含 servers 的对象")
    configs: list[MCPServerConfig] = []
    seen: set[str] = set()
    for idx, item in enumerate(data):
        if not isinstance(item, dict):
            raise MCPError(f"第 {idx} 个 MCP Server 配置必须为对象")
        config = MCPServerConfig.from_dict(item)
        if config.name in seen:
            raise MCPError(f"MCP Server 名称重复: {config.name!r}")
        seen.add(config.name)
        configs.append(config)
    return configs


class StdioMCPClient:
    """基于子进程 stdio 的单连接 JSON-RPC 2.0 MCP 客户端（线程安全）。"""

    def __init__(
        self,
        config: MCPServerConfig | dict[str, Any],
        *,
        call_timeout: float = DEFAULT_CALL_TIMEOUT,
        python_executable: str | None = None,
    ) -> None:
        self.config = config if isinstance(config, MCPServerConfig) else MCPServerConfig.from_dict(config)
        self.call_timeout = call_timeout
        self.python_executable = python_executable or sys.executable
        self._proc: subprocess.Popen[str] | None = None
        self._reader: threading.Thread | None = None
        self._write_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._pending: dict[int, tuple[threading.Event, dict[str, Any]]] = {}
        self._next_id = 0
        self._stderr_tail: list[str] = []
        self._closed = False
        self._initialized = False
        self.server_info: dict[str, Any] = {}
        self.protocol_version: str | None = None

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    def connect(self) -> dict[str, Any]:
        """启动子进程并完成 initialize / notifications/initialized 握手。"""
        if self._proc is not None and self._proc.poll() is None:
            return self.server_info

        env = dict(os.environ)
        env.update(self.config.env)
        env.setdefault("PYTHONIOENCODING", "utf-8")
        env.setdefault("PYTHONUTF8", "1")
        try:
            self._proc = subprocess.Popen(
                [self.config.command, *self.config.args],
                cwd=self.config.cwd,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                shell=False,
            )
        except OSError as exc:
            raise MCPError(f"MCP Server {self.config.name!r} 启动失败: {exc}") from exc

        self._closed = False
        self._reader = threading.Thread(
            target=self._read_loop,
            name=f"mcp-reader-{self.config.name}",
            daemon=True,
        )
        self._reader.start()
        self._stderr_thread = threading.Thread(
            target=self._drain_stderr,
            name=f"mcp-stderr-{self.config.name}",
            daemon=True,
        )
        self._stderr_thread.start()

        try:
            response = self._request(
                "initialize",
                {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "strongback", "version": "0.1.0"},
                },
                timeout=self.call_timeout,
            )
        except MCPError:
            self.close()
            raise

        result = response.get("result")
        if not isinstance(result, dict):
            self.close()
            raise MCPError(f"MCP Server {self.config.name!r} 的 initialize 响应缺少 result")
        self.server_info = result.get("serverInfo") if isinstance(result.get("serverInfo"), dict) else {}
        self.protocol_version = str(result.get("protocolVersion", PROTOCOL_VERSION))
        self._initialized = True
        self._notify("notifications/initialized", {})
        return result

    def close(self) -> None:
        """关闭 stdin 并回收子进程；幂等且不抛出异常。"""
        self._closed = True
        self._fail_pending("MCP 客户端已关闭")
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass

    def __enter__(self) -> StdioMCPClient:
        self.connect()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    # ------------------------------------------------------------------
    # 协议方法
    # ------------------------------------------------------------------

    def list_tools(self) -> list[dict[str, Any]]:
        """调用 tools/list，返回规范化后的工具定义列表。"""
        response = self._request("tools/list", {}, timeout=self.call_timeout)
        result = response.get("result")
        if not isinstance(result, dict) or not isinstance(result.get("tools"), list):
            raise MCPError(f"MCP Server {self.config.name!r} 的 tools/list 响应格式非法")
        tools: list[dict[str, Any]] = []
        for item in result["tools"]:
            if not isinstance(item, dict) or not isinstance(item.get("name"), str):
                continue
            raw_name = item["name"]
            schema = item.get("inputSchema")
            annotations = item.get("annotations") if isinstance(item.get("annotations"), dict) else {}
            # 未声明显式只读的远端工具一律按写类型处理，走审批门
            read_only = bool(annotations.get("readOnlyHint", False)) and self.config.access != "write"
            tools.append(
                {
                    "name": f"{MCP_TOOL_NAMESPACE}.{self.config.name}.{raw_name}",
                    "raw_name": raw_name,
                    "description": str(item.get("description", "")),
                    "input_schema": schema if isinstance(schema, dict) else {"type": "object", "properties": {}},
                    "access": "read" if read_only else "write",
                    "server": self.config.name,
                }
            )
        return tools

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None, *, timeout: float | None = None) -> dict[str, Any]:
        """调用 tools/call，始终返回结构化结果（ok / text / content / error），不向上抛出通信异常。"""
        raw_name = name
        prefix = f"{MCP_TOOL_NAMESPACE}.{self.config.name}."
        if name.startswith(prefix):
            raw_name = name[len(prefix) :]
        try:
            response = self._request(
                "tools/call",
                {"name": raw_name, "arguments": dict(arguments or {})},
                timeout=timeout if timeout is not None else self.call_timeout,
            )
        except MCPError as exc:
            return {"ok": False, "error": f"[MCP] {exc}", "server": self.config.name, "tool": raw_name}

        if "error" in response and response["error"] is not None:
            return {
                "ok": False,
                "error": f"[MCP] JSON-RPC 错误 {_format_rpc_error(response['error'])}",
                "server": self.config.name,
                "tool": raw_name,
            }
        result = response.get("result")
        if not isinstance(result, dict):
            return {
                "ok": False,
                "error": "[MCP] tools/call 响应缺少 result 对象",
                "server": self.config.name,
                "tool": raw_name,
            }

        content = result.get("content")
        content_list = content if isinstance(content, list) else []
        texts: list[str] = []
        for item in content_list:
            if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
                texts.append(item["text"])
            else:
                try:
                    texts.append(json.dumps(item, ensure_ascii=False))
                except (TypeError, ValueError):
                    texts.append(str(item))
        text = "\n".join(texts)
        is_error = bool(result.get("isError", False))
        payload: dict[str, Any] = {
            "ok": not is_error,
            "server": self.config.name,
            "tool": raw_name,
            "text": text,
            "content": content_list,
        }
        if is_error:
            payload["error"] = f"[MCP] 工具返回错误: {text or '（无详情）'}"
        return payload

    # ------------------------------------------------------------------
    # 内部实现
    # ------------------------------------------------------------------

    def _next_request_id(self) -> int:
        with self._write_lock:
            self._next_id += 1
            return self._next_id

    def _write_message(self, message: dict[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.poll() is not None or proc.stdin is None:
            raise MCPError(
                f"MCP Server {self.config.name!r} 进程未运行或已退出"
                + (f": {self._stderr_summary()}" if self._stderr_tail else "")
            )
        line = json.dumps(message, ensure_ascii=False) + "\n"
        with self._write_lock:
            try:
                proc.stdin.write(line)
                proc.stdin.flush()
            except (BrokenPipeError, OSError, ValueError) as exc:
                raise MCPError(f"写入 MCP Server {self.config.name!r} 失败: {exc}") from exc

    def _notify(self, method: str, params: dict[str, Any]) -> None:
        self._write_message({"jsonrpc": "2.0", "method": method, "params": params})

    def _request(self, method: str, params: dict[str, Any], *, timeout: float) -> dict[str, Any]:
        if self._closed:
            raise MCPError(f"MCP 客户端 {self.config.name!r} 已关闭")
        if self._proc is None:
            raise MCPError(f"MCP 客户端 {self.config.name!r} 尚未 connect()")
        request_id = self._next_request_id()
        slot: tuple[threading.Event, dict[str, Any]] = (threading.Event(), {})
        with self._pending_lock:
            self._pending[request_id] = slot
        try:
            self._write_message({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
            if not slot[0].wait(timeout=timeout):
                raise MCPError(f"MCP 请求 {method!r} 超时（>{timeout}s）")
            response = slot[1]
        finally:
            with self._pending_lock:
                self._pending.pop(request_id, None)
        if response.get("_transport_error"):
            raise MCPError(str(response["_transport_error"]))
        return response

    def _read_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        try:
            for raw_line in proc.stdout:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    message = json.loads(line)
                except json.JSONDecodeError:
                    # 非 JSON 行忽略，不中断读取循环（可能来自 Server 调试输出）
                    continue
                if not isinstance(message, dict):
                    continue
                if "id" in message and ("result" in message or "error" in message):
                    request_id = message.get("id")
                    if isinstance(request_id, int):
                        with self._pending_lock:
                            slot = self._pending.get(request_id)
                        if slot is not None:
                            slot[1].update(message)
                            slot[0].set()
                # Server 主动通知（notifications/*）当前无需处理
        except (OSError, ValueError):
            pass
        finally:
            # 进程 stdout 关闭：唤醒全部挂起请求并给出可读原因
            self._fail_pending(
                f"MCP Server {self.config.name!r} 连接已断开"
                + (f": {self._stderr_summary()}" if self._stderr_tail else "")
            )

    def _fail_pending(self, reason: str) -> None:
        with self._pending_lock:
            slots = list(self._pending.values())
        for event, payload in slots:
            if not event.is_set():
                payload["_transport_error"] = reason
                event.set()

    def _drain_stderr(self) -> None:
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        try:
            for raw_line in proc.stderr:
                line = raw_line.rstrip("\r\n")
                if line.strip():
                    self._stderr_tail.append(line.strip())
                    if len(self._stderr_tail) > 20:
                        self._stderr_tail = self._stderr_tail[-20:]
        except (OSError, ValueError):
            return

    def _stderr_summary(self) -> str:
        return " | ".join(self._stderr_tail[-3:])


def _format_rpc_error(error: Any) -> str:
    if isinstance(error, dict):
        code = error.get("code")
        message = error.get("message", "")
        return f"({code}) {message}".strip()
    return str(error)


# ---------------------------------------------------------------------------
# 注册进 ToolBox：命名空间 mcp.<server>.<tool>
# ---------------------------------------------------------------------------


def _register_mcp_tools(box: Any, client: StdioMCPClient) -> int:
    """将已连接 MCP Server 的 tools/list 结果注册为 ToolBox 动态工具，返回注册数量。"""
    from strongback.tools import ToolSpec

    registered = 0
    for tool in client.list_tools():
        full_name = tool["name"]
        raw_name = tool["raw_name"]
        access = tool["access"]

        def _make_handler(c: StdioMCPClient, rn: str) -> Callable[[Any, dict[str, Any]], dict[str, Any]]:
            def handler(_box: Any, args: dict[str, Any]) -> dict[str, Any]:
                return c.call_tool(rn, args)

            return handler

        spec = ToolSpec(
            name=full_name,
            description=tool["description"] or f"MCP tool {full_name}",
            parameters=tool["input_schema"],
            # 只读 MCP 工具四阶段可用；写类型 MCP 工具仅在 coding 阶段暴露并审批
            stages=frozenset(DEFAULT_STAGE_ORDER) if access == "read" else frozenset({"coding"}),
            requires_approval=(access != "read"),
            handler=_make_handler(client, raw_name),
        )
        box.register_tool(spec)
        registered += 1
    return registered


def register_mcp_server(box: Any, client: StdioMCPClient) -> int:
    """连接（如尚未连接）并注册 MCP Server 工具到 ToolBox。"""
    if not client._initialized:
        client.connect()
    return _register_mcp_tools(box, client)
