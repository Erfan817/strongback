"""Strongback 核心执行器（AgentHarness）：单阶段 Loop、自愈、Context Budget、恢复与回放。"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from strongback.model import ModelError, ModelProtocol, ModelReply, ToolCallRequest
from strongback.store import Event, EventStore, EventStoreError, RunState

DEFAULT_TOOL_OUTPUT_LIMIT: int = 4000
DEFAULT_TRUNCATE_KEEP_CHARS: int = 1500

ToolExecutor = Callable[[str, dict[str, Any]], dict[str, Any]]
ContractValidator = Callable[[dict[str, Any]], tuple[bool, str]]


def truncate_tool_output(
    text: str,
    *,
    limit: int = DEFAULT_TOOL_OUTPUT_LIMIT,
    keep_chars: int = DEFAULT_TRUNCATE_KEEP_CHARS,
) -> str:
    """按契约截断过长工具输出：保留头尾各 keep_chars 字符并插入截断提示。"""
    if len(text) <= limit:
        return text
    omitted = len(text) - keep_chars * 2
    head = text[:keep_chars]
    tail = text[-keep_chars:]
    return f"{head}\n... [已截断 {omitted} 字符] ...\n{tail}"


def extract_json_object(raw_text: str) -> dict[str, Any] | None:
    """尝试从模型输出中提取 JSON 对象（支持 ```json 代码块或裸 JSON）。"""
    stripped = raw_text.strip()
    if not stripped:
        return None

    # 1. 优先匹配围栏代码块中的 JSON
    fence_match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", stripped, flags=re.DOTALL)
    candidates = [fence_match.group(1)] if fence_match else []
    candidates.append(stripped)

    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            return parsed

    # 2. 兜底截取首个 { 与最后一个 } 之间的片段
    start = stripped.find("{")
    end = stripped.rfind("}")
    if start != -1 and end > start:
        try:
            parsed = json.loads(stripped[start : end + 1])
        except json.JSONDecodeError:
            return None
        if isinstance(parsed, dict):
            return parsed
    return None


@dataclass(slots=True)
class StageResult:
    """单阶段执行结果。"""

    stage: str
    passed: bool
    output_text: str
    contract: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    steps_used: int = 0


@dataclass(slots=True)
class HarnessConfig:
    """AgentHarness 运行配置。"""

    max_steps_per_stage: int = 8
    max_self_heal_retries: int = 2
    tool_output_limit: int = DEFAULT_TOOL_OUTPUT_LIMIT
    truncate_keep_chars: int = DEFAULT_TRUNCATE_KEEP_CHARS


class AgentHarness:
    """基于 EventStore 的单阶段循环执行器，支持工具自愈、Context Budget、断点续跑与回放。"""

    def __init__(
        self,
        runs_root: Path | str,
        model: ModelProtocol,
        *,
        tool_executor: ToolExecutor | None = None,
        config: HarnessConfig | None = None,
    ) -> None:
        self.runs_root = Path(runs_root)
        self.model = model
        self.tool_executor = tool_executor or self._default_tool_executor
        self.config = config or HarnessConfig()

    @staticmethod
    def _default_tool_executor(name: str, args: dict[str, Any]) -> dict[str, Any]:
        """默认工具执行器（未注入 ToolBox 时返回结构化错误，不抛未捕获异常）。"""
        return {
            "ok": False,
            "error": f"未配置工具执行器，无法调用工具 {name!r}",
            "args": args,
        }

    def _store_for(self, run_id: str) -> EventStore:
        return EventStore(self.runs_root / run_id, run_id=run_id)

    def _build_stage_messages(
        self,
        task_prompt: str,
        stage: str,
        handoff_contract: dict[str, Any] | None,
        system_prompt: str | None = None,
    ) -> list[dict[str, Any]]:
        """构造阶段隔离后的初始消息列表（仅注入上一阶段结构化契约，不透传原始对话历史）。"""
        sys_text = system_prompt or (
            f"你是 Strongback 执行器，当前处于阶段 `{stage}`。"
            "请严格遵守阶段权限与输出契约；完成后输出结构化 JSON 结果。"
        )
        messages: list[dict[str, Any]] = [{"role": "system", "content": sys_text}]
        user_parts = [f"任务目标：{task_prompt}", f"当前阶段：{stage}"]
        if handoff_contract is not None:
            contract_json = json.dumps(handoff_contract, ensure_ascii=False, indent=2)
            user_parts.append(f"上一阶段交接契约（只读输入）：\n```json\n{contract_json}\n```")
        messages.append({"role": "user", "content": "\n\n".join(user_parts)})
        return messages

    def run_stage(
        self,
        run_id: str,
        stage: str,
        task_prompt: str,
        *,
        handoff_contract: dict[str, Any] | None = None,
        system_prompt: str | None = None,
        tools: Sequence[dict[str, Any]] | None = None,
        contract_validator: ContractValidator | None = None,
    ) -> StageResult:
        """执行单个阶段闭环，并将关键事件写入 events.jsonl。"""
        store = self._store_for(run_id)
        state = store.rebuild_state()
        if state.status == "PENDING" and state.last_seq == 0:
            store.append("run/start", stage="system", payload={"task": task_prompt})

        store.append(
            "stage/start",
            stage=stage,
            payload={"handoff_contract": handoff_contract or {}},
        )

        messages = self._build_stage_messages(
            task_prompt=task_prompt,
            stage=stage,
            handoff_contract=handoff_contract,
            system_prompt=system_prompt,
        )

        heal_attempts = 0
        last_text = ""

        for step in range(1, self.config.max_steps_per_stage + 1):
            try:
                reply: ModelReply = self.model.complete(messages, tools=tools)
            except ModelError as exc:
                err_msg = f"模型调用失败: {exc}"
                store.append("stage/end", stage=stage, payload={"status": "FAIL", "error": err_msg})
                store.append("run/error", stage=stage, payload={"error": err_msg})
                return StageResult(
                    stage=stage,
                    passed=False,
                    output_text=last_text,
                    error=err_msg,
                    steps_used=step,
                )

            last_text = reply.text
            store.append(
                "model/reply",
                stage=stage,
                payload={
                    "text": reply.text,
                    "tool_calls": [tc.to_dict() for tc in reply.tool_calls],
                    "tokens": reply.total_tokens,
                },
            )

            # 1. 若有工具调用，逐个执行并将截断后的 Observation 回喂模型
            if reply.tool_calls:
                assistant_msg: dict[str, Any] = {
                    "role": "assistant",
                    "content": reply.text,
                    "tool_calls": [tc.to_dict() for tc in reply.tool_calls],
                }
                messages.append(assistant_msg)

                for tc in reply.tool_calls:
                    result = self._execute_tool_safely(store, stage, tc)
                    serialized = json.dumps(result, ensure_ascii=False)
                    bounded = truncate_tool_output(
                        serialized,
                        limit=self.config.tool_output_limit,
                        keep_chars=self.config.truncate_keep_chars,
                    )
                    messages.append(
                        {
                            "role": "tool",
                            "name": tc.name,
                            "tool_call_id": tc.call_id or tc.name,
                            "content": bounded,
                        }
                    )
                continue

            # 2. 无工具调用时，解析结构化契约并执行自愈闭环
            contract = extract_json_object(reply.text)
            if contract is None:
                if heal_attempts < self.config.max_self_heal_retries:
                    heal_attempts += 1
                    messages.append({"role": "assistant", "content": reply.text})
                    messages.append(
                        {
                            "role": "user",
                            "content": (
                                "输出不是合法 JSON 对象。请仅输出一个合法 JSON 对象，"
                                "不要包含多余解释文字。"
                            ),
                        }
                    )
                    continue
                err_msg = "模型连续输出非法 JSON，自愈重试耗尽"
                store.append("stage/end", stage=stage, payload={"status": "FAIL", "error": err_msg})
                return StageResult(
                    stage=stage,
                    passed=False,
                    output_text=reply.text,
                    error=err_msg,
                    steps_used=step,
                )

            if contract_validator is not None:
                ok, reason = contract_validator(contract)
                if not ok:
                    if heal_attempts < self.config.max_self_heal_retries:
                        heal_attempts += 1
                        messages.append({"role": "assistant", "content": reply.text})
                        messages.append(
                            {
                                "role": "user",
                                "content": f"结构化契约校验未通过：{reason}。请修正后重新输出 JSON。",
                            }
                        )
                        continue
                    err_msg = f"契约校验失败: {reason}"
                    store.append(
                        "stage/end",
                        stage=stage,
                        payload={"status": "FAIL", "error": err_msg, "contract": contract},
                    )
                    return StageResult(
                        stage=stage,
                        passed=False,
                        output_text=reply.text,
                        contract=contract,
                        error=err_msg,
                        steps_used=step,
                    )

            store.append(
                "stage/end",
                stage=stage,
                payload={"status": "PASS", "contract": contract},
            )
            return StageResult(
                stage=stage,
                passed=True,
                output_text=reply.text,
                contract=contract,
                steps_used=step,
            )

        err_msg = f"阶段 {stage} 达到最大步数上限 ({self.config.max_steps_per_stage})"
        store.append("stage/end", stage=stage, payload={"status": "FAIL", "error": err_msg})
        return StageResult(
            stage=stage,
            passed=False,
            output_text=last_text,
            error=err_msg,
            steps_used=self.config.max_steps_per_stage,
        )

    def _execute_tool_safely(
        self,
        store: EventStore,
        stage: str,
        tc: ToolCallRequest,
    ) -> dict[str, Any]:
        """执行工具并保证异常不崩溃，严格记录 tool/call 与 tool/result 事件。"""
        store.append(
            "tool/call",
            stage=stage,
            payload={
                "tool": tc.name,
                "args": tc.arguments,
                "call_id": tc.call_id,
            },
        )
        try:
            result = self.tool_executor(tc.name, tc.arguments)
            if not isinstance(result, dict):
                result = {"ok": True, "output": str(result)}
        except Exception as exc:  # noqa: BLE001 - 工具失败必须转为结构化 Observation
            result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

        store.append(
            "tool/result",
            stage=stage,
            payload={
                "tool": tc.name,
                "call_id": tc.call_id,
                "ok": bool(result.get("ok", False)),
                "result": result,
            },
        )
        return result

    def resume(self, run_id: str) -> RunState:
        """从 events.jsonl 确定性重建状态，校验完整性并返回当前 RunState。"""
        store = self._store_for(run_id)
        state = store.rebuild_state()
        if state.status == "WAITING_APPROVAL":
            return state
        if state.status == "RUNNING" and state.current_stage is not None:
            # 若进程在上一次阶段执行中途崩溃，记录恢复提示事件保持可追溯
            store.append(
                "stage/retry",
                stage=state.current_stage,
                payload={
                    "to_stage": state.current_stage,
                    "reason": "resume_from_crash",
                },
            )
            state = store.rebuild_state()
        return state

    def replay(self, run_id: str, *, after_seq: int = 0) -> dict[str, Any]:
        """生成离线 Replay 视图数据（事件列表 + 重建状态快照）。"""
        store = self._store_for(run_id)
        try:
            events: list[Event] = store.load_events(after_seq=after_seq)
            state: RunState = store.rebuild_state()
        except EventStoreError as exc:
            return {
                "run_id": run_id,
                "ok": False,
                "error": str(exc),
                "events": [],
                "state": None,
            }

        return {
            "run_id": run_id,
            "ok": True,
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
