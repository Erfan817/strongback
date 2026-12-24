"""Strongback Python Sidecar 服务（标准库 HTTP REST + SSE + 握手 + 鉴权 + 审批唤醒 + 父进程保活）。"""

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
from collections.abc import Callable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from strongback import __version__
from strongback.knowledge import KnowledgeBase, KnowledgeError
from strongback.mcp_client import MCPError, MCPServerConfig, load_mcp_server_configs
from strongback.skills import SkillError, SkillLoader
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


# 后台运行执行器：(run_id, task, workspace) -> None；应自行捕获异常并写入事件日志
RunFactory = Callable[[str, str, str], None]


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
            self._send_json(200, self.server.capabilities())
            return

        # GET /api/knowledge/search?q=<query>&k=3
        if path == "/api/knowledge/search":
            self._handle_knowledge_search(query)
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
            if body.get("mode") == "investigation":
                data = self.server.create_investigation(run_id, body)
                self._send_json(201 if data.get("ok") else 400, data)
                return
            task = str(body.get("task", ""))
            workspace = str(body.get("workspace", ""))
            raw_features = body.get("features")
            data = self.server.create_run(
                run_id=run_id,
                task=task,
                workspace=workspace,
                features=raw_features if isinstance(raw_features, dict) else None,
            )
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

    def _handle_knowledge_search(self, query: dict[str, list[str]]) -> None:
        """知识库只读检索端点：BM25 返回命中段落及强制附带的 source URL。"""
        q = query.get("q", [""])[0]
        k_raw = query.get("k", ["3"])[0]
        try:
            k = int(k_raw)
        except ValueError:
            self._send_json(400, {"ok": False, "error": f"参数 k 必须为整数，收到: {k_raw!r}"})
            return
        if k <= 0:
            self._send_json(400, {"ok": False, "error": "参数 k 必须为正整数"})
            return
        try:
            hits = self.server.knowledge_base.search(q, k=k)
        except KnowledgeError as exc:
            self._send_json(500, {"ok": False, "error": str(exc)})
            return
        self._send_json(
            200,
            {
                "ok": True,
                "query": q,
                "hits": [hit.to_dict() for hit in hits],
            },
        )

    def _handle_sse_events(self, run_id: str, after_seq: int) -> None:
        """SSE 事件流推送：先推历史增量，随后轮询监听新写入事件直至终态或停机。"""
        try:
            store = self.server.get_store(run_id)
        except EventStoreError as exc:
            self._send_json(409, {"ok": False, "error": f"事件日志损坏，无法推送 SSE: {exc}"})
            return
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
        skills_root: Path | str | None = None,
        knowledge_dir: Path | str | None = None,
        knowledge_db: Path | str | None = None,
        run_factory: RunFactory | None = None,
        mcp_servers_path: Path | str | None = None,
    ) -> None:
        super().__init__((host, port), SidecarHandler)
        self.token = os.environ.get("STRONGBACK_TOKEN", "") if token is None else token
        self.runs_root = Path(runs_root)
        self.runs_root.mkdir(parents=True, exist_ok=True)
        self.skill_loader = SkillLoader(skills_root)
        self.knowledge_base = KnowledgeBase(knowledge_dir, knowledge_db)
        # 可选执行器工厂：(run_id, task, workspace) -> None，由调用方在内部写事件与审批挂起
        self.run_factory = run_factory
        # 可选 MCP Server 配置（mcp_servers.json）；为空表示未启用任何外部 MCP 工具
        self.mcp_servers_path = Path(mcp_servers_path) if mcp_servers_path is not None else None
        self.mcp_configs: list[MCPServerConfig] = []
        self.mcp_config_error: str | None = None
        if self.mcp_servers_path is not None:
            try:
                self.mcp_configs = load_mcp_server_configs(self.mcp_servers_path)
            except MCPError as exc:
                self.mcp_config_error = str(exc)
        self.parent_pid = parent_pid
        self.parent_poll_interval = max(parent_poll_interval, 0.02)
        self.sse_poll_interval = max(sse_poll_interval, 0.01)
        self.is_stopping = False
        self._stores_lock = threading.RLock()
        self._stores: dict[str, EventStore] = {}
        self._approval_lock = threading.Lock()
        self._approval_waiters: dict[tuple[str, str], _ApprovalWaiter] = {}
        self._run_threads_lock = threading.Lock()
        self._run_threads: dict[str, threading.Thread] = {}
        self._watcher_thread: threading.Thread | None = None

        if self.parent_pid is not None and self.parent_pid > 0:
            self._watcher_thread = threading.Thread(target=self._watch_parent_process, daemon=True)
            self._watcher_thread.start()

    def capabilities(self) -> dict[str, Any]:
        """汇总已加载 Skills Catalog、知识库统计与阶段定义（不含任何 Skill 正文）。"""
        try:
            skills = self.skill_loader.catalog()
            skills_error: str | None = None
        except SkillError as exc:
            skills = []
            skills_error = str(exc)
        payload: dict[str, Any] = {
            "name": "Strongback Sidecar",
            "version": __version__,
            "features": [
                "sse",
                "event_sourcing",
                "replay",
                "approval",
                "skills_two_stage",
                "fts5_knowledge",
            ],
            "stages": list(DEFAULT_STAGE_ORDER),
            "skills": skills,
            "knowledge": {
                **self.knowledge_base.stats(),
                "runtime_index": "in_memory_on_demand",
            },
            "mcp_servers": [cfg.name for cfg in self.mcp_configs],
            "mcp_server_details": [
                {"name": cfg.name, "access": cfg.access, "command": cfg.command}
                for cfg in self.mcp_configs
            ],
            "tools": {"native": list(self._native_tool_names()), "mcp_enabled": bool(self.mcp_configs)},
        }
        if "mcp" not in payload["features"] and self.mcp_configs:
            payload["features"].append("mcp_stdio")
        if skills_error is not None:
            payload["skills_error"] = skills_error
        if self.mcp_config_error is not None:
            payload["mcp_error"] = self.mcp_config_error
        return payload

    @staticmethod
    def _native_tool_names() -> tuple[str, ...]:
        """内置 7 个核心工具名（不含 MCP 动态工具）。"""
        return (
            "read_file",
            "list_files",
            "search_docs",
            "edit_file",
            "write_file",
            "git_diff",
            "run_tests",
        )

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
                try:
                    store = self.get_store(entry.name)
                    state = store.rebuild_state()
                except EventStoreError as exc:
                    # 单个损坏的 Run 日志不应拖垮整个历史列表
                    results.append(
                        {
                            "run_id": entry.name,
                            "status": "CORRUPT",
                            "current_stage": None,
                            "started_at": None,
                            "finished_at": None,
                            "last_seq": 0,
                            "error": str(exc),
                        }
                    )
                    continue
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

    @staticmethod
    def _normalize_features(raw: Any) -> dict[str, bool]:
        """规范化能力开关（默认全开）：skills / knowledge / mcp / require_approval。"""
        defaults = {"skills": True, "knowledge": True, "mcp": True, "require_approval": True}
        if not isinstance(raw, dict):
            return defaults
        result = dict(defaults)
        for key in result:
            if key in raw and isinstance(raw[key], bool):
                result[key] = raw[key]
        return result

    def get_run_features(self, run_id: str) -> dict[str, bool]:
        """从 run/start 事件读取本次 Run 的能力开关（缺失时返回默认全开）。"""
        try:
            events = self.get_store(run_id).load_events()
        except EventStoreError:
            return self._normalize_features(None)
        for event in events:
            if event.kind == "run/start":
                return self._normalize_features(event.payload.get("features"))
        return self._normalize_features(None)

    def create_run(
        self,
        run_id: str,
        task: str,
        workspace: str,
        *,
        features: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        normalized_features = self._normalize_features(features)
        try:
            store = self.get_store(run_id)
            if store.events_path.exists():
                return {"ok": False, "error": f"Run already exists: {run_id}"}
            store.append(
                "run/start",
                stage="system",
                payload={
                    "task": task,
                    "workspace": workspace,
                    "features": normalized_features,
                },
            )
        except EventStoreError as exc:
            return {"ok": False, "error": f"事件日志损坏，无法创建任务: {exc}"}
        if self.run_factory is not None:
            self._spawn_run(run_id, task, workspace, reason="create_requested")
        return {"ok": True, "run_id": run_id, "status": "RUNNING"}

    def create_investigation(self, run_id: str, body: dict[str, Any]) -> dict[str, Any]:
        """从本地文件创建只读调查，启动前验证计划、登记和剧本。"""
        from strongback.investigation import InvestigationPlan
        from strongback.local_connectors import LocalConnectorConfig
        from strongback.pipelines import load_scripted_model_from_file
        from strongback.tools import Workspace

        try:
            if not _is_safe_run_id(run_id):
                raise ValueError("非法运行 ID")
            fields = ("workspace", "plan", "sources", "script")
            if any(not isinstance(body.get(key), str) or not body[key].strip() for key in fields):
                raise ValueError("缺少本地调查参数")
            workspace = Workspace(body["workspace"])
            plan = InvestigationPlan.model_validate_json(workspace.resolve_safe(body["plan"]).read_text(encoding="utf-8"))
            sources = LocalConnectorConfig.model_validate_json(workspace.resolve_safe(body["sources"]).read_text(encoding="utf-8"))
            sources.require_local_files()
            for relative in [*sources.logs.values(), *sources.snapshots.values()]:
                workspace.resolve_safe(relative)
            load_scripted_model_from_file(workspace.resolve_safe(body["script"]))
            with self._stores_lock:
                store = self.get_store(run_id)
                if store.events_path.exists():
                    return {"ok": False, "error": "运行 ID 已存在"}
                store.append("run/start", payload={
                    "mode": "investigation", "task": plan.incident.title,
                    "workspace": str(workspace.root), "investigation_plan": plan.to_dict(),
                    "local_sources": sources.to_dict(), "analysis_script": body["script"],
                })
            self._spawn_investigation(run_id)
            return {"ok": True, "run_id": run_id, "status": "RUNNING"}
        except (OSError, ValueError, RuntimeError):
            return {"ok": False, "error": "本地调查参数、文件路径或事件契约非法"}

    def _spawn_investigation(self, run_id: str) -> bool:
        """后台执行或恢复只读调查，不调用编码流程执行器。"""
        from strongback.investigation import InvestigationPlan, InvestigationRunner
        from strongback.local_connectors import LocalConnectorConfig, build_local_connectors
        from strongback.pipelines import load_scripted_model_from_file
        from strongback.tools import Workspace

        with self._run_threads_lock:
            existing = self._run_threads.get(run_id)
            if existing is not None and existing.is_alive():
                return False

            def run() -> None:
                try:
                    store = self.get_store(run_id)
                    start = next(event.payload for event in store.load_events() if event.kind == "run/start")
                    workspace = Workspace(start["workspace"])
                    plan = InvestigationPlan.model_validate(start["investigation_plan"])
                    sources = LocalConnectorConfig.model_validate(start["local_sources"])
                    sources.require_local_files()
                    model = load_scripted_model_from_file(workspace.resolve_safe(start["analysis_script"]))
                    InvestigationRunner(store, model, build_local_connectors(workspace, sources)).execute(plan)
                except Exception:
                    try:
                        self.get_store(run_id).append("run/error", payload={"error": "本地调查执行失败，请检查文件和契约"})
                    except (OSError, EventStoreError):
                        print("[strongback] 无法保存本地调查失败事件", file=sys.stderr)
                finally:
                    with self._run_threads_lock:
                        self._run_threads.pop(run_id, None)

            thread = threading.Thread(target=run, name=f"strongback-investigation-{run_id}", daemon=True)
            self._run_threads[run_id] = thread
            thread.start()
            return True

    def _spawn_run(self, run_id: str, task: str, workspace: str, *, reason: str) -> bool:
        """在后台线程中启动执行器；同一 run_id 已有存活线程时不重复启动。"""
        factory = self.run_factory
        if factory is None:
            return False
        with self._run_threads_lock:
            existing = self._run_threads.get(run_id)
            if existing is not None and existing.is_alive():
                return False

            def _runner() -> None:
                try:
                    factory(run_id, task, workspace)
                except Exception as exc:  # noqa: BLE001 - 后台执行异常必须落盘并结束线程
                    try:
                        self.get_store(run_id).append(
                            "run/error",
                            stage="system",
                            payload={"error": f"执行器异常: {type(exc).__name__}: {exc}"},
                        )
                    except EventStoreError:
                        pass
                finally:
                    with self._run_threads_lock:
                        self._run_threads.pop(run_id, None)

            thread = threading.Thread(
                target=_runner,
                name=f"strongback-run-{run_id}-{reason}",
                daemon=True,
            )
            self._run_threads[run_id] = thread
            thread.start()
        return True

    def resume_run(self, run_id: str) -> dict[str, Any]:
        try:
            store = self.get_store(run_id)
            if not store.events_path.exists():
                return {"ok": False, "error": f"Run not found: {run_id}"}
            state = store.rebuild_state()
        except EventStoreError as exc:
            return {"ok": False, "error": f"事件日志损坏，无法 resume: {exc}"}
        if state.is_terminal:
            return {"ok": False, "error": f"任务已在终态 ({state.status})，无法 resume"}
        start = next((event.payload for event in store.load_events() if event.kind == "run/start"), {})
        if start.get("mode") == "investigation":
            self._spawn_investigation(run_id)
            return {"ok": True, "run_id": run_id, "status": store.rebuild_state().status}
        task, workspace = self._run_task_and_workspace(store)
        if state.status == "WAITING_APPROVAL":
            # 挂起审批需由 /approve 唤醒原线程；若原线程已不存在则以新建线程恢复
            with self._run_threads_lock:
                alive = (self._run_threads.get(run_id) is not None)
            if not alive and self.run_factory is not None:
                self._spawn_run(run_id, task, workspace, reason="resume_waiting_approval")
                return {"ok": True, "run_id": run_id, "status": "WAITING_APPROVAL"}
            return {"ok": True, "run_id": run_id, "status": "WAITING_APPROVAL"}
        if state.current_stage is not None:
            store.append(
                "stage/retry",
                stage=state.current_stage,
                payload={"to_stage": state.current_stage, "reason": "resume_requested"},
            )
        if self.run_factory is not None and task:
            self._spawn_run(run_id, task, workspace, reason="resume_requested")
        new_state = store.rebuild_state()
        return {"ok": True, "run_id": run_id, "status": new_state.status}

    @staticmethod
    def _run_task_and_workspace(store: EventStore) -> tuple[str, str]:
        """从事件日志的 run/start 事件中读取任务描述与工作区，供续跑执行器使用。"""
        try:
            events = store.load_events()
        except EventStoreError:
            return "", ""
        for event in events:
            if event.kind == "run/start":
                payload = event.payload
                return str(payload.get("task", "")), str(payload.get("workspace", ""))
        return "", ""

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
        try:
            store = self.get_store(run_id)
            if not store.events_path.exists():
                return {"ok": False, "error": f"Run not found: {run_id}"}
            state = store.rebuild_state()
        except EventStoreError as exc:
            return {"ok": False, "error": f"事件日志损坏，无法提交审批: {exc}"}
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
        try:
            store = self.get_store(run_id)
            if not store.events_path.exists():
                return {"ok": False, "error": f"Run not found: {run_id}"}
            events = store.load_events(after_seq=after_seq)
            state = store.rebuild_state()
            return {
                "ok": True,
                "run_id": run_id,
                "events": [e.to_dict() for e in events],
                "diagnostic": store.rebuild_diagnostic_state().to_dict(),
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
    auto_run: bool = False,
    mcp_servers_path: Path | str | None = None,
    skills_root: Path | str | None = None,
    knowledge_dir: Path | str | None = None,
    knowledge_db: Path | str | None = None,
) -> int:
    """启动 Sidecar 服务并按契约向 stdout 打印单行 STRONGBACK_READY。

    ``auto_run=True``（或设置 ``STRONGBACK_SCRIPT`` 离线剧本）时，``POST /api/runs``
    会在后台线程执行四阶段流水线，高危工具通过 ``/api/runs/{id}/approve`` 挂起唤醒；
    ``mcp_servers_path`` 指向 ``mcp_servers.json`` 时启用 stdio MCP 外部工具。
    """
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
        skills_root=skills_root,
        knowledge_dir=knowledge_dir,
        knowledge_db=knowledge_db,
        mcp_servers_path=mcp_servers_path,
    )
    if auto_run or os.environ.get("STRONGBACK_SCRIPT"):
        # 延迟导入，避免 server 模块加载时引入 pipelines/tools 的循环依赖
        from strongback.pipelines import build_server_run_factory

        server.run_factory = build_server_run_factory(
            server,
            runs_root,
            skill_loader=server.skill_loader,
            knowledge_base=server.knowledge_base,
            mcp_configs=server.mcp_configs,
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
