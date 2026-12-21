"""Strongback Python 零依赖 Sidecar 服务（HTTP REST + SSE + 握手 + 鉴权 + 审批唤醒 + 父进程保活）。"""

from __future__ import annotations

import json
import os
import platform
import re
import secrets
import sys
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from strongback import __version__
from strongback.store import DEFAULT_STAGE_ORDER, EventStore, EventStoreError

_VALID_RUN_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def _is_safe_run_id(run_id: str) -> bool:
    """校验 run_id 不包含路径穿越或非法分隔符。"""
    return bool(run_id) and run_id not in {".", ".."} and _VALID_RUN_ID_RE.match(run_id) is not None


def is_process_alive(pid: int) -> bool:
    """跨平台判断指定 PID 进程是否存活（纯标准库）。"""
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
            kernel32.GetExitCodeProcess.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL

            process_query_limited_info = 0x1000
            still_active = 259
            handle = kernel32.OpenProcess(process_query_limited_info, False, pid)
            if not handle:
                return False
            try:
                exit_code = wintypes.DWORD()
                if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return False
                return exit_code.value == still_active
            finally:
                kernel32.CloseHandle(handle)
        except OSError:
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


@dataclass
class _ApprovalWaiter:
    """单次人工审批挂起句柄，由 POST /api/runs/{id}/approve 唤醒。"""

    run_id: str
    approval_id: str
    event: threading.Event = field(default_factory=threading.Event)
    resolution: dict[str, Any] | None = None


