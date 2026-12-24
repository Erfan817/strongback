"""Strongback 核心执行器（AgentHarness）：基于 LangGraph StateGraph 的单阶段闭环、自愈、Context Budget、恢复与回放。"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph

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


class _StageState(TypedDict, total=False):
    """单阶段闭环在 LangGraph 节点间流转的状态。"""

    messages: list[dict[str, Any]]
    step: int
    heal_attempts: int
    last_text: str
    reply: ModelReply | None
    contract: dict[str, Any] | None
    passed: bool
    error: str | None
    # None 表示尚未完成；"pass" / "invalid_json" / "contract" / "model_error" / "max_steps"
    outcome: str | None


class AgentHarness:
    """基于 LangGraph StateGraph 的单阶段执行器，支持工具自愈、Context Budget、断点续跑与回放。"""

    def __init__(
        self,
        runs_root: Path | str,
        model: ModelProtocol,
        *,
        tool_executor: ToolExecutor | None = None,
        config: HarnessConfig | None = None,
        store_factory: Callable[[str], EventStore] | None = None,
    ) -> None:
        self.runs_root = Path(runs_root)
        self.model = model
        self.tool_executor = tool_executor or self._default_tool_executor
        self.config = config or HarnessConfig()
        # 允许注入复用型 EventStore（如 Sidecar 缓存实例），避免多写入者 seq 冲突
        self.store_factory = store_factory

    @staticmethod
    def _default_tool_executor(name: str, args: dict[str, Any]) -> dict[str, Any]:
        """默认工具执行器（未注入 ToolBox 时返回结构化错误，不抛未捕获异常）。"""
        return {
            "ok": False,
            "error": f"未配置工具执行器，无法调用工具 {name!r}",
            "args": args,
        }

    def _store_for(self, run_id: str) -> EventStore:
        if self.store_factory is not None:
            return self.store_factory(run_id)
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

    # ------------------------------------------------------------------
    # LangGraph 节点实现
    # ------------------------------------------------------------------

    def _node_model(
        self,
        state: _StageState,
        *,
        store: EventStore,
        stage: str,
        tools: Sequence[dict[str, Any]] | None,
    ) -> _StageState:
        """调用模型一次并记录 model/reply 事件；模型异常转为可结构化结局。"""
        step = state.get("step", 0) + 1
        messages = list(state["messages"])
        try:
            reply: ModelReply = self.model.complete(messages, tools=tools)
        except ModelError as exc:
            return {
                "step": step,
                "error": f"模型调用失败: {exc}",
                "outcome": "model_error",
            }

        store.append(
            "model/reply",
            stage=stage,
            payload={
                "text": reply.text,
                "tool_calls": [tc.to_dict() for tc in reply.tool_calls],
                "tokens": reply.total_tokens,
                "tokens_in": reply.tokens_in,
                "tokens_out": reply.tokens_out,
            },
        )
        return {
            "step": step,
            "last_text": reply.text,
            "reply": reply,
        }

    def _node_tools(
        self,
        state: _StageState,
        *,
        store: EventStore,
        stage: str,
    ) -> _StageState:
        """执行本轮全部工具调用，截断 Observation 后回喂模型。"""
        reply = state["reply"]
        assert reply is not None
        messages = list(state["messages"])
        serialized_tool_calls = [
            {
                "id": tc.call_id or f"strongback-call-{state.get('step', 0)}-{index}",
                "type": "function",
                "function": {
                    "name": tc.name,
                    "arguments": json.dumps(tc.arguments, ensure_ascii=False),
                },
            }
            for index, tc in enumerate(reply.tool_calls, start=1)
        ]
        messages.append(
            {
                "role": "assistant",
                "content": reply.text or None,
                "tool_calls": serialized_tool_calls,
            }
        )
        for tc, serialized_call in zip(reply.tool_calls, serialized_tool_calls, strict=True):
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
                    "tool_call_id": serialized_call["id"],
                    "content": bounded,
                }
            )
        return {"messages": messages, "reply": None}

    def _node_validate(
        self,
        state: _StageState,
        *,
        store: EventStore,
        stage: str,
        contract_validator: ContractValidator | None,
    ) -> _StageState:
        """解析结构化契约并执行自愈重试；通过则判定阶段成功。"""
        reply = state["reply"]
        assert reply is not None
        step = state.get("step", 0)
        heal_attempts = state.get("heal_attempts", 0)
        messages = list(state["messages"])
        text = reply.text
        contract = extract_json_object(text)

        def _heal(feedback: str) -> _StageState:
            messages.append({"role": "assistant", "content": text})
            messages.append({"role": "user", "content": feedback})
            return {
                "messages": messages,
                "heal_attempts": heal_attempts + 1,
                "reply": None,
            }

        if contract is None:
            if heal_attempts < self.config.max_self_heal_retries:
                return _heal("输出不是合法 JSON 对象。请仅输出一个合法 JSON 对象，不要包含多余解释文字。")
            return {
                "error": "模型连续输出非法 JSON，自愈重试耗尽",
                "outcome": "invalid_json",
                "step": step,
            }

        if contract_validator is not None:
            ok, reason = contract_validator(contract)
            if not ok:
                if heal_attempts < self.config.max_self_heal_retries:
                    return _heal(f"结构化契约校验未通过：{reason}。请修正后重新输出 JSON。")
                store.append(
                    "stage/end",
                    stage=stage,
                    payload={"status": "FAIL", "error": f"契约校验失败: {reason}", "contract": contract},
                )
                return {
                    "contract": contract,
                    "error": f"契约校验失败: {reason}",
                    "outcome": "contract",
                    "step": step,
                }

        store.append("stage/end", stage=stage, payload={"status": "PASS", "contract": contract})
        return {
            "contract": contract,
            "passed": True,
            "outcome": "pass",
            "step": step,
        }

    def _node_finish_failure(
        self,
        state: _StageState,
        *,
        store: EventStore,
        stage: str,
    ) -> _StageState:
        """未通过时的收尾：写入失败事件并返回最终错误。"""
        outcome = state.get("outcome")
        if outcome == "contract":
            # 契约失败已在 validate 节点写入 stage/end
            return state
        if outcome == "model_error":
            err_msg = state.get("error") or "模型调用失败"
            store.append("stage/end", stage=stage, payload={"status": "FAIL", "error": err_msg})
            store.append("run/error", stage=stage, payload={"error": err_msg})
            return state
        if outcome == "invalid_json":
            err_msg = state.get("error") or "模型连续输出非法 JSON，自愈重试耗尽"
            store.append("stage/end", stage=stage, payload={"status": "FAIL", "error": err_msg})
            return state
        err_msg = f"阶段 {stage} 达到最大步数上限 ({self.config.max_steps_per_stage})"
        store.append("stage/end", stage=stage, payload={"status": "FAIL", "error": err_msg})
        return {"error": err_msg, "outcome": "max_steps"}

    # ------------------------------------------------------------------
    # 图构造与路由
    # ------------------------------------------------------------------

    @staticmethod
    def _route_after_model(state: _StageState) -> str:
        if state.get("outcome"):
            return "finish_failure"
        reply = state.get("reply")
        if reply is not None and reply.tool_calls:
            return "tools"
        return "validate"

    def _route_after_tools(self, state: _StageState) -> str:
        if state.get("step", 0) >= self.config.max_steps_per_stage:
            return "finish_failure"
        return "model"

    def _route_after_validate(self, state: _StageState) -> str:
        if state.get("outcome"):
            return "finish_failure" if not state.get("passed") else END
        if state.get("step", 0) >= self.config.max_steps_per_stage:
            return "finish_failure"
        return "model"

    def _build_stage_graph(
        self,
        *,
        store: EventStore,
        stage: str,
        tools: Sequence[dict[str, Any]] | None,
        contract_validator: ContractValidator | None,
    ) -> Any:
        """为单次阶段执行编译 LangGraph StateGraph。"""
        graph: StateGraph[_StageState] = StateGraph(_StageState)
        graph.add_node(
            "model",
            lambda s: self._node_model(s, store=store, stage=stage, tools=tools),
        )
        graph.add_node("tools", lambda s: self._node_tools(s, store=store, stage=stage))
        graph.add_node(
            "validate",
            lambda s: self._node_validate(
                s, store=store, stage=stage, contract_validator=contract_validator
            ),
        )
        graph.add_node(
            "finish_failure",
            lambda s: self._node_finish_failure(s, store=store, stage=stage),
        )

        graph.add_edge(START, "model")
        graph.add_conditional_edges(
            "model",
            self._route_after_model,
            {"tools": "tools", "validate": "validate", "finish_failure": "finish_failure"},
        )
        graph.add_conditional_edges(
            "tools",
            self._route_after_tools,
            {"model": "model", "finish_failure": "finish_failure"},
        )
        graph.add_conditional_edges(
            "validate",
            self._route_after_validate,
            {"model": "model", "finish_failure": "finish_failure", END: END},
        )
        graph.add_edge("finish_failure", END)
        return graph.compile()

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
        """执行单个阶段闭环（LangGraph StateGraph），并将关键事件写入 events.jsonl。"""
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

        compiled = self._build_stage_graph(
            store=store,
            stage=stage,
            tools=tools,
            contract_validator=contract_validator,
        )
        initial: _StageState = {
            "messages": messages,
            "step": 0,
            "heal_attempts": 0,
            "last_text": "",
            "reply": None,
            "contract": None,
            "passed": False,
            "error": None,
            "outcome": None,
        }
        # 每次模型调用最多经历 model -> (tools -> model | validate -> model) 两条边
        recursion_limit = max(10, self.config.max_steps_per_stage * 4 + 8)
        final_state: _StageState = compiled.invoke(
            initial, {"recursion_limit": recursion_limit}
        )

        return StageResult(
            stage=stage,
            passed=bool(final_state.get("passed")),
            output_text=final_state.get("last_text", ""),
            contract=final_state.get("contract") or {},
            error=final_state.get("error"),
            steps_used=int(final_state.get("step", 0)),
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
