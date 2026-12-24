"""Loki、Nacos 只读查询、CLI 调查和 Replay，HTTP 全部在进程内模拟。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from strongback.cli import main
from strongback.connectors import ConnectorObservation, ConnectorQuery, collect_evidence
from strongback.diagnostics import DiagnosticState, ValidationPlan, evaluate_validation
from strongback.local_connectors import LocalConnectorConfig
from strongback.remote_connectors import LokiConnector, LokiSourceConfig, NacosConnector, NacosSourceConfig

LOKI = {"source_name": "orders", "origin": "https://logs.invalid", "labels": {"app": "orders"}}
NACOS = {"source_name": "cfg", "origin": "https://cfg.invalid:8848", "data_id": "orders.json",
         "fields": ["pool.max", "enabled"], "tenant": "test"}
WINDOW = {"start": "2026-01-01T00:00:00Z", "end": "2026-01-01T00:00:01Z"}
START = 1767225600000000000


def _request(**updates: Any) -> ConnectorQuery:
    return ConnectorQuery.model_validate({"query_id": "before", "source_name": "orders", "source_type": "logs",
                                          "query_type": "loki.search", "query_scope": {}, "time_range": WINDOW} | updates)


def _snapshot(**updates: Any) -> ConnectorQuery:
    now = datetime.now(timezone.utc)
    return _request(**({"time_range": {"start": now - timedelta(minutes=1), "end": now + timedelta(minutes=1)},
                        "query_type": "nacos.snapshot", "source_type": "config", "source_name": "cfg"} | updates))


def _response(*rows: list[Any]) -> dict[str, Any]:
    return {"status": "success", "data": {"resultType": "streams", "result": [
        {"stream": {"app": "orders", "private": "hidden-label"}, "values": list(rows)},
    ]}}


def _loki(handler: Any, request: ConnectorQuery | None = None, *, budget: int = 65536,
          **options: Any) -> ConnectorObservation:
    connector = LokiConnector(LokiSourceConfig.model_validate(LOKI | options), budget,
                              transport=httpx.MockTransport(handler))
    return asyncio.run(collect_evidence(connector, request or _request()))


@pytest.mark.parametrize("origin", ["http://test.invalid", "https://a:b@test.invalid", "https://a.invalid/unsafe",
                                    "https://a.invalid?url=test", "https://a.invalid#x", "https://a.invalid:99999"])
def test_https_origin_only(origin: str) -> None:
    with pytest.raises(ValidationError):
        LokiSourceConfig.model_validate(LOKI | {"origin": origin})


@pytest.mark.parametrize("source", [LOKI | {"labels": {}}, LOKI | {"labels": {"x=": "bad"}},
                                    LOKI | {"labels": {"password": "bad"}}, LOKI | {"token": "bad"},
                                    NACOS | {"fields": ["app.secret"]}, NACOS | {"fields": ["a", "a"]}])
def test_invalid_registration(source: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        LocalConnectorConfig.model_validate({"loki" if "labels" in source else "nacos": source})


def test_fixed_api_path_is_used():
    paths = []
    result = _loki(lambda request: paths.append(request.url.path) or httpx.Response(
        200, json=_response([str(START), "line"])))
    assert result.ok and paths == ["/loki/api/v1/query_range"]


def test_loki_query_escaping_order_and_redaction(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STRONGBACK_LOKI_TOKEN", "test-only-credential")
    keyword = 'timeout" | json |="中'
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=_response(
            [str(START + 10**9), keyword + ' password="hidden-value"', {"extra": "hidden-extra"}],
            [str(START + 1), keyword + " Authorization: Basic hidden-basic"],
        ))

    result = _loki(handler, _request(query_scope={"keyword": keyword}, max_results=2), use_bearer=True)
    assert result.ok and result.stats.evidence_count == 2
    req, = requests
    assert req.method == "GET" and req.url.path == "/loki/api/v1/query_range"
    assert req.headers["authorization"] == "Bearer test-only-credential"
    assert req.headers["accept-encoding"] == "identity"
    assert dict(req.url.params) == {"query": '{app="orders"} |= ' + json.dumps(keyword, ensure_ascii=False),
                                    "start": str(START), "end": str(START + 10**9 + 1), "direction": "forward", "limit": "3"}
    assert result.evidence[0].content["timestamp_ns"] == str(START + 1)
    assert "hidden-" not in result.model_dump_json() and "test-only-credential" not in result.model_dump_json()
    assert "logs.invalid" not in result.model_dump_json()


@pytest.mark.parametrize("updates", [{"source_name": "another"}, {"query_type": "loki.push"},
                                      {"source_type": "config"}, {"query_scope": {"query": "raw"}},
                                      {"query_scope": {"keyword": None}}, {"query_scope": {"keyword": "a\nb"}}])
def test_loki_acl_before_transport(updates: dict[str, Any]) -> None:
    result = _loki(lambda _: pytest.fail("不应发送请求"), _request(**updates))
    assert result.error.code == "PERMISSION_DENIED"


def test_structured_and_plain_log_redaction() -> None:
    lines = [r'{"pass\u0077ord":{"nested":"hidden-object"},"ok":true}',
             '[{"secret":["hidden-array"]}]', '{"password":"hidden-invalid', '[ERROR] timeout token=hidden-text']
    body = _response(*[[str(START + i), line] for i, line in enumerate(lines)])
    result = _loki(lambda _: httpx.Response(200, json=body))
    assert result.ok and "hidden-" not in result.model_dump_json()
    assert json.loads(result.evidence[0].content["message"])["ok"] is True
    assert result.evidence[-1].content["message"].startswith("[ERROR] timeout")


def test_unfinished_window_cannot_report_zero() -> None:
    future = datetime.now(timezone.utc) + timedelta(days=1)
    request = _request(query_type="loki.count", time_range={"start": WINDOW["start"], "end": future})
    result = _loki(lambda _: pytest.fail("不应查询未来窗口"), request)
    assert result.error.code == "PERMISSION_DENIED" and not result.evidence


def test_missing_token_does_not_fall_back_to_anonymous(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("STRONGBACK_LOKI_TOKEN", raising=False)
    result = _loki(lambda _: pytest.fail("不应发送请求"), use_bearer=True)
    assert result.error.code == "PERMISSION_DENIED"


@pytest.mark.parametrize("code,expected", [(401, "PERMISSION_DENIED"), (403, "PERMISSION_DENIED"),
                                           (504, "TIMEOUT"), (302, "QUERY_FAILED"), (500, "QUERY_FAILED")])
def test_remote_failure_no_redirect_or_error_body(code: int, expected: str) -> None:
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(code, text="hidden-error", headers={"location": "https://other.invalid/"})

    result = _loki(handler)
    assert len(calls) == 1 and result.error.code == expected
    assert not result.evidence and not result.stats.result_bytes and "hidden-error" not in result.model_dump_json()


@pytest.mark.parametrize("body", [_response([str(START - 1), "a"]), _response([str(START + 10**9 + 1), "a"]),
                                  _response([str(START), 42]), _response([str(START), "b"]),
                                  _response() | {"warnings": ["partial"]}, {"status": "error"},
                                  {"status": "success", "data": {"resultType": "streams", "result": [
                                      {"stream": {"app": "other"}, "values": []}]}}])
def test_loki_refuses_unverified_streams(body: dict[str, Any]) -> None:
    result = _loki(lambda _: httpx.Response(200, json=body), _request(query_scope={"keyword": "a"}))
    assert result.error.code == "QUERY_FAILED" and not result.evidence


def test_search_count_and_byte_budgets() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_response([str(START), "a"], [str(START), "b"]))

    count = _request(query_type="loki.count", max_results=1)
    assert _loki(handler, count).evidence[0].content["count"] == 2
    assert _loki(lambda _: httpx.Response(200, json=_response()), count).evidence[0].content["count"] == 0
    for result in (_loki(handler, count, max_entries=1), _loki(handler, _request(max_results=1)),
                   _loki(handler, budget=8), _loki(handler, _request(max_bytes=8))):
        assert result.error.code == "RESULT_TOO_LARGE" and not result.evidence


def test_stream_aborts_on_budget_and_closes() -> None:
    closed = []

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b"123"
            yield b"45"
            pytest.fail("超限后不得读取下一块")

        async def aclose(self) -> None:
            closed.append(True)

    result = _loki(lambda _: httpx.Response(200, stream=Stream()), budget=4)
    assert result.error.code == "RESULT_TOO_LARGE" and closed


def test_timeout_and_task_cancellation() -> None:
    def timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("hidden-detail")

    assert _loki(timeout).error.code == "TIMEOUT"
    stopped = []

    async def cancel() -> None:
        started = asyncio.Event()

        async def handler(request: httpx.Request) -> httpx.Response:
            started.set()
            try:
                await asyncio.Future()
            finally:
                stopped.append(True)

        connector = LokiConnector(LokiSourceConfig.model_validate(LOKI), 1024, transport=httpx.MockTransport(handler))
        task = asyncio.create_task(collect_evidence(connector, _request()))
        await asyncio.wait_for(started.wait(), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(cancel())
    assert stopped


def test_nacos_allowlist_only_and_current_window(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STRONGBACK_NACOS_TOKEN", "fake-test")
    requests = []

    def handler(req: httpx.Request) -> httpx.Response:
        requests.append(req)
        return httpx.Response(200, json={"pool.max": 3, "enabled": False, "password": "hidden", "extra": 123})

    source = NacosSourceConfig.model_validate(NACOS | {"use_bearer": True})
    connector = NacosConnector(source, 65536, transport=httpx.MockTransport(handler))
    for change in ({"time_range": {"start": "2000-01-01T00:00:00Z", "end": "2000-01-01T00:00:01Z"}},
                   {"query_scope": {"dataId": "other"}}, {"query_type": "nacos.update"}):
        assert asyncio.run(collect_evidence(connector, _snapshot(**change))).error.code == "PERMISSION_DENIED"
    result = asyncio.run(collect_evidence(connector, _snapshot()))
    req, = requests
    assert req.method == "GET" and req.url.path == "/nacos/v1/cs/configs"
    assert req.headers["authorization"] == "Bearer fake-test"
    assert dict(req.url.params) == {"dataId": "orders.json", "group": "DEFAULT_GROUP", "tenant": "test"}
    assert result.evidence[0].content["snapshot"] == {"pool.max": 3, "enabled": False}
    assert result.evidence[0].content["pool.max"] == 3 and result.evidence[0].content["enabled"] is False
    assert "hidden" not in result.model_dump_json()


@pytest.mark.parametrize("body", ['{}', '[]', 'pool.max=3', '{"pool.max":1,"pool.max":2,"enabled":true}',
                                  '{"pool.max":"hidden","enabled":false}', '{"pool.max":NaN,"enabled":true}'])
def test_nacos_invalid_payload(body: str) -> None:
    connector = NacosConnector(NacosSourceConfig.model_validate(NACOS), 1024,
                               transport=httpx.MockTransport(lambda _: httpx.Response(200, text=body)))
    result = asyncio.run(collect_evidence(connector, _snapshot()))
    assert result.error.code == "QUERY_FAILED" and "hidden" not in result.model_dump_json()


@pytest.mark.parametrize("change", ["none", "labels", "connector"])
def test_validation_rejects_changed_source(change: str) -> None:
    before = _loki(lambda _: httpx.Response(200, json=_response([str(START), "x"])),
                   _request(query_type="loki.count")).evidence[0]
    if change == "connector":
        before = before.model_copy(update={"provenance": before.provenance.model_copy(update={"connector": "local-logs"})})
    request = _request(query_id="after", query_type="loki.count",
                       time_range={"start": "2026-01-02T00:00:00Z", "end": "2026-01-02T00:00:01Z"})
    response = {"status": "success", "data": {"resultType": "streams", "result": []}}
    result = _loki(lambda _: httpx.Response(200, json=response), request,
                   labels={"app": "changed" if change == "labels" else "orders"})
    after = result.evidence[0]
    plan = ValidationPlan.model_validate({"validation_id": "v", "remediation_id": "r", "queries": {"loki": request},
        "checks": [{"before_evidence_id": before.evidence_id, "after_evidence_id": after.evidence_id,
                    "metric": "count", "maximum": 0}]})
    state = DiagnosticState(queries={"after": request}, query_connectors={"after": "loki"}, observations={"after": result},
                            evidence={before.evidence_id: before, after.evidence_id: after}, validation_plan=plan)
    assert evaluate_validation(state).status == ("PASS" if change == "none" else "INCONCLUSIVE")


def test_cli_investigate_and_offline_replay(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                            capsys: pytest.CaptureFixture[str]) -> None:
    root = Path(__file__).resolve().parents[1] / "examples" / "local_incident"
    plan = json.loads((root / "plan.json").read_text(encoding="utf-8"))
    plan["collection"] = {"loki": [_request(query_type="loki.count").to_dict()], "nacos": [_snapshot().to_dict()]}
    plan["validation"]["queries"] = {"loki": _request(query_id="after", query_type="loki.count", time_range={
        "start": "2026-01-02T00:00:00Z", "end": "2026-01-02T00:00:01Z"}).to_dict()}
    plan["validation"]["checks"] = [{"before_evidence_id": "loki-count-before", "after_evidence_id": "loki-count-after",
                                      "metric": "count", "maximum": 0}]
    script = json.loads((root / "analysis.json").read_text(encoding="utf-8"))
    contract = json.loads(script[0]["text"])
    refs = ["loki-count-before", "nacos-snapshot-before-config"]
    plan["collection"]["nacos"][0]["query_id"] = "before-config"
    contract["hypotheses"][0].update(statement="连接池上限较低且有超时日志", evidence_for=refs)
    contract["diagnosis"].update(evidence_ids=refs, facts=["有一条超时日志，当前连接池上限为 2"])
    contract["remediation"]["evidence_ids"] = refs
    files = {"plan.json": plan, "sources.json": {"loki": LOKI | {"use_bearer": True}, "nacos": NACOS},
             "analysis.json": [{"text": json.dumps(contract)}]}
    for path, data in files.items():
        (tmp_path / path).write_text(json.dumps(data), encoding="utf-8")
    calls = []

    async def handle(self: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.host == "cfg.invalid":
            return httpx.Response(200, json={"pool.max": 2, "enabled": True, "secret": "hidden-password"})
        if request.url.params["start"] == str(START):
            return httpx.Response(200, json=_response([str(START), "timeout hidden-line"]))
        return httpx.Response(200, json=_response())

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
    monkeypatch.setenv("STRONGBACK_LOKI_TOKEN", "hidden-credential")
    args = ["investigate", "--workspace", str(tmp_path), "--plan", "plan.json", "--sources", "sources.json",
            "--script", "analysis.json", "--run-id", "remote", "--runs-dir", str(tmp_path / "runs"), "--json"]
    events = tmp_path / "runs" / "remote" / "events.jsonl"
    assert main(args) == 1 and not calls and not events.exists()
    assert "--allow-remote-http" in capsys.readouterr().err
    assert main([*args, "--allow-remote-http"]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["validation"]["status"] == "PASS" and output["diagnosis"]["evidence_ids"] == refs
    original = events.read_bytes()
    assert b"hidden-" not in original and b".invalid" not in original
    for path in files:
        (tmp_path / path).unlink()
    monkeypatch.delenv("STRONGBACK_LOKI_TOKEN")
    assert main([*args, "--replay"]) == 0
    assert json.loads(capsys.readouterr().out) == output | {"offline_replay": True}
    assert len(calls) == 3 and events.read_bytes() == original
