"""Strongback 工具沙箱：路径校验、Stage ACL、审批挂起与 7 个核心工具实现。"""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from strongback.knowledge import KnowledgeBase, KnowledgeError
from strongback.store import DEFAULT_STAGE_ORDER

# 审批回调签名：(stage, tool, args) -> bool 或包含 approved/decision 的字典
ApprovalGate = Callable[[str, str, dict[str, Any]], Any]

# 各阶段通用只读工具
_READONLY_STAGES: frozenset[str] = frozenset(DEFAULT_STAGE_ORDER)
_ALL_STAGES: frozenset[str] = frozenset(DEFAULT_STAGE_ORDER)

# list_files 忽略的目录名
_IGNORED_DIR_NAMES: frozenset[str] = frozenset(
    {".git", "__pycache__", ".venv", "venv", "node_modules", ".pytest_cache", ".mypy_cache"}
)

_MAX_LIST_ENTRIES: int = 500
_MAX_READ_LINES: int = 400
_DEFAULT_TEST_TIMEOUT: float = 120.0
_MAX_TEST_TIMEOUT: float = 600.0


class SandboxError(RuntimeError):
    """路径越界、非法路径或工作区不可用时抛出的异常。"""


class Workspace:
    """受路径沙箱保护的工作区根目录。

    所有文件操作必须先经 :meth:`resolve_safe` 校验，拒绝绝对路径、``../`` 逃逸
    以及指向工作区外部的符号链接。
    """

    def __init__(self, root: Path | str) -> None:
        resolved = Path(root).resolve()
        if not resolved.is_dir():
            raise SandboxError(f"[SANDBOX] 工作区不存在或不是目录: {root}")
        self.root = resolved

    def resolve_safe(self, path: str) -> Path:
        """将工作区相对路径解析为真实绝对路径，越界时抛出 :class:`SandboxError`。"""
        if not isinstance(path, str) or not path.strip():
            raise SandboxError("[SANDBOX] 路径不能为空")
        candidate = Path(path)
        if candidate.is_absolute() or candidate.drive or candidate.root:
            raise SandboxError(f"[SANDBOX] 必须提供工作区内的相对路径，拒绝绝对路径: {path!r}")
        try:
            resolved = (self.root / candidate).resolve()
        except OSError as exc:
            raise SandboxError(f"[SANDBOX] 无法解析路径 {path!r}: {exc}") from exc

        try:
            common = os.path.commonpath(
                [os.path.normcase(str(self.root)), os.path.normcase(str(resolved))]
            )
        except ValueError as exc:
            raise SandboxError(f"[SANDBOX] 路径越界被拒绝: {path!r}") from exc

        if common != os.path.normcase(str(self.root)):
            raise SandboxError(f"[SANDBOX] 路径越界被拒绝: {path!r}（位于工作区之外）")
        return resolved

    def relative(self, resolved: Path) -> str:
        """将已校验的绝对路径转换为 POSIX 风格的工作区相对路径。"""
        relative = resolved.relative_to(self.root)
        return relative.as_posix() if str(relative) != "." else "."


@dataclass(frozen=True, slots=True)
class ToolSpec:
    """单个工具的元数据：ACL 阶段、审批要求、参数 Schema 与处理函数。"""

    name: str
    description: str
    parameters: dict[str, Any]
    stages: frozenset[str]
    requires_approval: bool
    handler: Callable[["ToolBox", dict[str, Any]], dict[str, Any]]

    def to_schema(self) -> dict[str, Any]:
        """转换为回喂模型/OpenAI 兼容格式的工具定义。"""
        return {
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters,
        }


def _fail(message: str, **extra: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {"ok": False, "error": message}
    payload.update(extra)
    return payload


def _require_str(args: dict[str, Any], key: str) -> str:
    value = args.get(key)
    if not isinstance(value, str):
        raise ValueError(f"参数 {key!r} 必须为字符串")
    return value


def _optional_int(args: dict[str, Any], key: str) -> int | None:
    value = args.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"参数 {key!r} 必须为整数")
    return value


def _normalize_approval(result: Any) -> tuple[bool, str]:
    """将审批回调返回值统一为 (是否批准, 原因)。"""
    if isinstance(result, bool):
        return result, ""
    if isinstance(result, dict):
        approved = result.get("approved")
        if approved is None:
            approved = str(result.get("decision", "")).upper() == "APPROVED"
        reason = str(result.get("reason") or result.get("comment") or "")
        return bool(approved), reason
    return False, "审批回调返回了无法识别的结果"


