"""Sidecar HTTP + SSE 服务、鉴权、审批唤醒、父进程回收与 CLI 集成测试。"""

from __future__ import annotations

import json
import os
import re
import shutil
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
from strongback.domain import Incident, TimeRange
from strongback.model import ScriptedModel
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


def test_replay_serves_versioned_diagnostic_events(
    sidecar: tuple[SidecarServer, str, str],
) -> None:
    """现有 Replay 路由透明返回新诊断事件，保持旧运行态响应结构。"""
    server, base_url, token = sidecar
    store = server.get_store("diagnostic-replay")
    store.append("run/start")
    incident = Incident(
        incident_id="inc-1", title="请求超时", environment="staging", service="orders",
        time_range=TimeRange(start="2026-12-24T10:00:00+08:00", end="2026-12-24T10:05:00+08:00"),
        symptoms=["HTTP 504"],
    )
    store.append("incident/created", "incident_intake", {"incident": incident.to_dict()})
    before = store.events_path.read_bytes()
    code, replay = _http_json(f"{base_url}/api/runs/diagnostic-replay/replay?after_seq=1", token=token)
    assert code == 200
    assert replay["ok"] is True
    assert len(replay["events"]) == 1
    assert replay["events"][0]["schema_version"] == 1
    assert replay["events"][0]["payload"]["incident"] == incident.to_dict()
    assert replay["state"]["last_seq"] == 2
    assert replay["diagnostic"]["incident"] == incident.to_dict()
    assert replay["diagnostic"]["last_seq"] == 2
    assert store.events_path.read_bytes() == before


def test_replay_diagnostic_snapshot_survives_empty_incremental_events(
    sidecar: tuple[SidecarServer, str, str],
) -> None:
    """事件增量为空时，完整调查投影仍可独立展示。"""
    from examples.mock_investigation import build_demo
    from strongback.investigation import InvestigationRunner

    server, base_url, token = sidecar
    plan, model, connectors = build_demo()
    store = server.get_store("complete-investigation")
    expected = InvestigationRunner(store, model, connectors).execute(plan)
    before = store.events_path.read_bytes()
    code, replay = _http_json(f"{base_url}/api/runs/complete-investigation/replay?after_seq=9999", token=token)
    assert code == 200 and replay["ok"]
    assert replay["events"] == []
    assert replay["diagnostic"] == expected.to_dict()
    assert all(item["stats"]["elapsed_ms"] >= 0 for item in replay["diagnostic"]["observations"].values())
    assert replay["diagnostic"]["validation_result"]["status"] == "PASS"
    assert store.events_path.read_bytes() == before
    assert model.call_count == 1


def test_create_local_investigation_over_http_and_replay(
    sidecar: tuple[SidecarServer, str, str],
) -> None:
    server, base_url, token = sidecar
    workspace = Path(__file__).resolve().parents[1] / "examples" / "local_incident"
    payload = {"mode": "investigation", "run_id": "http-local", "workspace": str(workspace),
               "plan": "plan.json", "sources": "sources.json", "script": "analysis.json"}
    code, created = _http_json(f"{base_url}/api/runs", method="POST", token=token, body=payload)
    assert code == 201 and created["ok"]
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        state = server.get_store("http-local").rebuild_state()
        if state.is_terminal:
            break
        time.sleep(0.02)
    assert state.status == "PASS"
    replay_code, replay = _http_json(f"{base_url}/api/runs/http-local/replay", token=token)
    assert replay_code == 200 and replay["diagnostic"]["validation_result"]["status"] == "PASS"
    assert replay["diagnostic"]["evidence"]["log-count-errors-before"]["content"]["count"] == 2
    duplicate_code, duplicate = _http_json(f"{base_url}/api/runs", method="POST", token=token, body=payload)
    assert duplicate_code == 400 and not duplicate["ok"]
    denied_code, _ = _http_json(f"{base_url}/api/runs", method="POST", token=token, body=payload | {"run_id": "denied", "plan": "../outside.json"})
    assert denied_code == 400
    assert not (server.runs_root / "denied" / "events.jsonl").exists()