class SidecarHandler(BaseHTTPRequestHandler):
    """Sidecar REST + SSE 请求处理器。"""

    server: SidecarServer

    def log_message(self, format: str, *args: Any) -> None:
        """静默默认 stderr 访问日志，避免干扰 Electron stdout/stderr 协议解析。"""
        return None

    def _send_json(self, status_code: int, data: dict[str, Any]) -> None:
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(raw)
        self.wfile.flush()

    def _read_json_body(self) -> tuple[dict[str, Any] | None, str | None]:
        length_header = self.headers.get("Content-Length")
        if not length_header:
            return {}, None
        try:
            length = int(length_header)
        except ValueError:
            return None, "请求头 Content-Length 非法"
        if length <= 0:
            return {}, None
        raw = self.rfile.read(length).decode("utf-8", errors="replace")
        if not raw.strip():
            return {}, None
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            return None, f"请求体 JSON 解析失败: {exc}"
        if not isinstance(data, dict):
            return None, "请求体必须为 JSON 对象"
        return data, None

    def _check_auth(self, query_params: dict[str, list[str]]) -> bool:
        """校验 Authorization: Bearer <token> 或 SSE 查询参数 ?token=<token>。"""
        token = self.server.token
        if not token:
            return True

        auth_header = self.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            bearer = auth_header[7:].strip()
            if secrets.compare_digest(bearer, token):
                return True

        for query_token in query_params.get("token", []):
            if secrets.compare_digest(query_token, token):
                return True

        return False

    @staticmethod
    def _parse_after_seq(query: dict[str, list[str]]) -> tuple[int | None, str | None]:
        raw_val = query.get("after_seq", ["0"])[0]
        try:
            value = int(raw_val)
        except ValueError:
            return None, f"参数 after_seq 必须为整数，收到: {raw_val!r}"
        if value < 0:
            return None, "参数 after_seq 不能为负数"
        return value, None

    def do_OPTIONS(self) -> None:
        """支持本地前端跨域预检请求。"""
        self.send_response(200)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.end_headers()

    def do_GET(self) -> None:
        parsed_url = urllib.parse.urlparse(self.path)
        path = parsed_url.path.rstrip("/")
        query = urllib.parse.parse_qs(parsed_url.query)

        if path == "/api/health":
            self._send_json(
                200,
                {
                    "status": "ok",
                    "version": __version__,
                    "python_version": platform.python_version(),
                    "pid": os.getpid(),
                    "time": time.time(),
                },
            )
            return

        if not self._check_auth(query):
            self._send_json(401, {"error": "Unauthorized: invalid or missing Bearer token"})
            return

        if path == "/api/capabilities":
            self._send_json(
                200,
                {
                    "name": "Strongback Sidecar",
                    "version": __version__,
                    "features": ["sse", "event_sourcing", "replay", "approval"],
                    "stages": list(DEFAULT_STAGE_ORDER),
                },
            )
            return

        if path == "/api/runs":
            self._send_json(200, {"runs": self.server.list_runs()})
            return

        parts = path.split("/")
        # GET /api/runs/{id}/events
        if len(parts) == 5 and parts[1] == "api" and parts[2] == "runs" and parts[4] == "events":
            run_id = urllib.parse.unquote(parts[3])
            if not _is_safe_run_id(run_id):
                self._send_json(400, {"ok": False, "error": f"非法 run_id: {run_id!r}"})
                return
            after_seq, err = self._parse_after_seq(query)
            if err is not None or after_seq is None:
                self._send_json(400, {"ok": False, "error": err or "参数错误"})
                return
            self._handle_sse_events(run_id, after_seq)
            return

        # GET /api/runs/{id}/replay
        if len(parts) == 5 and parts[1] == "api" and parts[2] == "runs" and parts[4] == "replay":
            run_id = urllib.parse.unquote(parts[3])
            if not _is_safe_run_id(run_id):
                self._send_json(400, {"ok": False, "error": f"非法 run_id: {run_id!r}"})
                return
            after_seq, err = self._parse_after_seq(query)
            if err is not None or after_seq is None:
                self._send_json(400, {"ok": False, "error": err or "参数错误"})
                return
            data = self.server.replay_run(run_id, after_seq=after_seq)
            status = 200 if data.get("ok", False) else 404
            self._send_json(status, data)
            return

        self._send_json(404, {"error": f"Endpoint not found: {path}"})

    def do_POST(self) -> None:
        parsed_url = urllib.parse.urlparse(self.path)
        path = parsed_url.path.rstrip("/")
        query = urllib.parse.parse_qs(parsed_url.query)

        if not self._check_auth(query):
            self._send_json(401, {"error": "Unauthorized: invalid or missing Bearer token"})
            return

        body, body_err = self._read_json_body()
        if body_err is not None or body is None:
            self._send_json(400, {"ok": False, "error": body_err or "请求体非法"})
            return

        if path == "/api/shutdown":
            self._send_json(200, {"ok": True, "message": "Shutting down Sidecar"})
            threading.Thread(target=self.server.trigger_shutdown, daemon=True).start()
            return

        if path == "/api/runs":
            run_id = str(body.get("run_id") or f"run_{int(time.time() * 1000)}")
            if not _is_safe_run_id(run_id):
                self._send_json(400, {"ok": False, "error": f"非法 run_id: {run_id!r}"})
                return
            task = str(body.get("task", ""))
            workspace = str(body.get("workspace", ""))
            data = self.server.create_run(run_id=run_id, task=task, workspace=workspace)
            status = 201 if data.get("ok", False) else 409
            self._send_json(status, data)
            return

        parts = path.split("/")
        # POST /api/runs/{id}/resume
        if len(parts) == 5 and parts[1] == "api" and parts[2] == "runs" and parts[4] == "resume":
            run_id = urllib.parse.unquote(parts[3])
            if not _is_safe_run_id(run_id):
                self._send_json(400, {"ok": False, "error": f"非法 run_id: {run_id!r}"})
                return
            res = self.server.resume_run(run_id)
            status = 200 if res.get("ok", False) else (404 if "not found" in res.get("error", "").lower() else 400)
            self._send_json(status, res)
            return

        # POST /api/runs/{id}/approve
        if len(parts) == 5 and parts[1] == "api" and parts[2] == "runs" and parts[4] == "approve":
            run_id = urllib.parse.unquote(parts[3])
            if not _is_safe_run_id(run_id):
                self._send_json(400, {"ok": False, "error": f"非法 run_id: {run_id!r}"})
                return
            if "approved" in body and isinstance(body["approved"], bool):
                decision = "APPROVED" if body["approved"] else "REJECTED"
            else:
                decision = str(body.get("decision", "APPROVED")).upper()
            if decision not in {"APPROVED", "REJECTED"}:
                self._send_json(400, {"ok": False, "error": f"非法审批决策: {decision!r}"})
                return
            reason = str(body.get("reason") or body.get("comment") or "")
            approval_id_raw = body.get("approval_id")
            approval_id = str(approval_id_raw) if approval_id_raw is not None else None
            res = self.server.approve_run(
                run_id=run_id,
                approval_id=approval_id,
                decision=decision,
                comment=reason,
            )
            status = 200 if res.get("ok", False) else 404
            self._send_json(status, res)
            return

        self._send_json(404, {"error": f"Endpoint not found: {path}"})

    def _handle_sse_events(self, run_id: str, after_seq: int) -> None:
        """SSE 事件流推送：先推历史增量，随后轮询监听新写入事件直至终态或停机。"""
        store = self.server.get_store(run_id)
        if not store.events_path.exists():
            self._send_json(404, {"ok": False, "error": f"Run not found: {run_id}"})
            return

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()

        last_seq = after_seq
        try:
            while not self.server.is_stopping:
                new_events = store.load_events(after_seq=last_seq)
                if new_events:
                    for ev in new_events:
                        payload = json.dumps(ev.to_dict(), ensure_ascii=False)
                        frame = f"id: {ev.seq}\ndata: {payload}\n\n".encode("utf-8")
                        self.wfile.write(frame)
                        last_seq = ev.seq
                    self.wfile.flush()

                state = store.rebuild_state()
                if state.is_terminal:
                    # 防止 load_events 与 rebuild_state 之间新落盘的终态事件被遗漏
                    if last_seq < state.last_seq:
                        continue
                    self.wfile.write(b'event: done\ndata: {"terminal": true}\n\n')
                    self.wfile.flush()
                    break

                time.sleep(self.server.sse_poll_interval)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return