class ToolBox:
    """工具执行器：负责 Stage ACL、审批挂起与异常结构化的统一入口。"""

    def __init__(
        self,
        workspace: Workspace | Path | str,
        *,
        knowledge_base: KnowledgeBase | None = None,
        python_executable: str | None = None,
        require_approval: bool = False,
        disabled_tools: frozenset[str] | set[str] | None = None,
    ) -> None:
        self.workspace = workspace if isinstance(workspace, Workspace) else Workspace(workspace)
        self.knowledge_base = knowledge_base
        self.python_executable = python_executable or sys.executable
        # 桌面模式下设为 True：高危工具必须经审批门放行，缺少门即拒绝
        self.require_approval = require_approval
        # 能力开关关闭的工具（如关闭知识库时禁用 search_docs）不暴露、不可调用
        self.disabled_tools: frozenset[str] = frozenset(disabled_tools or ())
        self._tools: dict[str, ToolSpec] = {spec.name: spec for spec in _build_tool_specs()}

    @property
    def tool_names(self) -> list[str]:
        """返回全部已注册工具名。"""
        return list(self._tools.keys())

    def register_tool(self, spec: ToolSpec) -> None:
        """注册动态工具（如 MCP 命名空间工具），重复名称将被覆盖。"""
        self._tools[spec.name] = spec

    def schemas(self, stage: str | None = None) -> list[dict[str, Any]]:
        """返回当前阶段（或全部）可用工具的函数调用 Schema。"""
        specs = [
            spec for spec in self._tools.values() if spec.name not in self.disabled_tools
        ]
        if stage is not None:
            specs = [spec for spec in specs if stage in spec.stages]
        return [spec.to_schema() for spec in specs]

    def execute(
        self,
        stage: str,
        name: str,
        args: dict[str, Any],
        approval_gate: ApprovalGate | None = None,
    ) -> dict[str, Any]:
        """执行工具并始终返回结构化结果，任何异常都不会向外抛出。"""
        if stage not in DEFAULT_STAGE_ORDER:
            return _fail(f"[ACL] 未知阶段: {stage!r}")
        spec = self._tools.get(name)
        if spec is None:
            return _fail(f"[ACL] 未知工具: {name!r}")
        if name in self.disabled_tools:
            return _fail(f"[DISABLED] 工具 {name!r} 已被当前能力开关禁用", tool=name, stage=stage)
        if stage not in spec.stages:
            allowed = ", ".join(s for s in DEFAULT_STAGE_ORDER if s in spec.stages)
            return _fail(
                f"[ACL] 阶段 {stage!r} 禁止调用工具 {name!r}（仅允许阶段: {allowed}）",
                tool=name,
                stage=stage,
            )
        if not isinstance(args, dict):
            return _fail(f"[TOOL] 工具 {name!r} 的参数必须为 JSON 对象")

        if spec.requires_approval:
            if approval_gate is None:
                if self.require_approval:
                    return _fail(
                        f"[APPROVAL] 工具 {name!r} 需要人工审批，但未提供审批通道",
                        tool=name,
                        stage=stage,
                    )
            else:
                try:
                    gate_result = approval_gate(stage, name, dict(args))
                except Exception as exc:  # noqa: BLE001 - 审批通道故障必须结构化
                    return _fail(f"[APPROVAL] 审批流程异常: {type(exc).__name__}: {exc}")
                approved, reason = _normalize_approval(gate_result)
                if not approved:
                    detail = f"：{reason}" if reason else ""
                    return _fail(
                        f"[APPROVAL] 人工审批拒绝执行工具 {name!r}{detail}",
                        tool=name,
                        stage=stage,
                        rejected=True,
                    )

        try:
            return spec.handler(self, dict(args))
        except (SandboxError, ValueError) as exc:
            return _fail(str(exc), tool=name, stage=stage)
        except OSError as exc:
            return _fail(f"[TOOL] 工具 {name!r} 文件系统错误: {exc}", tool=name, stage=stage)
        except Exception as exc:  # noqa: BLE001 - 工具失败不得导致 Agent Loop 崩盘
            return _fail(
                f"[TOOL] 工具 {name!r} 执行异常: {type(exc).__name__}: {exc}",
                tool=name,
                stage=stage,
            )


# ---------------------------------------------------------------------------
# 7 个核心工具实现
# ---------------------------------------------------------------------------