def test_resume_local_investigation_from_saved_root_contract(
    sidecar: tuple[SidecarServer, str, str], tmp_path: Path,
) -> None:
    """模拟根因契约落盘后进程中断，经 HTTP 恢复时不重复查询。"""
    from strongback.investigation import InvestigationPlan, InvestigationRunner
    from strongback.local_connectors import LocalConnectorConfig, build_local_connectors
    from strongback.pipelines import load_scripted_model_from_file
    from strongback.tools import Workspace

    server, base_url, token = sidecar
    root = Path(__file__).resolve().parents[1] / "examples" / "local_incident"
    workspace = Workspace(root)
    plan = InvestigationPlan.model_validate_json((root / "plan.json").read_text(encoding="utf-8"))
    sources = LocalConnectorConfig.model_validate_json((root / "sources.json").read_text(encoding="utf-8"))
    complete = EventStore(tmp_path / "completed-http-source")
    complete.append("run/start", payload={
        "mode": "investigation", "task": plan.incident.title, "workspace": str(root),
        "investigation_plan": plan.to_dict(), "local_sources": sources.to_dict(), "analysis_script": "analysis.json",
    })
    InvestigationRunner(complete, load_scripted_model_from_file(root / "analysis.json"), build_local_connectors(workspace, sources)).execute(plan)
    events = complete.load_events()
    cut = next(event.seq for event in events if event.kind == "stage/end" and event.stage == "root_cause_analysis")
    directory = server.runs_root / "resume-local"
    directory.mkdir()
    (directory / "events.jsonl").write_text("".join(json.dumps(event.to_dict()) + "\n" for event in events[:cut]), encoding="utf-8")
    code, result = _http_json(f"{base_url}/api/runs/resume-local/resume", method="POST", token=token, body={})
    assert code == 200 and result["ok"]
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        runtime = server.get_store("resume-local").rebuild_state()
        if runtime.is_terminal:
            break
        time.sleep(0.02)
    assert runtime.status == "PASS"
    resumed = server.get_store("resume-local").load_events()
    assert len([event for event in resumed if event.kind == "model/reply"]) == 1
    assert len([event for event in resumed if event.kind == "evidence/query"]) == 3
    assert len([event for event in resumed if event.kind == "diagnosis/proposed"]) == 1


@pytest.mark.parametrize("kind,registration", [
    ("mysql", {"source_name": "private-db", "user": "reader", "password_env": "UNSET_TEST_PASSWORD"}),
    ("redis", {"source_name": "cache"}),
    ("kafka", {"source_name": "events", "bootstrap_servers": ["localhost:9092"]}),
    ("loki", {"source_name": "orders", "origin": "https://logs.invalid", "labels": {"app": "orders"}}),
    ("nacos", {"source_name": "orders", "origin": "https://config.invalid", "data_id": "a.json", "fields": ["limit"]}),
])
def test_desktop_investigation_rejects_remote_registration_without_network(
    sidecar: tuple[SidecarServer, str, str], tmp_path: Path,
    kind: str, registration: dict[str, object],
) -> None:
    server, base_url, token = sidecar
    source = Path(__file__).resolve().parents[1] / "examples" / "local_incident"
    workspace = tmp_path / "desktop-workspace"
    shutil.copytree(source, workspace)
    sources = json.loads((workspace / "sources.json").read_text(encoding="utf-8"))
    sources[kind] = registration
    (workspace / "sources.json").write_text(json.dumps(sources), encoding="utf-8")
    payload = {"mode": "investigation", "run_id": "no-remote", "workspace": str(workspace),
               "plan": "plan.json", "sources": "sources.json", "script": "analysis.json"}
    code, result = _http_json(f"{base_url}/api/runs", method="POST", token=token, body=payload)
    assert code == 400 and not result["ok"]
    assert not (server.runs_root / "no-remote" / "events.jsonl").exists()