class SidecarServer(ThreadingHTTPServer):
    """Strongback Sidecar 核心服务器（支持线程安全 EventStore 复用与审批挂起唤醒）。"""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 0,
        *,
        token: str | None = None,
        runs_root: Path | str = "runs",
        parent_pid: int | None = None,
        parent_poll_interval: float = 0.5,
        sse_poll_interval: float = 0.05,
    ) -> None:
        super().__init__((host, port), SidecarHandler)
        self.token = os.environ.get("STRONGBACK_TOKEN", "") if token is None else token
        self.runs_root = Path(runs_root)
        self.runs_root.mkdir(parents=True, exist_ok=True)
        self.parent_pid = parent_pid
        self.parent_poll_interval = max(parent_poll_interval, 0.02)
        self.sse_poll_interval = max(sse_poll_interval, 0.01)
        self.is_stopping = False
        self._stores_lock = threading.RLock()
        self._stores: dict[str, EventStore] = {}
        self._approval_lock = threading.Lock()
        self._approval_waiters: dict[tuple[str, str], _ApprovalWaiter] = {}
        self._watcher_thread: threading.Thread | None = None

        if self.parent_pid is not None and self.parent_pid > 0:
            self._watcher_thread = threading.Thread(target=self._watch_parent_process, daemon=True)
            self._watcher_thread.start()

    def get_store(self, run_id: str) -> EventStore:
        """按 run_id 复用同一个线程安全的 EventStore 实例，防止多线程写冲突。"""
        with self._stores_lock:
            store = self._stores.get(run_id)
            if store is None:
                store = EventStore(self.runs_root / run_id, run_id=run_id)
                self._stores[run_id] = store
            return store

    def list_runs(self) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        if not self.runs_root.exists():
            return results
        for entry in self.runs_root.iterdir():
            if entry.is_dir() and (entry / "events.jsonl").exists():
                store = self.get_store(entry.name)
                state = store.rebuild_state()
                results.append(
                    {
                        "run_id": entry.name,
                        "status": state.status,
                        "current_stage": state.current_stage,
                        "started_at": state.started_at,
                        "finished_at": state.finished_at,
                        "last_seq": state.last_seq,
                    }
                )
        results.sort(key=lambda r: str(r.get("run_id", "")), reverse=True)
        return results

    def create_run(self, run_id: str, task: str, workspace: str) -> dict[str, Any]:
        store = self.get_store(run_id)
        if store.events_path.exists():
            return {"ok": False, "error": f"Run already exists: {run_id}"}
        store.append(
            "run/start",
            stage="system",
            payload={"task": task, "workspace": workspace},
        )
        return {"ok": True, "run_id": run_id, "status": "RUNNING"}

    def resume_run(self, run_id: str) -> dict[str, Any]:
        store = self.get_store(run_id)
        if not store.events_path.exists():
            return {"ok": False, "error": f"Run not found: {run_id}"}
        state = store.rebuild_state()
        if state.is_terminal:
            return {"ok": False, "error": f"任务已在终态 ({state.status})，无法 resume"}
        if state.current_stage is not None:
            store.append(
                "stage/retry",
                stage=state.current_stage,
                payload={"to_stage": state.current_stage, "reason": "resume_requested"},
            )
        new_state = store.rebuild_state()
        return {"ok": True, "run_id": run_id, "status": new_state.status}

    def request_approval(
        self,
        run_id: str,
        *,
        stage: str,
        tool: str,
        args: dict[str, Any] | None = None,
        approval_id: str | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """写入 approval/requested 并挂起当前线程，直到 approve_run 唤醒或超时。"""
        resolved_approval_id = approval_id or f"apr_{secrets.token_hex(6)}"
        waiter = _ApprovalWaiter(run_id=run_id, approval_id=resolved_approval_id)
        key = (run_id, resolved_approval_id)
        with self._approval_lock:
            self._approval_waiters[key] = waiter

        store = self.get_store(run_id)
        store.append(
            "approval/requested",
            stage=stage,
            payload={
                "approval_id": resolved_approval_id,
                "tool": tool,
                "args": dict(args or {}),
            },
        )

        signaled = waiter.event.wait(timeout=timeout)
        with self._approval_lock:
            self._approval_waiters.pop(key, None)

        if not signaled or waiter.resolution is None:
            return {
                "approval_id": resolved_approval_id,
                "approved": False,
                "decision": "REJECTED",
                "reason": "审批超时或服务已停止",
            }
        return waiter.resolution

    def approve_run(
        self,
        run_id: str,
        approval_id: str | None,
        decision: str,
        comment: str,
    ) -> dict[str, Any]:
        store = self.get_store(run_id)
        if not store.events_path.exists():
            return {"ok": False, "error": f"Run not found: {run_id}"}
        state = store.rebuild_state()
        normalized_decision = decision.upper()
        approved = normalized_decision == "APPROVED"
        effective_id = approval_id
        if effective_id is None and state.pending_approval is not None:
            raw_pending_id = state.pending_approval.get("approval_id")
            if raw_pending_id is not None:
                effective_id = str(raw_pending_id)

        resolution = {
            "approval_id": effective_id,
            "approved": approved,
            "decision": normalized_decision,
            "reason": comment,
            "comment": comment,
        }
        store.append(
            "approval/resolved",
            stage=state.current_stage or "system",
            payload=resolution,
        )

        # 唤醒匹配该 run_id / approval_id 的挂起工作线程
        with self._approval_lock:
            if effective_id is not None and (run_id, effective_id) in self._approval_waiters:
                waiter = self._approval_waiters[(run_id, effective_id)]
                waiter.resolution = resolution
                waiter.event.set()
            else:
                for (w_run_id, _w_id), waiter in list(self._approval_waiters.items()):
                    if w_run_id == run_id:
                        waiter.resolution = resolution
                        waiter.event.set()
                        break

        return {
            "ok": True,
            "run_id": run_id,
            "approval_id": effective_id,
            "approved": approved,
            "decision": normalized_decision,
        }

    def replay_run(self, run_id: str, after_seq: int = 0) -> dict[str, Any]:
        store = self.get_store(run_id)
        if not store.events_path.exists():
            return {"ok": False, "error": f"Run not found: {run_id}"}
        try:
            events = store.load_events(after_seq=after_seq)
            state = store.rebuild_state()
            return {
                "ok": True,
                "run_id": run_id,
                "events": [e.to_dict() for e in events],
                "state": {
                    "status": state.status,
                    "current_stage": state.current_stage,
                    "completed_stages": list(state.completed_stages),
                    "stage_outputs": dict(state.stage_outputs),
                    "retry_count": state.retry_count,
                    "pending_approval": state.pending_approval,
                    "last_seq": state.last_seq,
                    "total_tokens": state.total_tokens,
                    "error_message": state.error_message,
                },
            }
        except EventStoreError as exc:
            return {"ok": False, "error": str(exc)}

    def _watch_parent_process(self) -> None:
        """监听父进程存活，父进程退出时主动自我回收，防止僵尸进程。"""
        if not self.parent_pid:
            return
        while not self.is_stopping:
            time.sleep(self.parent_poll_interval)
            if not is_process_alive(self.parent_pid):
                self.trigger_shutdown()
                break

    def trigger_shutdown(self) -> None:
        """触发安全关机并释放所有挂起的审批线程。"""
        if self.is_stopping:
            return
        self.is_stopping = True
        with self._approval_lock:
            for waiter in self._approval_waiters.values():
                waiter.event.set()
        threading.Thread(target=self.shutdown, daemon=True).start()


def run_sidecar_service(
    host: str = "127.0.0.1",
    port: int = 0,
    *,
    parent_pid: int | None = None,
    runs_root: Path | str = "runs",
    parent_poll_interval: float = 0.5,
) -> int:
    """启动 Sidecar 服务并按契约向 stdout 打印单行 STRONGBACK_READY。"""
    token = os.environ.get("STRONGBACK_TOKEN")
    if not token:
        token = secrets.token_hex(16)
        os.environ["STRONGBACK_TOKEN"] = token

    server = SidecarServer(
        host=host,
        port=port,
        token=token,
        runs_root=runs_root,
        parent_pid=parent_pid,
        parent_poll_interval=parent_poll_interval,
    )
    actual_port = server.server_address[1]

    ready_payload = {"port": actual_port, "pid": os.getpid()}
    sys.stdout.write(f"STRONGBACK_READY {json.dumps(ready_payload, ensure_ascii=False)}\n")
    sys.stdout.flush()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.is_stopping = True
        server.server_close()
    return 0