def _tool_read_file(box: ToolBox, args: dict[str, Any]) -> dict[str, Any]:
    path = _require_str(args, "path")
    resolved = box.workspace.resolve_safe(path)
    if not resolved.exists():
        return _fail(f"[TOOL] 文件不存在: {path}", path=path)
    if resolved.is_dir():
        return _fail(f"[TOOL] 目标为目录并非文件: {path}", path=path)

    text = resolved.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    total_lines = len(lines)
    start_line = _optional_int(args, "start_line")
    end_line = _optional_int(args, "end_line")
    start = max(1, start_line if start_line is not None else 1)
    end = end_line if end_line is not None else total_lines
    if end < start:
        raise ValueError(f"end_line ({end}) 不能小于 start_line ({start})")

    # 单次读取上限，防止超大文件撑爆 Context Budget
    truncated = False
    if end == total_lines and (end - start + 1) > _MAX_READ_LINES:
        start = max(start, end - _MAX_READ_LINES + 1)
        truncated = True

    selected = lines[start - 1 : end]
    numbered = "\n".join(f"{idx}: {line}" for idx, line in enumerate(selected, start=start))
    return {
        "ok": True,
        "path": box.workspace.relative(resolved),
        "content": numbered,
        "start_line": start,
        "end_line": min(end, total_lines),
        "total_lines": total_lines,
        "truncated": truncated,
    }


def _tool_list_files(box: ToolBox, args: dict[str, Any]) -> dict[str, Any]:
    raw_path = args.get("path", ".")
    if not isinstance(raw_path, str):
        raise ValueError("参数 'path' 必须为字符串")
    base = box.workspace.resolve_safe(raw_path or ".")
    if not base.exists():
        return _fail(f"[TOOL] 目录不存在: {raw_path}", path=raw_path)
    if not base.is_dir():
        return _fail(f"[TOOL] 目标不是目录: {raw_path}", path=raw_path)

    max_depth = _optional_int(args, "max_depth")
    if max_depth is None:
        max_depth = 4
    if max_depth < 1:
        raise ValueError("max_depth 必须 >= 1")

    entries: list[str] = []
    truncated = False

    def _walk(directory: Path, depth: int) -> None:
        nonlocal truncated
        try:
            children = sorted(directory.iterdir(), key=lambda p: (p.is_file(), p.name.lower()))
        except OSError:
            return
        for child in children:
            if child.name in _IGNORED_DIR_NAMES:
                continue
            try:
                resolved_child = child.resolve()
            except OSError:
                continue
            # 越界符号链接不展示，避免泄露工作区外部信息
            if os.path.commonpath(
                [os.path.normcase(str(box.workspace.root)), os.path.normcase(str(resolved_child))]
            ) != os.path.normcase(str(box.workspace.root)):
                continue
            rel = box.workspace.relative(resolved_child)
            suffix = "/" if resolved_child.is_dir() else ""
            if len(entries) >= _MAX_LIST_ENTRIES:
                truncated = True
                return
            entries.append(f"{rel}{suffix}")
            if resolved_child.is_dir() and depth < max_depth:
                _walk(resolved_child, depth + 1)

    _walk(base, 1)
    return {
        "ok": True,
        "path": box.workspace.relative(base),
        "entries": entries,
        "count": len(entries),
        "truncated": truncated,
    }


def _tool_edit_file(box: ToolBox, args: dict[str, Any]) -> dict[str, Any]:
    path = _require_str(args, "path")
    old_string = _require_str(args, "old_string")
    new_string = _require_str(args, "new_string")
    if old_string == "":
        raise ValueError("参数 'old_string' 不能为空")
    if old_string == new_string:
        raise ValueError("old_string 与 new_string 相同，无需编辑")

    resolved = box.workspace.resolve_safe(path)
    if not resolved.is_file():
        return _fail(f"[TOOL] 文件不存在: {path}", path=path)

    content = resolved.read_text(encoding="utf-8", errors="replace")
    occurrence_count = content.count(old_string)
    if occurrence_count == 0:
        total_lines = len(content.splitlines())
        return _fail(
            f"[EDIT] 未找到目标片段，无法编辑 {path}（文件共 {total_lines} 行）。"
            "请先 read_file 确认原文与缩进完全一致。",
            path=path,
            occurrences=0,
        )
    if occurrence_count > 1:
        positions: list[int] = []
        cursor = 0
        while True:
            idx = content.find(old_string, cursor)
            if idx == -1:
                break
            positions.append(content.count("\n", 0, idx) + 1)
            cursor = idx + 1
        line_list = ", ".join(str(n) for n in positions)
        return _fail(
            f"[EDIT] 目标片段在 {path} 中出现 {occurrence_count} 次（行 {line_list}），"
            "必须严格唯一匹配。请提供更多上下文使 old_string 唯一。",
            path=path,
            occurrences=occurrence_count,
            lines=positions,
        )

    updated = content.replace(old_string, new_string, 1)
    resolved.write_text(updated, encoding="utf-8", newline="")
    return {
        "ok": True,
        "path": box.workspace.relative(resolved),
        "replacements": 1,
        "bytes_written": len(updated.encode("utf-8")),
    }


