"""Strongback 事件溯源存储模块（Append-only JSONL + fsync + 状态重建）。"""

from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from strongback.diagnostics import DiagnosticState

CURRENT_SCHEMA_VERSION = 1

DIAGNOSTIC_EVENT_KINDS: frozenset[str] = frozenset({
    "incident/created", "evidence/query", "evidence/result",
    "hypothesis/created", "hypothesis/updated", "timeline/updated",
    "diagnosis/proposed", "remediation/proposed", "validation/started", "validation/finished",
})

# 允许写入事件日志的标准事件类型集合
VALID_EVENT_KINDS: frozenset[str] = DIAGNOSTIC_EVENT_KINDS | frozenset(
    {
        "run/start",
        "run/finish",
        "run/error",
        "stage/start",
        "stage/end",
        "stage/retry",
        "model/reply",
        "tool/call",
        "tool/result",
        "approval/requested",
        "approval/resolved",
    }
)

# 四阶段流水线的标准顺序，用于回退重试时准确重置下游阶段状态
DEFAULT_STAGE_ORDER: tuple[str, ...] = (
    "issue_diagnosis",
    "coding",
    "review",
    "validation",
)


class EventStoreError(RuntimeError):
    """事件日志损坏、序列号不连续或非法写入时抛出的异常。"""


