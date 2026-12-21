"""Sidecar HTTP + SSE 服务、鉴权、审批唤醒、父进程回收与 CLI 集成测试。"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from strongback.cli import main as cli_main
from strongback.server import SidecarServer, is_process_alive
from strongback.store import EventStore


def _http_json(
    url: str,
    *,
    method: str = "GET",
    token: str | None = None,
    body: dict[str, Any] | None = None,
    raw_body: bytes | None = None,
) -> tuple[int, dict[str, Any]]:
    """发起本地 HTTP JSON 请求，返回 (状态码, 解析后的 JSON 字典)。"""
    headers: dict[str, str] = {}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    data: bytes | None = raw_body
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"

    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        return exc.code, json.loads(raw) if raw else {}


@pytest.fixture()
def sidecar(tmp_path: Path):
    """在随机空闲端口启动隔离的 SidecarServer 实例，测试结束自动停机回收。"""
    token = "test-secret-token-123"
    server = SidecarServer(
        host="127.0.0.1",
        port=0,
        token=token,
        runs_root=tmp_path / "runs",
        sse_poll_interval=0.02,
        parent_poll_interval=0.05,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield server, base_url, token
    finally:
        server.trigger_shutdown()
        thread.join(timeout=3)
        server.server_close()


def test_health_and_bearer_auth_guard(sidecar: tuple[SidecarServer, str, str]) -> None:
    """健康检查无需 Token；受保护端点缺失或错误 Token 返回 401。"""
    _server, base_url, token = sidecar

    status, health = _http_json(f"{base_url}/api/health")
    assert status == 200
    assert health["status"] == "ok"
    assert "version" in health
    assert "python_version" in health

    # 缺失与错误 Token 均应被拦截
    for bad_token in (None, "wrong-token"):
        code, err = _http_json(f"{base_url}/api/runs", token=bad_token)
        assert code == 401
        assert "Unauthorized" in err["error"]

        code_post, _ = _http_json(
            f"{base_url}/api/runs",
            method="POST",
            token=bad_token,
            body={"run_id": "r1", "task": "demo"},
        )
        assert code_post == 401

    # 合法 Token 访问 /api/capabilities 与 /api/runs 正常放行
    cap_code, caps = _http_json(f"{base_url}/api/capabilities", token=token)
    assert cap_code == 200
    assert caps["stages"] == ["issue_diagnosis", "coding", "review", "validation"]

    runs_code, runs_payload = _http_json(f"{base_url}/api/runs", token=token)
    assert runs_code == 200
    assert runs_payload["runs"] == []


def test_runs_lifecycle_validation_and_replay_resume(
    sidecar: tuple[SidecarServer, str, str],
) -> None:
    """验证创建、列表、重名拦截、非法输入校验、replay 与 resume 路由。"""
    server, base_url, token = sidecar

    # 非法 JSON 请求体与非法 run_id 拦截
    bad_json_code, _ = _http_json(
        f"{base_url}/api/runs",
        method="POST",
        token=token,
        raw_body=b"{not-json",
    )
    assert bad_json_code == 400

    bad_id_code, _ = _http_json(
        f"{base_url}/api/runs",
        method="POST",
        token=token,
        body={"run_id": "../escape", "task": "x"},
    )
    assert bad_id_code == 400

    # 创建新 Run
    code, created = _http_json(
        f"{base_url}/api/runs",
        method="POST",
        token=token,
        body={"run_id": "sb-001", "task": "fix zero division", "workspace": "demo"},
    )
    assert code == 201
    assert created == {"ok": True, "run_id": "sb-001", "status": "RUNNING"}

    # 重复创建同 run_id 返回 409
    dup_code, dup_body = _http_json(
        f"{base_url}/api/runs",
        method="POST",
        token=token,
        body={"run_id": "sb-001", "task": "dup"},
    )
    assert dup_code == 409
    assert dup_body["ok"] is False

    # 写入阶段事件并验证 replay（含 after_seq 增量）与 resume
    store = server.get_store("sb-001")
    store.append("stage/start", stage="issue_diagnosis", payload={})
    store.append("stage/end", stage="issue_diagnosis", payload={"status": "PASS", "contract": {"next_action": "edit"}})
    store.append("stage/start", stage="coding", payload={})

    rep_code, rep = _http_json(f"{base_url}/api/runs/sb-001/replay?after_seq=2", token=token)
    assert rep_code == 200
    assert rep["ok"] is True
    assert [e["seq"] for e in rep["events"]] == [3, 4]
    assert rep["state"]["completed_stages"] == ["issue_diagnosis"]
    assert rep["state"]["current_stage"] == "coding"

    res_code, res = _http_json(f"{base_url}/api/runs/sb-001/resume", method="POST", token=token)
    assert res_code == 200
    assert res["ok"] is True

    # 进入终态后禁止 resume
    store.append("run/finish", stage="system", payload={"status": "PASS"})
    term_code, term_body = _http_json(f"{base_url}/api/runs/sb-001/resume", method="POST", token=token)
    assert term_code == 400
    assert term_body["ok"] is False

    list_code, listing = _http_json(f"{base_url}/api/runs", token=token)
    assert list_code == 200
    assert len(listing["runs"]) == 1
    assert listing["runs"][0]["run_id"] == "sb-001"
    assert listing["runs"][0]["status"] == "PASS"


def test_sse_incremental_stream_and_approval_wakeup(
    sidecar: tuple[SidecarServer, str, str],
) -> None:
    """验证 SSE ?token= 鉴权、after_seq 补推，以及后台审批挂起与 HTTP 审批唤醒闭环。"""
    server, base_url, token = sidecar

    code, _ = _http_json(
        f"{base_url}/api/runs",
        method="POST",
        token=token,
        body={"run_id": "sb-apr", "task": "need approval"},
    )
    assert code == 201

    store = server.get_store("sb-apr")
    store.append("stage/start", stage="coding", payload={})

    worker_result: dict[str, Any] = {}
    worker_done = threading.Event()

    def worker() -> None:
        decision = server.request_approval(
            "sb-apr",
            stage="coding",
            tool="edit_file",
            args={"path": "src/calc.py"},
            approval_id="apr-42",
            timeout=5.0,
        )
        worker_result.update(decision)
        store.append("run/finish", stage="system", payload={"status": "PASS"})
        worker_done.set()

    worker_thread = threading.Thread(target=worker, daemon=True)
    worker_thread.start()

    # 从 after_seq=1 开始订阅 SSE（跳过 seq=1 的 run/start，应从 seq=2 开始收到）
    sse_url = f"{base_url}/api/runs/sb-apr/events?after_seq=1&token={token}"
    received_events: list[dict[str, Any]] = []
    got_done_event = False
    approved_sent = False

    with urllib.request.urlopen(sse_url, timeout=6) as resp:
        assert resp.status == 200
        assert "text/event-stream" in resp.headers.get("Content-Type", "")
        current_event_name: str | None = None
        for raw_line in resp:
            line = raw_line.decode("utf-8").rstrip("\r\n")
            if line.startswith("event:"):
                current_event_name = line[6:].strip()
            elif line.startswith("data:"):
                payload = json.loads(line[5:].strip())
                if current_event_name == "done":
                    got_done_event = True
                    break
                received_events.append(payload)
                if payload.get("kind") == "approval/requested" and not approved_sent:
                    approved_sent = True
                    apr_code, apr_body = _http_json(
                        f"{base_url}/api/runs/sb-apr/approve",
                        method="POST",
                        token=token,
                        body={
                            "approval_id": "apr-42",
                            "approved": True,
                            "reason": "diff looks safe",
                        },
                    )
                    assert apr_code == 200
                    assert apr_body["ok"] is True
                    assert apr_body["approved"] is True
            elif line == "":
                current_event_name = None

    assert worker_done.wait(timeout=3)
    worker_thread.join(timeout=2)

    assert got_done_event is True
    assert worker_result["approval_id"] == "apr-42"
    assert worker_result["approved"] is True
    assert worker_result["decision"] == "APPROVED"
    assert worker_result["reason"] == "diff looks safe"

    kinds = [ev["kind"] for ev in received_events]
    seqs = [ev["seq"] for ev in received_events]
    assert seqs[0] == 2
    assert kinds == ["stage/start", "approval/requested", "approval/resolved", "run/finish"]


def test_sidecar_subprocess_handshake_and_shutdown(tmp_path: Path) -> None:
    """真实子进程启动 `python -m strongback serve --port 0`，验证 STRONGBACK_READY 与优雅停机。"""
    token = "subproc-token-xyz"
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    env["STRONGBACK_TOKEN"] = token

    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "strongback",
            "serve",
            "--port",
            "0",
            "--runs-dir",
            str(tmp_path / "runs"),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        assert proc.stdout is not None
        ready_line = proc.stdout.readline().strip()
        match = re.match(r"^STRONGBACK_READY (\{.*\})$", ready_line)
        assert match is not None, f"首行握手格式不符: {ready_line!r}"
        info = json.loads(match.group(1))
        assert isinstance(info["port"], int) and info["port"] > 0
        # Windows venv 启动器会派生实际解释器子进程，校验进程存活并与 /api/health 返回 PID 一致
        assert isinstance(info["pid"], int) and info["pid"] > 0
        assert is_process_alive(info["pid"]) is True

        base_url = f"http://127.0.0.1:{info['port']}"
        status, health = _http_json(f"{base_url}/api/health")
        assert status == 200 and health["status"] == "ok"
        assert health["pid"] == info["pid"]

        unauth_code, _ = _http_json(f"{base_url}/api/shutdown", method="POST")
        assert unauth_code == 401

        shut_code, shut_body = _http_json(f"{base_url}/api/shutdown", method="POST", token=token)
        assert shut_code == 200 and shut_body["ok"] is True

        exit_code = proc.wait(timeout=5)
        assert exit_code == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=3)


def test_sidecar_exits_when_parent_pid_dies(tmp_path: Path) -> None:
    """验证 --parent-pid 指定的父进程退出后，Sidecar 自动回收防止僵尸进程。"""
    dummy_parent = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.4)"])
    parent_pid = dummy_parent.pid
    assert is_process_alive(parent_pid) is True

    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    env["STRONGBACK_TOKEN"] = "parent-watch-token"

    sidecar_proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "strongback",
            "serve",
            "--port",
            "0",
            "--parent-pid",
            str(parent_pid),
            "--runs-dir",
            str(tmp_path / "runs"),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        assert sidecar_proc.stdout is not None
        ready_line = sidecar_proc.stdout.readline().strip()
        assert ready_line.startswith("STRONGBACK_READY ")

        dummy_parent.wait(timeout=5)
        # 等待 Sidecar 守护线程检测到父进程退出并自我回收
        exit_code = sidecar_proc.wait(timeout=5)
        assert exit_code == 0
    finally:
        if dummy_parent.poll() is None:
            dummy_parent.kill()
        if sidecar_proc.poll() is None:
            sidecar_proc.kill()
            sidecar_proc.wait(timeout=3)


def test_cli_trace_replay_and_resume_offline(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """验证 CLI 的 trace / replay / resume 子命令可离线从 events.jsonl 运行。"""
    runs_dir = tmp_path / "runs"
    store = EventStore(runs_dir / "cli-001", run_id="cli-001")
    store.append("run/start", stage="system", payload={"task": "offline demo"})
    store.append("stage/start", stage="issue_diagnosis", payload={})
    store.append("stage/end", stage="issue_diagnosis", payload={"status": "PASS", "contract": {"next_action": "fix"}})
    store.append("stage/start", stage="coding", payload={})

    assert cli_main(["trace", "--run-id", "cli-001", "--runs-dir", str(runs_dir), "--json"]) == 0
    trace_out = json.loads(capsys.readouterr().out)
    assert len(trace_out) == 4

    assert cli_main(["replay", "--run-id", "cli-001", "--runs-dir", str(runs_dir), "--json"]) == 0
    replay_out = json.loads(capsys.readouterr().out)
    assert replay_out["offline_replay"] is True
    assert replay_out["model_calls"] == 0
    assert replay_out["state"]["completed_stages"] == ["issue_diagnosis"]

    assert cli_main(["resume", "--run-id", "cli-001", "--runs-dir", str(runs_dir), "--json"]) == 0
    resume_out = json.loads(capsys.readouterr().out)
    assert resume_out["status"] == "RUNNING"
    assert resume_out["current_stage"] == "coding"
    assert resume_out["last_seq"] == 5

    # 不存在的 run_id 返回非 0 退出码
    assert cli_main(["replay", "--run-id", "missing", "--runs-dir", str(runs_dir)]) == 1
    capsys.readouterr()