def _tool_write_file(box: ToolBox, args: dict[str, Any]) -> dict[str, Any]:
    path = _require_str(args, "path")
    content = args.get("content")
    if not isinstance(content, str):
        raise ValueError("参数 'content' 必须为字符串")
    resolved = box.workspace.resolve_safe(path)
    if resolved.is_dir():
        return _fail(f"[TOOL] 目标是目录，无法写入: {path}", path=path)

    resolved.parent.mkdir(parents=True, exist_ok=True)
    resolved.write_text(content, encoding="utf-8", newline="")
    return {
        "ok": True,
        "path": box.workspace.relative(resolved),
        "bytes_written": len(content.encode("utf-8")),
    }


def _tool_search_docs(box: ToolBox, args: dict[str, Any]) -> dict[str, Any]:
    query = _require_str(args, "query")
    k = _optional_int(args, "k")
    if k is None:
        k = 3
    if k <= 0:
        raise ValueError("参数 'k' 必须为正整数")
    kb = box.knowledge_base
    if kb is None:
        kb = KnowledgeBase()
        box.knowledge_base = kb
    try:
        hits = kb.search(query, k=k)
    except KnowledgeError as exc:
        return _fail(f"[TOOL] 知识库检索失败: {exc}")
    return {
        "ok": True,
        "query": query,
        "hits": [hit.to_dict() for hit in hits],
        "formatted": kb.format_hits(hits),
    }