@dataclass(frozen=True, slots=True)
class Event:
    """不可变单条事件记录。"""

    seq: int
    ts: str
    kind: str
    stage: str
    payload: dict[str, Any] = field(default_factory=dict)
    schema_version: int = CURRENT_SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        """序列化为可写入 JSONL 的标准字典。"""
        return {
            "schema_version": self.schema_version,
            "seq": self.seq,
            "ts": self.ts,
            "kind": self.kind,
            "stage": self.stage,
            "payload": self.payload,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Event:
        """从反序列化后的字典校验并构造 Event 实例。"""
        version = data.get("schema_version", 0)
        if type(version) is not int or version not in {0, CURRENT_SCHEMA_VERSION}:
            raise EventStoreError("不支持的事件 schema_version")
        if version == 0 and isinstance(data.get("kind"), str) and data["kind"] in DIAGNOSTIC_EVENT_KINDS:
            raise EventStoreError("诊断事件必须使用 schema_version=1")
        # v0 与 v1 的历史字段语义相同，仅在内存补齐版本，绝不重写原始日志。
        required = ("seq", "ts", "kind", "stage", "payload")
        missing = [k for k in required if k not in data]
        if missing:
            raise EventStoreError(f"事件记录缺少必填字段: {missing}")

        seq = data["seq"]
        if not isinstance(seq, int) or isinstance(seq, bool) or seq < 1:
            raise EventStoreError(f"事件 seq 必须为正整数，实际值: {seq!r}")

        ts = data["ts"]
        kind = data["kind"]
        stage = data["stage"]
        payload = data["payload"]

        if not isinstance(ts, str) or not isinstance(stage, str):
            raise EventStoreError("事件 ts 与 stage 必须为字符串")
        if not isinstance(kind, str) or kind not in VALID_EVENT_KINDS:
            raise EventStoreError(f"未知事件类型 kind: {kind!r}")
        if not isinstance(payload, dict):
            raise EventStoreError("事件 payload 必须为 JSON 对象")

        return cls(seq=seq, ts=ts, kind=kind, stage=stage, payload=payload)


@dataclass
class RunState:
    """完全从 events.jsonl 重建出的运行态快照（不依赖内存可变状态）。"""

    run_id: str
    status: str = "PENDING"
    current_stage: str | None = None
    completed_stages: list[str] = field(default_factory=list)
    stage_outputs: dict[str, dict[str, Any]] = field(default_factory=dict)
    retry_count: int = 0
    last_retry_reason: str | None = None
    pending_approval: dict[str, Any] | None = None
    last_seq: int = 0
    total_tokens: int = 0
    started_at: str | None = None
    finished_at: str | None = None
    error_message: str | None = None

    @property
    def is_terminal(self) -> bool:
        """判断当前任务是否已进入不可继续的终态。"""
        return self.status in {"PASS", "FAIL"}

    def is_stage_completed(self, stage: str) -> bool:
        """判断指定阶段在当前轮次是否已完成，用于 resume 幂等跳过。"""
        return stage in self.completed_stages


class EventStore:
    """基于 Append-only JSONL 的线程安全事件溯源存储器。"""

    def __init__(
        self,
        run_dir: Path | str,
        run_id: str | None = None,
        stage_order: tuple[str, ...] = DEFAULT_STAGE_ORDER,
    ) -> None:
        self.run_dir = Path(run_dir)
        self.run_id = run_id or self.run_dir.name
        self.events_path = self.run_dir / "events.jsonl"
        self.stage_order = stage_order
        self._lock = threading.RLock()
        # 若目录中已有历史日志（如 resume 场景），启动时先校验完整性并定位下一个 seq
        existing = self.load_events()
        self._next_seq = existing[-1].seq + 1 if existing else 1

    def append(
        self,
        kind: str,
        stage: str = "system",
        payload: dict[str, Any] | None = None,
    ) -> Event:
        """追加单条事件并强制 flush + os.fsync 落盘。"""
        if kind not in VALID_EVENT_KINDS:
            raise EventStoreError(f"拒绝写入未知事件类型: {kind!r}")

        with self._lock:
            self.run_dir.mkdir(parents=True, exist_ok=True)
            event = Event(
                seq=self._next_seq,
                ts=datetime.now(timezone.utc).astimezone().isoformat(),
                kind=kind,
                stage=stage,
                payload=dict(payload or {}),
            )
            try:
                line = json.dumps(event.to_dict(), ensure_ascii=False, allow_nan=False) + "\n"
                # 固化嵌套数据，调用方后续修改原对象不会影响返回的事件。
                event = Event.from_dict(json.loads(line))
            except (TypeError, ValueError) as exc:
                raise EventStoreError("事件必须包含合法 JSON 数据") from exc
            if kind in DIAGNOSTIC_EVENT_KINDS:
                from strongback.diagnostics import rebuild_diagnostic_state

                rebuild_diagnostic_state([*self.load_events(), event])

            with self.events_path.open("a", encoding="utf-8", newline="\n") as fp:
                fp.write(line)
                fp.flush()
                # 确保内核缓冲区同步写入磁盘，避免 kill -9 丢失已提交事件
                os.fsync(fp.fileno())

            self._next_seq += 1
            return event

    def load_events(self, after_seq: int = 0) -> list[Event]:
        """读取并全量校验事件日志，支持按 after_seq 增量返回（供 SSE 断线补推）。"""
        with self._lock:
            if not self.events_path.exists():
                return []

            events: list[Event] = []
            expected_seq = 1
            with self.events_path.open("r", encoding="utf-8") as fp:
                for line_no, raw_line in enumerate(fp, start=1):
                    stripped = raw_line.strip()
                    if not stripped:
                        continue
                    try:
                        data = json.loads(stripped)
                    except json.JSONDecodeError as exc:
                        raise EventStoreError(
                            f"{self.events_path} 第 {line_no} 行 JSON 解析失败: {exc}"
                        ) from exc

                    if not isinstance(data, dict):
                        raise EventStoreError(
                            f"{self.events_path} 第 {line_no} 行必须为 JSON 对象"
                        )

                    event = Event.from_dict(data)
                    if event.seq != expected_seq:
                        raise EventStoreError(
                            f"事件序列号不连续: 第 {line_no} 行期望 seq={expected_seq}，实际 seq={event.seq}"
                        )
                    expected_seq += 1
                    events.append(event)

            if any(event.kind in DIAGNOSTIC_EVENT_KINDS for event in events):
                from strongback.diagnostics import rebuild_diagnostic_state

                rebuild_diagnostic_state(events)
            return [event for event in events if event.seq > after_seq]

    def rebuild_diagnostic_state(self) -> DiagnosticState:
        """仅从日志重建诊断证据投影，不调用模型与连接器。"""
        from strongback.diagnostics import rebuild_diagnostic_state

        return rebuild_diagnostic_state(self.load_events())

    def rebuild_state(self) -> RunState:
        """重放全部历史事件，确定性重建 RunState。"""
        state = RunState(run_id=self.run_id)
        events = self.load_events()

        for event in events:
            state.last_seq = event.seq
            payload = event.payload

            if event.kind == "run/start":
                state.status = "RUNNING"
                state.started_at = event.ts

            elif event.kind == "stage/start":
                state.status = "RUNNING"
                state.current_stage = event.stage

            elif event.kind == "stage/end":
                stage_status = payload.get("status", "PASS")
                if stage_status == "PASS":
                    if event.stage not in state.completed_stages:
                        state.completed_stages.append(event.stage)
                    contract = payload.get("contract")
                    if isinstance(contract, dict):
                        state.stage_outputs[event.stage] = contract

            elif event.kind == "stage/retry":
                state.retry_count += 1
                state.last_retry_reason = str(payload.get("reason", "")) or None
                target_stage = str(payload.get("to_stage", "coding"))
                state.current_stage = target_stage
                state.status = "RUNNING"
                # 回退到目标阶段时，保留上游阶段已完成状态，清除目标及下游阶段以便续跑重做
                self._reset_from_stage(state, target_stage)

            elif event.kind == "model/reply":
                tokens = payload.get("tokens", 0)
                if isinstance(tokens, int) and not isinstance(tokens, bool):
                    state.total_tokens += max(tokens, 0)

            elif event.kind == "approval/requested":
                state.status = "WAITING_APPROVAL"
                state.pending_approval = {
                    "approval_id": payload.get("approval_id"),
                    "tool": payload.get("tool"),
                    "args": payload.get("args", {}),
                    "stage": event.stage,
                    "seq": event.seq,
                }

            elif event.kind == "approval/resolved":
                resolved_id = payload.get("approval_id")
                if (
                    state.pending_approval is not None
                    and (
                        resolved_id is None
                        or state.pending_approval.get("approval_id") == resolved_id
                    )
                ):
                    state.pending_approval = None
                if not state.is_terminal:
                    state.status = "RUNNING"

            elif event.kind == "run/finish":
                final_status = str(payload.get("status", "PASS")).upper()
                state.status = final_status if final_status in {"PASS", "FAIL"} else "PASS"
                state.finished_at = event.ts
                state.current_stage = None
                state.pending_approval = None

            elif event.kind == "run/error":
                state.status = "FAIL"
                state.finished_at = event.ts
                state.pending_approval = None
                state.error_message = str(payload.get("error", "unknown error"))

        return state

    def _reset_from_stage(self, state: RunState, target_stage: str) -> None:
        """从 target_stage 起重置已完成标记与旧契约，保证回退重试与断点续跑语义一致。"""
        if target_stage in self.stage_order:
            start_idx = self.stage_order.index(target_stage)
            stages_to_clear = set(self.stage_order[start_idx:])
        else:
            stages_to_clear = {target_stage}

        state.completed_stages = [
            s for s in state.completed_stages if s not in stages_to_clear
        ]
        for stage_name in stages_to_clear:
            state.stage_outputs.pop(stage_name, None)