def test_resume_rejects_remote_registration_before_building_connectors(
    sidecar: tuple[SidecarServer, str, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """恢复从保存的登记校验，不允许通过已有事件启动远程连接器。"""
    server, base_url, token = sidecar
    root = Path(__file__).resolve().parents[1] / "examples" / "local_incident"
    store = server.get_store("resume-remote")
    store.append("run/start", payload={
        "mode": "investigation", "task": "测试", "workspace": str(root),
        "investigation_plan": json.loads((root / "plan.json").read_text(encoding="utf-8")),
        "local_sources": {"loki": {"source_name": "orders", "origin": "https://logs.invalid",
                                   "labels": {"app": "orders"}}}, "analysis_script": "analysis.json",
    })
    called = threading.Event()
    monkeypatch.setattr("strongback.local_connectors.build_local_connectors", lambda *_: called.set())
    code, result = _http_json(f"{base_url}/api/runs/resume-remote/resume", method="POST", token=token, body={})
    assert code == 200 and result["ok"]
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not store.rebuild_state().is_terminal:
        time.sleep(0.02)
    assert [event.kind for event in store.load_events()] == ["run/start", "run/error"]
    assert not called.is_set()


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


def test_capabilities_exposes_skills_catalog_and_knowledge_stats(
    sidecar: tuple[SidecarServer, str, str],
) -> None:
    """验证 /api/capabilities 返回 Skills Catalog（不含正文）与知识库统计。"""
    _server, base_url, token = sidecar

    code, caps = _http_json(f"{base_url}/api/capabilities", token=token)
    assert code == 200
    assert "skills_two_stage" in caps["features"]
    assert "fts5_knowledge" in caps["features"]

    skill_names = [item["name"] for item in caps["skills"]]
    assert skill_names == ["code-review", "env-build-doctor", "traceback-diagnose"]
    for item in caps["skills"]:
        assert set(item.keys()) == {"name", "description", "stages"}
    serialized = json.dumps(caps, ensure_ascii=False)
    assert "从下往上读栈" not in serialized
    assert "本阶段只读" not in serialized

    assert caps["knowledge"]["documents"] == 4
    assert "python-exceptions-and-tracebacks" in caps["knowledge"]["doc_ids"]
    assert caps["mcp_servers"] == []


def test_knowledge_search_endpoint_and_validation(
    sidecar: tuple[SidecarServer, str, str],
    tmp_path: Path,
) -> None:
    """验证 GET /api/knowledge/search 的鉴权、BM25 命中、source 返回与参数校验。"""
    _server, base_url, token = sidecar
    isolated_db = tmp_path / "sidecar-kb.db"
    _server.knowledge_base.db_path = isolated_db

    code, err = _http_json(f"{base_url}/api/knowledge/search?q=git+diff")
    assert code == 401

    code, payload = _http_json(
        f"{base_url}/api/knowledge/search?q=git+diff+--staged&k=2",
        token=token,
    )
    assert code == 200
    assert payload["ok"] is True
    assert payload["hits"]
    assert len(payload["hits"]) <= 2
    top = payload["hits"][0]
    assert top["doc_id"] == "git-diff-and-safe-directory"
    assert top["source"].startswith("https://")
    assert top["snippet"]

    code, payload = _http_json(f"{base_url}/api/knowledge/search?q=zzzzqqqxyz", token=token)
    assert code == 200
    assert payload["hits"] == []

    bad_k, _ = _http_json(f"{base_url}/api/knowledge/search?q=git&k=abc", token=token)
    assert bad_k == 400
    neg_k, _ = _http_json(f"{base_url}/api/knowledge/search?q=git&k=0", token=token)
    assert neg_k == 400


def test_corrupt_run_log_degrades_gracefully_across_endpoints(
    sidecar: tuple[SidecarServer, str, str],
) -> None:
    """单个损坏的 events.jsonl 不应拖垮列表/回放/SSE/审批接口，而是返回结构化错误。"""
    server, base_url, token = sidecar
    run_dir = server.runs_root / "corrupt-run"
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "events.jsonl").write_text(
        '{"seq":1,"ts":"2026-12-22T00:00:00+08:00","kind":"run/start","stage":"system","payload":{}}\n'
        "{bad json\n",
        encoding="utf-8",
    )
    # 同时写入一个健康 Run，验证不会被损坏 Run 连带影响
    healthy = EventStore(server.runs_root / "healthy-run", run_id="healthy-run")
    healthy.append("run/start", stage="system", payload={"task": "ok"})

    code, listing = _http_json(f"{base_url}/api/runs", token=token)
    assert code == 200
    by_id = {item["run_id"]: item for item in listing["runs"]}
    assert by_id["healthy-run"]["status"] == "RUNNING"
    assert by_id["corrupt-run"]["status"] == "CORRUPT"
    assert "error" in by_id["corrupt-run"]

    code, replay = _http_json(f"{base_url}/api/runs/corrupt-run/replay", token=token)
    assert code == 404
    assert replay["ok"] is False
    assert "损坏" in replay["error"] or "解析失败" in replay["error"] or "不连续" in replay["error"] or replay["error"]

    code, events_resp = _http_json(f"{base_url}/api/runs/corrupt-run/events", token=token)
    assert code == 409
    assert events_resp["ok"] is False

    code, resume_resp = _http_json(
        f"{base_url}/api/runs/corrupt-run/resume", method="POST", token=token, body={}
    )
    assert code == 400
    assert resume_resp["ok"] is False

    code, approve_resp = _http_json(
        f"{base_url}/api/runs/corrupt-run/approve",
        method="POST",
        token=token,
        body={"approved": True},
    )
    assert code == 404
    assert approve_resp["ok"] is False


def test_server_auto_run_pipeline_with_http_approval(
    tmp_path: Path,
) -> None:
    """Sidecar 自动执行四阶段流水线：高危工具挂起，POST /approve 放行后收敛为 PASS。"""
    from strongback.pipelines import build_server_run_factory
    from strongback.store import EventStore

    demo = Path(__file__).resolve().parents[1] / "examples" / "demo_py_workspace"
    workdir = tmp_path / "demo"
    shutil.copytree(demo, workdir)
    runs_root = tmp_path / "runs"

    token = "auto-run-token"
    server = SidecarServer(
        host="127.0.0.1",
        port=0,
        token=token,
        runs_root=runs_root,
        sse_poll_interval=0.02,
        parent_poll_interval=0.05,
    )
    model = ScriptedModel(
        [
            json.dumps(
                {
                    "hypotheses": ["safe_divide 未处理除零"],
                    "evidence": ["calc.py:7"],
                    "next_action": "增加除零保护",
                },
                ensure_ascii=False,
            ),
            {
                "text": "修复",
                "tool_calls": [
                    {
                        "name": "edit_file",
                        "arguments": {
                            "path": "calc.py",
                            "old_string": "    return numerator / denominator",
                            "new_string": "    if denominator == 0:\n        return 0.0\n    return numerator / denominator",
                        },
                        "call_id": "e1",
                    }
                ],
            },
            json.dumps(
                {"modified_files": ["calc.py"], "patch_summary": "增加除零保护"},
                ensure_ascii=False,
            ),
            json.dumps(
                {
                    "checks": [
                        {"status": "PASS", "file_line": "calc.py:7", "issue": "无", "fix": "无需"}
                    ]
                },
                ensure_ascii=False,
            ),
            json.dumps(
                {"command": "python -m pytest -q", "exit_code": 0, "failed_cases": []},
                ensure_ascii=False,
            ),
        ]
    )
    server.run_factory = build_server_run_factory(
        server,
        runs_root,
        skill_loader=server.skill_loader,
        knowledge_base=server.knowledge_base,
        model=model,
        approval_timeout=10.0,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        code, created = _http_json(
            f"{base_url}/api/runs",
            method="POST",
            token=token,
            body={"run_id": "auto-001", "task": "修复 safe_divide 除零缺陷", "workspace": str(workdir)},
        )
        assert code == 201

        store = server.get_store("auto-001")
        deadline = time.time() + 5
        approved = False
        while time.time() < deadline:
            try:
                state = store.rebuild_state()
            except Exception:
                time.sleep(0.02)
                continue
            if state.pending_approval and not approved:
                approved = True
                apr_code, apr_body = _http_json(
                    f"{base_url}/api/runs/auto-001/approve",
                    method="POST",
                    token=token,
                    body={"approved": True, "reason": "ok"},
                )
                assert apr_code == 200 and apr_body["approved"] is True
            if state.is_terminal:
                break
            time.sleep(0.02)

        # 等待后台线程收尾
        for _ in range(200):
            final_state = EventStore(runs_root / "auto-001", run_id="auto-001").rebuild_state()
            if final_state.is_terminal and final_state.last_seq >= 1:
                break
            time.sleep(0.02)

        final_state = EventStore(runs_root / "auto-001", run_id="auto-001").rebuild_state()
        assert approved is True
        assert final_state.status == "PASS", final_state
        assert final_state.completed_stages == [
            "issue_diagnosis",
            "coding",
            "review",
            "validation",
        ]
        assert "if denominator == 0:" in (workdir / "calc.py").read_text(encoding="utf-8")
    finally:
        server.trigger_shutdown()
        thread.join(timeout=3)
        server.server_close()


def test_capabilities_exposes_mcp_servers(tmp_path: Path) -> None:
    """配置 --mcp-config 后 capabilities 返回 MCP Server 名称与访问级别。"""
    cfg = tmp_path / "mcp_servers.json"
    cfg.write_text(
        json.dumps([{"name": "mock", "command": "python", "args": ["-m", "strongback.mock_mcp_server"]}]),
        encoding="utf-8",
    )
    server = SidecarServer(
        host="127.0.0.1",
        port=0,
        token="mcp-token",
        runs_root=tmp_path / "runs",
        mcp_servers_path=cfg,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        code, caps = _http_json(f"{base_url}/api/capabilities", token="mcp-token")
        assert code == 200
        assert caps["mcp_servers"] == ["mock"]
        assert caps["mcp_server_details"] == [{"name": "mock", "access": "read", "command": "python"}]
        assert "mcp_stdio" in caps["features"]
        assert caps["tools"]["mcp_enabled"] is True

        bad_cfg = tmp_path / "bad_mcp.json"
        bad_cfg.write_text(json.dumps([{"name": "x", "command": "python", "access": "admin"}]), encoding="utf-8")
        bad_server = SidecarServer(
            host="127.0.0.1",
            port=0,
            token="mcp-token",
            runs_root=tmp_path / "runs2",
            mcp_servers_path=bad_cfg,
        )
        assert bad_server.mcp_configs == []
        assert bad_server.mcp_config_error is not None
        bad_server.server_close()
    finally:
        server.trigger_shutdown()
        thread.join(timeout=3)
        server.server_close()


def test_server_auto_run_uses_mcp_tools(tmp_path: Path) -> None:
    """Sidecar 自动执行时接入 stdio MCP Server，模型可调用 mcp.mock.get_issue 并落盘事件。"""
    from strongback.mcp_client import MCPServerConfig
    from strongback.pipelines import build_server_run_factory

    demo = Path(__file__).resolve().parents[1] / "examples" / "demo_py_workspace"
    workdir = tmp_path / "demo"
    shutil.copytree(demo, workdir)
    runs_root = tmp_path / "runs"
    token = "mcp-run-token"

    server = SidecarServer(
        host="127.0.0.1",
        port=0,
        token=token,
        runs_root=runs_root,
        sse_poll_interval=0.02,
    )
    cfg = MCPServerConfig.from_dict(
        {
            "name": "mock",
            "command": sys.executable,
            "args": ["-m", "strongback.mock_mcp_server"],
            "env": {"PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"), "PYTHONUTF8": "1"},
            "access": "read",
        }
    )
    model = ScriptedModel(
        [
            {
                "text": "先查工单",
                "tool_calls": [
                    {"name": "mcp.mock.get_issue", "arguments": {"issue_id": "ISSUE-42"}, "call_id": "m1"}
                ],
            },
            json.dumps(
                {
                    "hypotheses": ["safe_divide 未处理除零"],
                    "evidence": ["calc.py:7"],
                    "next_action": "修复",
                },
                ensure_ascii=False,
            ),
            json.dumps({"modified_files": ["calc.py"], "patch_summary": "无需改动"}, ensure_ascii=False),
            json.dumps(
                {"checks": [{"status": "PASS", "file_line": "calc.py:7", "issue": "无", "fix": "无"}]},
                ensure_ascii=False,
            ),
            json.dumps(
                {"command": "python -m pytest -q", "exit_code": 0, "failed_cases": []},
                ensure_ascii=False,
            ),
        ]
    )
    server.run_factory = build_server_run_factory(
        server,
        runs_root,
        skill_loader=server.skill_loader,
        knowledge_base=server.knowledge_base,
        model=model,
        mcp_configs=[cfg],
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        code, _ = _http_json(
            f"{base_url}/api/runs",
            method="POST",
            token=token,
            body={"run_id": "mcp-001", "task": "排查并修复除零", "workspace": str(workdir)},
        )
        assert code == 201
        deadline = time.time() + 8
        final_state = None
        while time.time() < deadline:
            final_state = EventStore(runs_root / "mcp-001", run_id="mcp-001").rebuild_state()
            if final_state.is_terminal:
                break
            time.sleep(0.05)
        assert final_state is not None and final_state.status == "PASS", final_state

        events = EventStore(runs_root / "mcp-001", run_id="mcp-001").load_events()
        calls = [e.payload for e in events if e.kind == "tool/call"]
        assert calls[0]["tool"] == "mcp.mock.get_issue"
        results = [e.payload for e in events if e.kind == "tool/result"]
        assert results[0]["ok"] is True
        assert "ZeroDivisionError" in results[0]["result"]["text"]
    finally:
        server.trigger_shutdown()
        thread.join(timeout=3)
        server.server_close()