def _tool_run_tests(box: ToolBox, args: dict[str, Any]) -> dict[str, Any]:
    raw_args = args.get("args", "")
    if isinstance(raw_args, list):
        if not all(isinstance(item, str) for item in raw_args):
            raise ValueError("参数 'args' 列表元素必须全部为字符串")
        extra_args = list(raw_args)
    elif isinstance(raw_args, str):
        extra_args = shlex.split(raw_args, posix=(os.name != "nt"))
    else:
        raise ValueError("参数 'args' 必须为字符串或字符串列表")

    timeout_raw = args.get("timeout")
    if timeout_raw is None:
        timeout = _DEFAULT_TEST_TIMEOUT
    elif isinstance(timeout_raw, (int, float)) and not isinstance(timeout_raw, bool):
        timeout = min(max(float(timeout_raw), 1.0), _MAX_TEST_TIMEOUT)
    else:
        raise ValueError("参数 'timeout' 必须为数字")

    command = [box.python_executable, "-m", "pytest", *extra_args]
    display_command = "python -m pytest" + (" " + " ".join(extra_args) if extra_args else "")
    try:
        completed = subprocess.run(
            command,
            cwd=str(box.workspace.root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            shell=False,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        return {
            "ok": False,
            "command": display_command,
            "exit_code": -1,
            "passed": False,
            "timed_out": True,
            "error": f"[TOOL] 测试执行超时（>{timeout:.0f}s）",
            "stdout": _coerce_text(exc.stdout),
            "stderr": _coerce_text(exc.stderr),
        }
    except FileNotFoundError as exc:
        return _fail(f"[TOOL] 无法启动测试进程: {exc}", command=display_command)
    except OSError as exc:
        return _fail(f"[TOOL] 测试进程启动失败: {exc}", command=display_command)

    return {
        "ok": completed.returncode == 0,
        "command": display_command,
        "exit_code": completed.returncode,
        "passed": completed.returncode == 0,
        "timed_out": False,
        "stdout": completed.stdout,
        "stderr": completed.stderr,
    }


def _coerce_text(value: str | bytes | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


def _tool_git_diff(box: ToolBox, args: dict[str, Any]) -> dict[str, Any]:
    target = args.get("path")
    command = ["git", "diff", "--no-color"]
    if target is not None:
        if not isinstance(target, str):
            raise ValueError("参数 'path' 必须为字符串")
        # 限定到工作区内相对路径，避免借用 git 参数注入
        resolved_target = box.workspace.resolve_safe(target)
        command += ["--", box.workspace.relative(resolved_target)]
    try:
        completed = subprocess.run(
            command,
            cwd=str(box.workspace.root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            shell=False,
            check=False,
        )
    except FileNotFoundError:
        return _fail("[TOOL] 未找到 git 可执行文件")
    except subprocess.TimeoutExpired:
        return _fail("[TOOL] git diff 执行超时")
    except OSError as exc:
        return _fail(f"[TOOL] git diff 执行失败: {exc}")

    if completed.returncode != 0:
        return _fail(
            f"[TOOL] git diff 返回退出码 {completed.returncode}: {completed.stderr.strip()}",
            exit_code=completed.returncode,
        )
    return {
        "ok": True,
        "diff": completed.stdout,
        "exit_code": 0,
        "has_changes": bool(completed.stdout.strip()),
    }


def _build_tool_specs() -> list[ToolSpec]:
    """构造 7 个核心工具的静态定义与 Stage ACL。"""
    return [
        ToolSpec(
            name="read_file",
            description="读取工作区内文本文件（返回带行号内容，可按行号区间读取）。",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "工作区内相对路径"},
                    "start_line": {"type": "integer", "description": "起始行号（从 1 开始）"},
                    "end_line": {"type": "integer", "description": "结束行号（含）"},
                },
                "required": ["path"],
            },
            stages=_READONLY_STAGES,
            requires_approval=False,
            handler=_tool_read_file,
        ),
        ToolSpec(
            name="list_files",
            description="列出工作区目录结构（自动忽略 .git / __pycache__ 等目录）。",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "目录相对路径，默认 ."},
                    "max_depth": {"type": "integer", "description": "最大遍历深度，默认 4"},
                },
                "required": [],
            },
            stages=_READONLY_STAGES,
            requires_approval=False,
            handler=_tool_list_files,
        ),
        ToolSpec(
            name="search_docs",
            description="在本地 Python / Git / pytest 知识库中执行 BM25 检索，返回带 source URL 的片段。",
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "检索关键词或报错信息"},
                    "k": {"type": "integer", "description": "返回条数，默认 3"},
                },
                "required": ["query"],
            },
            stages=_READONLY_STAGES,
            requires_approval=False,
            handler=_tool_search_docs,
        ),
        ToolSpec(
            name="edit_file",
            description="精准替换文件中唯一匹配的片段（old_string 必须严格出现 1 次）。",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "工作区内相对路径"},
                    "old_string": {"type": "string", "description": "待替换的原始片段，必须唯一"},
                    "new_string": {"type": "string", "description": "替换后的新片段"},
                },
                "required": ["path", "old_string", "new_string"],
            },
            stages=frozenset({"coding"}),
            requires_approval=True,
            handler=_tool_edit_file,
        ),
        ToolSpec(
            name="write_file",
            description="创建或覆盖工作区内文件（自动创建父目录）。",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "工作区内相对路径"},
                    "content": {"type": "string", "description": "完整文件内容"},
                },
                "required": ["path", "content"],
            },
            stages=frozenset({"coding"}),
            requires_approval=True,
            handler=_tool_write_file,
        ),
        ToolSpec(
            name="git_diff",
            description="查看工作区当前的 git diff（可限定单个文件路径）。",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "可选，限定 diff 的相对路径"},
                },
                "required": [],
            },
            stages=frozenset({"review"}),
            requires_approval=False,
            handler=_tool_git_diff,
        ),
        ToolSpec(
            name="run_tests",
            description="在工作区根目录执行 pytest 并返回退出码与输出。",
            parameters={
                "type": "object",
                "properties": {
                    "args": {"type": "string", "description": "追加给 pytest 的参数，默认空"},
                    "timeout": {"type": "number", "description": "超时秒数，默认 120"},
                },
                "required": [],
            },
            stages=frozenset({"validation"}),
            requires_approval=True,
            handler=_tool_run_tests,
        ),
    ]


# 静态 ACL 摘要，供 UI 能力面板展示与测试断言
STAGE_TOOL_ALLOWLIST: dict[str, frozenset[str]] = {
    stage: frozenset(spec.name for spec in _build_tool_specs() if stage in spec.stages)
    for stage in DEFAULT_STAGE_ORDER
}
