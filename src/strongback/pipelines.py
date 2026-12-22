"""Strongback 四阶段流水线：结构化交接契约校验与有界回退重试状态机。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph

from strongback.harness import AgentHarness, HarnessConfig, StageResult, ToolExecutor
from strongback.model import ModelProtocol
from strongback.skills import SkillLoader
from strongback.store import DEFAULT_STAGE_ORDER, Event, EventStore, EventStoreError, RunState
from strongback.tools import ApprovalGate, ToolBox

# 阶段 → 触发回退的目标阶段（仅 review / validation 可在阻断时回退 coding）
ROLLBACK_TARGET: dict[str, str] = {
    "review": "coding",
    "validation": "coding",
}

# 每个阶段必须产出的结构化交接契约字段
REQUIRED_CONTRACT_FIELDS: dict[str, tuple[str, ...]] = {
    "issue_diagnosis": ("hypotheses", "evidence", "next_action"),
    "coding": ("modified_files", "patch_summary"),
    "review": ("checks",),
    "validation": ("command", "exit_code", "failed_cases"),
}


def load_scripted_model_from_file(script_path: str | Path) -> Any:
    """从 JSON 文件加载 ScriptedModel 预设剧本：顶层为回复列表，或含 replies 字段的对象。"""
    import json

    from strongback.model import ModelError, ScriptedModel

    path = Path(script_path)
    if not path.is_file():
        raise ModelError(f"未找到离线剧本文件: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ModelError(f"离线剧本解析失败: {exc}") from exc
    if isinstance(data, dict) and isinstance(data.get("replies"), list):
        data = data["replies"]
    if not isinstance(data, list):
        raise ModelError("离线剧本顶层必须为 JSON 数组（或含 replies 列表的对象）")
    return ScriptedModel(data)


def _non_empty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def validate_contract(stage: str, contract: dict[str, Any]) -> tuple[bool, str]:
    """校验单阶段结构化交接契约；返回 (是否通过, 失败原因)。"""
    required = REQUIRED_CONTRACT_FIELDS.get(stage)
    if required is None:
        return False, f"未知阶段 {stage!r}"
    missing = [key for key in required if key not in contract]
    if missing:
        return False, f"缺少必填字段: {', '.join(missing)}"

    if stage == "issue_diagnosis":
        hypotheses = contract["hypotheses"]
        evidence = contract["evidence"]
        if not isinstance(hypotheses, list) or not hypotheses:
            return False, "hypotheses 必须为非空列表"
        if not isinstance(evidence, list) or not evidence:
            return False, "evidence 必须为非空列表"
        if not _non_empty_str(contract["next_action"]):
            return False, "next_action 必须为非空字符串"
        return True, ""

    if stage == "coding":
        files = contract["modified_files"]
        if not isinstance(files, list) or not all(isinstance(f, str) for f in files):
            return False, "modified_files 必须为字符串列表"
        if not _non_empty_str(contract["patch_summary"]):
            return False, "patch_summary 必须为非空字符串"
        return True, ""

    if stage == "review":
        checks = contract["checks"]
        if not isinstance(checks, list) or not checks:
            return False, "checks 必须为非空列表"
        for idx, item in enumerate(checks):
            if not isinstance(item, dict):
                return False, f"checks[{idx}] 必须为对象"
            for key in ("status", "file_line", "issue", "fix"):
                if key not in item:
                    return False, f"checks[{idx}] 缺少字段 {key}"
            status = item["status"]
            if status not in {"PASS", "BLOCK"}:
                return False, f"checks[{idx}].status 必须为 PASS 或 BLOCK，实际值: {status!r}"
        return True, ""

    # validation
    if not _non_empty_str(contract["command"]):
        return False, "command 必须为非空字符串"
    exit_code = contract["exit_code"]
    if isinstance(exit_code, bool) or not isinstance(exit_code, int):
        return False, "exit_code 必须为整数"
    failed_cases = contract["failed_cases"]
    if not isinstance(failed_cases, list):
        return False, "failed_cases 必须为列表"
    return True, ""


def review_is_blocked(contract: dict[str, Any]) -> bool:
    """判断 Review 契约中是否存在 BLOCK 检查项。"""
    checks = contract.get("checks", [])
    return any(isinstance(item, dict) and item.get("status") == "BLOCK" for item in checks)


def validation_failed(contract: dict[str, Any]) -> bool:
    """判断 Validation 契约是否表示测试未通过。"""
    exit_code = contract.get("exit_code")
    if not isinstance(exit_code, int) or isinstance(exit_code, bool):
        return True
    failed_cases = contract.get("failed_cases", [])
    return exit_code != 0 or bool(failed_cases)


@dataclass(slots=True)
class PipelineConfig:
    """四阶段流水线运行配置。"""

    max_retries: int = 2
    max_steps_per_stage: int = 8
    require_approval: bool = False
    tool_output_limit: int = 4000
    truncate_keep_chars: int = 1500
    # 能力开关（左栏 A/B 对照：baseline 关闭 skills/knowledge/mcp，full 全开）
    enable_skills: bool = True
    enable_knowledge: bool = True
    enable_mcp: bool = True


@dataclass(slots=True)
class PipelineResult:
    """流水线执行结果。"""

    run_id: str
    status: str
    completed_stages: list[str] = field(default_factory=list)
    stage_outputs: dict[str, dict[str, Any]] = field(default_factory=dict)
    retry_count: int = 0
    error: str | None = None
    pending_approval: dict[str, Any] | None = None


class _PipelineState(TypedDict, total=False):
    """四阶段 StateGraph 节点间流转的状态。"""

    stage: str
    handoff: dict[str, Any] | None
    next: str
    failed_reason: str | None
    failed_stage: str | None


class PipelineRunner:
    """驱动 issue_diagnosis → coding → review → validation 的四阶段有界闭环。"""

    def __init__(
        self,
        runs_root: Path | str,
        model: ModelProtocol,
        toolbox: ToolBox | Path | str,
        *,
        skill_loader: SkillLoader | None = None,
        config: PipelineConfig | None = None,
        store_factory: Callable[[str], EventStore] | None = None,
    ) -> None:
        self.runs_root = Path(runs_root)
        self.model = model
        self.toolbox = toolbox if isinstance(toolbox, ToolBox) else ToolBox(toolbox)
        self.skill_loader = skill_loader if skill_loader is not None else SkillLoader()
        self.config = config or PipelineConfig()
        self.store_factory = store_factory
        # 同一 run 跨阶段必须复用同一个 EventStore 实例，避免 seq 依据磁盘旧快照回退
        self._stores: dict[str, EventStore] = {}

    def _store_for(self, run_id: str) -> EventStore:
        if self.store_factory is not None:
            return self.store_factory(run_id)
        store = self._stores.get(run_id)
        if store is None:
            store = EventStore(self.runs_root / run_id, run_id=run_id)
            self._stores[run_id] = store
        return store

    def _make_harness(self, stage: str, approval_gate: ApprovalGate | None) -> AgentHarness:
        executor: ToolExecutor = lambda name, args: self.toolbox.execute(  # noqa: E731
            stage, name, args, approval_gate
        )
        return AgentHarness(
            self.runs_root,
            self.model,
            tool_executor=executor,
            config=HarnessConfig(
                max_steps_per_stage=self.config.max_steps_per_stage,
                tool_output_limit=self.config.tool_output_limit,
                truncate_keep_chars=self.config.truncate_keep_chars,
            ),
            store_factory=self._store_for,
        )

    def execute(
        self,
        run_id: str,
        task: str,
        *,
        approval_gate: ApprovalGate | None = None,
    ) -> PipelineResult:
        """执行或续跑完整流水线；所有状态以 events.jsonl 为唯一真相源。"""
        store = self._store_for(run_id)
        state = store.rebuild_state()
        if state.last_seq == 0:
            store.append(
                "run/start",
                stage="system",
                payload={"task": task, "workspace": str(self.toolbox.workspace.root)},
            )
            state = store.rebuild_state()

        if state.is_terminal:
            return self._result_from_state(run_id, state)
        if state.status == "WAITING_APPROVAL":
            # 已有挂起审批，等待 /approve 唤醒原工作线程
            return self._result_from_state(run_id, state)

        # 断点续跑：跳过已完成阶段，仅重做当前未完成阶段及下游
        start_index = 0
        for idx, stage in enumerate(DEFAULT_STAGE_ORDER):
            if not state.is_stage_completed(stage):
                start_index = idx
                break
        else:
            start_index = len(DEFAULT_STAGE_ORDER)

        if (
            start_index < len(DEFAULT_STAGE_ORDER)
            and state.current_stage == DEFAULT_STAGE_ORDER[start_index]
            and state.last_seq > 0
        ):
            store.append(
                "stage/retry",
                stage=state.current_stage,
                payload={"to_stage": state.current_stage, "reason": "resume_requested"},
            )
            state = store.rebuild_state()

        previous_contract: dict[str, Any] | None = None
        if start_index > 0:
            prev_stage = DEFAULT_STAGE_ORDER[start_index - 1]
            if state.is_stage_completed(prev_stage):
                previous_contract = state.stage_outputs.get(prev_stage)

        failure_reason: list[str] = []

        def _run_stage_node(node_state: _PipelineState) -> _PipelineState:
            """执行单个阶段节点，按结果决定下一节点。"""
            current_stage = node_state["stage"]
            current_store = self._store_for(run_id)
            current_state = current_store.rebuild_state()
            if current_state.is_stage_completed(current_stage):
                idx = DEFAULT_STAGE_ORDER.index(current_stage)
                if idx + 1 < len(DEFAULT_STAGE_ORDER):
                    return {
                        "stage": DEFAULT_STAGE_ORDER[idx + 1],
                        "handoff": current_state.stage_outputs.get(current_stage),
                        "next": DEFAULT_STAGE_ORDER[idx + 1],
                        "failed_reason": None,
                        "failed_stage": None,
                    }
                return {"next": "finish_pass", "failed_reason": None, "failed_stage": None}

            harness = self._make_harness(current_stage, approval_gate)
            stage_result: StageResult = harness.run_stage(
                run_id=run_id,
                stage=current_stage,
                task_prompt=task,
                handoff_contract=node_state.get("handoff"),
                system_prompt=self._build_system_prompt(current_stage),
                tools=self.toolbox.schemas(current_stage),
                contract_validator=lambda c, s=current_stage: validate_contract(s, c),
            )
            latest_state = current_store.rebuild_state()

            if not stage_result.passed:
                return {
                    "next": "finish_fail",
                    "failed_reason": stage_result.error or f"阶段 {current_stage} 契约校验失败",
                    "failed_stage": current_stage,
                }

            blocked = (
                current_stage == "review" and review_is_blocked(stage_result.contract)
            ) or (
                current_stage == "validation" and validation_failed(stage_result.contract)
            )

            if blocked:
                reason = "review_blocked" if current_stage == "review" else "validation_failed"
                if latest_state.retry_count >= self.config.max_retries:
                    return {
                        "next": "finish_fail",
                        "failed_reason": f"已达到最大回退重试次数 ({self.config.max_retries}): {reason}",
                        "failed_stage": current_stage,
                    }
                target = ROLLBACK_TARGET[current_stage]
                current_store.append(
                    "stage/retry",
                    stage=current_stage,
                    payload={"to_stage": target, "reason": reason},
                )
                # 回退后 coding 的交接输入即触发回退的 review/validation 契约
                return {
                    "stage": target,
                    "handoff": stage_result.contract,
                    "next": target,
                    "failed_reason": None,
                    "failed_stage": None,
                }

            idx = DEFAULT_STAGE_ORDER.index(current_stage)
            if idx + 1 < len(DEFAULT_STAGE_ORDER):
                next_stage = DEFAULT_STAGE_ORDER[idx + 1]
                return {
                    "stage": next_stage,
                    "handoff": stage_result.contract,
                    "next": next_stage,
                    "failed_reason": None,
                    "failed_stage": None,
                }
            return {"next": "finish_pass", "failed_reason": None, "failed_stage": None}

        def _finish_pass(_node_state: _PipelineState) -> _PipelineState:
            current_store = self._store_for(run_id)
            current_state = current_store.rebuild_state()
            current_store.append(
                "run/finish",
                stage="system",
                payload={"status": "PASS", "completed_stages": list(current_state.completed_stages)},
            )
            return {"next": "end"}

        def _finish_fail(node_state: _PipelineState) -> _PipelineState:
            current_store = self._store_for(run_id)
            current_state = current_store.rebuild_state()
            failed_stage = node_state.get("failed_stage") or (
                DEFAULT_STAGE_ORDER[max(0, start_index)]
            )
            reason = node_state.get("failed_reason") or "流水线执行失败"
            self._finish_failed(
                current_store,
                run_id,
                current_state,
                stage=failed_stage,
                reason=reason,
            )
            failure_reason.append(reason)
            return {"next": "end"}

        graph: StateGraph[_PipelineState] = StateGraph(_PipelineState)
        for stage_name in DEFAULT_STAGE_ORDER:
            graph.add_node(stage_name, _run_stage_node)
        graph.add_node("finish_pass", _finish_pass)
        graph.add_node("finish_fail", _finish_fail)
        router_map: dict[str, str] = {name: name for name in DEFAULT_STAGE_ORDER}
        router_map.update({"finish_pass": "finish_pass", "finish_fail": "finish_fail"})
        for node_name in DEFAULT_STAGE_ORDER:
            graph.add_conditional_edges(node_name, lambda s: s["next"], router_map)
        graph.add_edge(START, DEFAULT_STAGE_ORDER[start_index])
        graph.add_edge("finish_pass", END)
        graph.add_edge("finish_fail", END)

        compiled = graph.compile()
        recursion_limit = max(16, (self.config.max_retries + 2) * len(DEFAULT_STAGE_ORDER) * 2 + 8)
        compiled.invoke(
            {
                "stage": DEFAULT_STAGE_ORDER[start_index],
                "handoff": previous_contract,
                "next": DEFAULT_STAGE_ORDER[start_index],
                "failed_reason": None,
                "failed_stage": None,
            },
            {"recursion_limit": recursion_limit},
        )
        result = self._result_from_state(run_id, store.rebuild_state())
        if failure_reason:
            result.error = failure_reason[-1]
        return result

    def _build_system_prompt(self, stage: str) -> str:
        base = (
            f"你是 Strongback 执行器，当前处于阶段 `{stage}`。"
            "请严格遵守阶段权限与输出契约；完成后输出结构化 JSON 结果。"
        )
        if not self.config.enable_skills:
            return base
        try:
            return self.skill_loader.build_stage_system_prompt(stage, base_prompt=base)
        except Exception:  # noqa: BLE001 - Skill 加载失败降级为默认提示词
            return base

    def _finish_failed(
        self,
        store: EventStore,
        run_id: str,
        state: RunState,
        *,
        stage: str,
        reason: str,
    ) -> PipelineResult:
        store.append(
            "run/finish",
            stage="system",
            payload={"status": "FAIL", "failed_stage": stage, "reason": reason},
        )
        finished = store.rebuild_state()
        result = self._result_from_state(run_id, finished)
        result.error = reason
        return result

    @staticmethod
    def _result_from_state(run_id: str, state: RunState) -> PipelineResult:
        return PipelineResult(
            run_id=run_id,
            status=state.status,
            completed_stages=list(state.completed_stages),
            stage_outputs=dict(state.stage_outputs),
            retry_count=state.retry_count,
            error=state.error_message,
            pending_approval=state.pending_approval,
        )

    def replay(self, run_id: str, *, after_seq: int = 0) -> dict[str, Any]:
        """离线读取事件与重建状态，不触发任何模型调用。"""
        store = self._store_for(run_id)
        try:
            events: list[Event] = store.load_events(after_seq=after_seq)
            state = store.rebuild_state()
        except EventStoreError as exc:
            return {"ok": False, "run_id": run_id, "error": str(exc), "events": [], "state": None}
        return {
            "ok": True,
            "run_id": run_id,
            "events": [event.to_dict() for event in events],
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


def build_server_run_factory(
    server: Any,
    runs_root: Path | str,
    *,
    skill_loader: SkillLoader,
    knowledge_base: Any | None = None,
    model: Any | None = None,
    max_retries: int = 2,
    max_steps_per_stage: int = 8,
    approval_timeout: float | None = None,
    mcp_configs: list[Any] | None = None,
) -> Callable[[str, str, str], None]:
    """为 Sidecar 构造后台执行器工厂：审批通过 ``server.request_approval`` 挂起等待。

    若提供 ``mcp_configs``，每次执行会按配置启动 stdio MCP Server，将工具以
    ``mcp.<server>.<tool>`` 注册进 ToolBox，并在执行结束后回收子进程。
    """
    from strongback.tools import ToolBox

    resolved_loader = skill_loader
    resolved_mcp: list[Any] = list(mcp_configs or [])

    def factory(run_id: str, task: str, workspace: str) -> None:
        features = server.get_run_features(run_id)
        require_approval = bool(features.get("require_approval", True))
        resolved_model = model
        if resolved_model is None:
            import os

            script = os.environ.get("STRONGBACK_SCRIPT")
            if script:
                resolved_model = load_scripted_model_from_file(script)
            else:
                from strongback.model import OpenAICompatModel

                resolved_model = OpenAICompatModel()
        toolbox = ToolBox(
            workspace,
            knowledge_base=knowledge_base,
            require_approval=require_approval,
            disabled_tools=frozenset({"search_docs"}) if not features.get("knowledge", True) else frozenset(),
        )

        # 按需拉起配置的 MCP Server 并注册工具；单个 Server 失败仅记录告警，不阻断主流程
        from strongback.mcp_client import MCPError, StdioMCPClient, register_mcp_server

        mcp_clients: list[StdioMCPClient] = []
        active_mcp = list(resolved_mcp) if features.get("mcp", True) else []
        for cfg in active_mcp:
            client = StdioMCPClient(cfg)
            try:
                register_mcp_server(toolbox, client)
                mcp_clients.append(client)
            except MCPError as exc:
                client.close()
                # 不写入 run/error（会使 Run 进入 FAIL 终态），仅向 stderr 输出可追溯告警
                import sys

                print(
                    f"[strongback] 跳过不可用的 MCP Server {getattr(cfg, 'name', cfg)!r}: {exc}",
                    file=sys.stderr,
                )

        gate: Callable[[str, str, dict[str, Any]], Any] | None = None
        if require_approval:

            def _gate(stage: str, tool: str, args: dict[str, Any]) -> dict[str, Any]:
                return server.request_approval(
                    run_id,
                    stage=stage,
                    tool=tool,
                    args=args,
                    timeout=approval_timeout,
                )

            gate = _gate

        runner = PipelineRunner(
            runs_root,
            resolved_model,
            toolbox,
            skill_loader=resolved_loader,
            config=PipelineConfig(
                max_retries=max_retries,
                max_steps_per_stage=max_steps_per_stage,
                require_approval=require_approval,
                enable_skills=bool(features.get("skills", True)),
                enable_knowledge=bool(features.get("knowledge", True)),
                enable_mcp=bool(features.get("mcp", True)),
            ),
            store_factory=server.get_store,
        )
        try:
            runner.execute(run_id, task, approval_gate=gate)
        finally:
            for client in mcp_clients:
                client.close()

    return factory
