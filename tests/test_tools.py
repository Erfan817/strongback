"""tools.py 单元测试：路径沙箱、Stage ACL、审批挂起、精准编辑与 7 个核心工具。"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from strongback.tools import (
    STAGE_TOOL_ALLOWLIST,
    SandboxError,
    ToolBox,
    Workspace,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
DEMO_WORKSPACE = REPO_ROOT / "examples" / "demo_py_workspace"


@pytest.fixture()
def workspace(tmp_path: Path) -> Path:
    """构造带若干文件的隔离工作区。"""
    root = tmp_path / "ws"
    root.mkdir()
    (root / "calc.py").write_text(
        "def add(a, b):\n    return a + b\n\n\n"
        "def dup(a):\n    return a\n\n\n"
        "def dup2(a):\n    return a\n",
        encoding="utf-8",
    )
    (root / "sub").mkdir()
    (root / "sub" / "data.txt").write_text("hello\nworld\n", encoding="utf-8")
    return root


def test_sandbox_blocks_traversal_absolute_and_symlink(workspace: Path, tmp_path: Path) -> None:
    """路径逃逸、绝对路径与越界符号链接均返回 [SANDBOX] 拒绝。"""
    outside = tmp_path / "secret.txt"
    outside.write_text("top-secret", encoding="utf-8")
    box = ToolBox(workspace)

    for bad_path in ("../secret.txt", "../../etc/passwd", str(outside), "sub/../../secret.txt"):
        result = box.execute("issue_diagnosis", "read_file", {"path": bad_path})
        assert result["ok"] is False
        assert "[SANDBOX]" in result["error"], result

    link = workspace / "escape_link.txt"
    try:
        link.symlink_to(outside)
        linked = True
    except (OSError, NotImplementedError):
        # Windows 无开发者模式时普通用户无法创建符号链接，退化为直接验证解析后的越界判定
        linked = False

    if linked:
        result = box.execute("issue_diagnosis", "read_file", {"path": "escape_link.txt"})
        assert result["ok"] is False
        assert "[SANDBOX]" in result["error"]

        # list_files 不展示越界符号链接
        listed = box.execute("issue_diagnosis", "list_files", {})
        assert listed["ok"] is True
        assert "escape_link.txt" not in listed["entries"]
    else:
        ws = Workspace(workspace)
        real_resolve = Path.resolve

        def fake_resolve(self: Path, *args: Any, **kwargs: Any) -> Path:
            if self.name == "escape_virtual.txt":
                return real_resolve(outside)
            return real_resolve(self, *args, **kwargs)

        monkeypatch = pytest.MonkeyPatch()
        try:
            monkeypatch.setattr(Path, "resolve", fake_resolve)
            with pytest.raises(SandboxError) as exc_info:
                ws.resolve_safe("escape_virtual.txt")
            assert "[SANDBOX]" in str(exc_info.value)
        finally:
            monkeypatch.undo()


def test_resolve_safe_allows_inside_and_blocks_empty(workspace: Path) -> None:
    ws = Workspace(workspace)
    assert ws.resolve_safe("sub/data.txt") == (workspace / "sub" / "data.txt").resolve()
    assert ws.resolve_safe(".") == workspace.resolve()
    with pytest.raises(SandboxError):
        ws.resolve_safe("")


def test_stage_acl_blocks_write_in_readonly_stages(workspace: Path) -> None:
    """issue_diagnosis 与 review 阶段禁止 write_file / edit_file；coding 允许。"""
    box = ToolBox(workspace)

    for stage in ("issue_diagnosis", "review"):
        write_res = box.execute(stage, "write_file", {"path": "new.py", "content": "x = 1\n"})
        edit_res = box.execute(
            stage, "edit_file", {"path": "calc.py", "old_string": "a + b", "new_string": "b + a"}
        )
        assert write_res["ok"] is False and "[ACL]" in write_res["error"]
        assert edit_res["ok"] is False and "[ACL]" in edit_res["error"]

    coding_edit = box.execute(
        "coding", "edit_file", {"path": "calc.py", "old_string": "a + b", "new_string": "b + a"}
    )
    assert coding_edit["ok"] is True

    # git_diff 仅 review 可用，run_tests 仅 validation 可用
    blocked_git = box.execute("coding", "git_diff", {})
    assert blocked_git["ok"] is False and "[ACL]" in blocked_git["error"]
    blocked_tests = box.execute("review", "run_tests", {})
    assert blocked_tests["ok"] is False and "[ACL]" in blocked_tests["error"]

    assert STAGE_TOOL_ALLOWLIST["issue_diagnosis"] == {
        "read_file",
        "list_files",
        "search_docs",
    }
    assert "edit_file" not in STAGE_TOOL_ALLOWLIST["review"]
    assert "run_tests" in STAGE_TOOL_ALLOWLIST["validation"]


def test_unknown_tool_and_stage_return_structured_errors(workspace: Path) -> None:
    box = ToolBox(workspace)
    bad_tool = box.execute("coding", "rm_rf", {})
    assert bad_tool["ok"] is False and "[ACL]" in bad_tool["error"]
    bad_stage = box.execute("deploy", "read_file", {"path": "calc.py"})
    assert bad_stage["ok"] is False and "[ACL]" in bad_stage["error"]
    bad_args = box.execute("coding", "write_file", {"path": "x.py"})
    assert bad_args["ok"] is False


def test_read_and_list_files(workspace: Path) -> None:
    box = ToolBox(workspace)
    res = box.execute("issue_diagnosis", "read_file", {"path": "sub/data.txt", "start_line": 2})
    assert res["ok"] is True
    assert res["content"] == "2: world"
    assert res["total_lines"] == 2

    missing = box.execute("issue_diagnosis", "read_file", {"path": "nope.py"})
    assert missing["ok"] is False

    listed = box.execute("issue_diagnosis", "list_files", {"max_depth": 2})
    assert listed["ok"] is True
    assert "calc.py" in listed["entries"]
    assert "sub/" in listed["entries"]
    assert "sub/data.txt" in listed["entries"]


def test_edit_file_requires_unique_match_with_line_hints(workspace: Path) -> None:
    """edit_file 在 0 次或 >= 2 次匹配时拒绝并提示行号。"""
    box = ToolBox(workspace)

    zero = box.execute(
        "coding",
        "edit_file",
        {"path": "calc.py", "old_string": "not_exists()", "new_string": "x"},
    )
    assert zero["ok"] is False
    assert "[EDIT]" in zero["error"]
    assert "行" in zero["error"]

    multi = box.execute(
        "coding", "edit_file", {"path": "calc.py", "old_string": "return a\n", "new_string": "return a + 1\n"}
    )
    assert multi["ok"] is False
    assert "[EDIT]" in multi["error"]
    assert multi["occurrences"] == 2
    assert multi["lines"] == [6, 10]
    assert "6, 10" in multi["error"]

    # 原文件未被破坏
    assert (workspace / "calc.py").read_text(encoding="utf-8").count("return a\n") == 2

    ok = box.execute(
        "coding",
        "edit_file",
        {"path": "calc.py", "old_string": "def add(a, b):\n    return a + b", "new_string": "def add(a, b):\n    return b + a"},
    )
    assert ok["ok"] is True
    assert "return b + a" in (workspace / "calc.py").read_text(encoding="utf-8")


def test_write_file_creates_parent_directories(workspace: Path) -> None:
    box = ToolBox(workspace)
    res = box.execute("coding", "write_file", {"path": "pkg/new/mod.py", "content": "X = 1\n"})
    assert res["ok"] is True
    assert (workspace / "pkg" / "new" / "mod.py").read_text(encoding="utf-8") == "X = 1\n"


def test_approval_gate_allows_and_rejects(workspace: Path) -> None:
    """高危工具经审批门放行或被拒；拒绝时不产生副作用。"""
    calls: list[tuple[str, str, dict[str, Any]]] = []

    def deny(stage: str, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        calls.append((stage, tool, args))
        return {"approved": False, "reason": "演示拒绝"}

    box = ToolBox(workspace)
    denied = box.execute(
        "coding",
        "write_file",
        {"path": "blocked.py", "content": "x = 1\n"},
        approval_gate=deny,
    )
    assert denied["ok"] is False
    assert "[APPROVAL]" in denied["error"]
    assert "演示拒绝" in denied["error"]
    assert not (workspace / "blocked.py").exists()
    assert calls and calls[0][0] == "coding" and calls[0][1] == "write_file"

    approved_calls: list[str] = []

    def allow(stage: str, tool: str, _args: dict[str, Any]) -> bool:
        approved_calls.append(tool)
        return True

    ok = box.execute(
        "coding",
        "write_file",
        {"path": "allowed.py", "content": "x = 1\n"},
        approval_gate=allow,
    )
    assert ok["ok"] is True
    assert approved_calls == ["write_file"]

    # 只读工具不触发审批
    box.execute("issue_diagnosis", "read_file", {"path": "calc.py"}, approval_gate=deny)
    assert len(calls) == 1

    # 桌面模式 require_approval=True 且无审批通道时必须拒绝
    strict = ToolBox(workspace, require_approval=True)
    strict_res = strict.execute("coding", "write_file", {"path": "strict.py", "content": "x"})
    assert strict_res["ok"] is False
    assert "[APPROVAL]" in strict_res["error"]


def test_search_docs_returns_hits_with_source(workspace: Path) -> None:
    box = ToolBox(workspace)
    res = box.execute("issue_diagnosis", "search_docs", {"query": "ZeroDivisionError traceback", "k": 2})
    assert res["ok"] is True
    assert res["hits"]
    assert all(hit["source"].startswith("http") for hit in res["hits"])
    assert "source:" in res["formatted"]


def test_run_tests_detects_failure_and_success_on_demo_workspace(tmp_path: Path) -> None:
    """在演示工作区副本上验证 run_tests 的退出码、输出与编辑修复闭环。"""
    if not DEMO_WORKSPACE.is_dir():
        pytest.skip("examples/demo_py_workspace 不存在")
    workdir = tmp_path / "demo"
    shutil.copytree(DEMO_WORKSPACE, workdir)
    box = ToolBox(workdir)

    failed = box.execute("validation", "run_tests", {"args": "-q"})
    assert failed["ok"] is False
    assert failed["exit_code"] == 1
    assert "failed" in failed["stdout"] or "FAILED" in failed["stdout"]

    fix = box.execute(
        "coding",
        "edit_file",
        {
            "path": "calc.py",
            "old_string": '    """返回 numerator / denominator；当前实现未处理 denominator 为 0 的情况。"""\n    return numerator / denominator',
            "new_string": '    """返回 numerator / denominator；denominator 为 0 时返回 0.0。"""\n    if denominator == 0:\n        return 0.0\n    return numerator / denominator',
        },
    )
    assert fix["ok"] is True

    passed = box.execute("validation", "run_tests", {"args": "-q"})
    assert passed["ok"] is True
    assert passed["exit_code"] == 0


def test_git_diff_reports_changes(tmp_path: Path) -> None:
    if shutil.which("git") is None:
        pytest.skip("当前环境未安装 git")
    repo = tmp_path / "gitws"
    repo.mkdir()
    (repo / "a.txt").write_text("one\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "add", "."], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init"],
        cwd=repo,
        check=True,
    )
    (repo / "a.txt").write_text("two\n", encoding="utf-8")

    box = ToolBox(repo)
    res = box.execute("review", "git_diff", {"path": "a.txt"})
    assert res["ok"] is True
    assert res["has_changes"] is True
    assert "-one" in res["diff"] and "+two" in res["diff"]

    escape = box.execute("review", "git_diff", {"path": "../outside.txt"})
    assert escape["ok"] is False and "[SANDBOX]" in escape["error"]


def test_tool_schemas_filtered_by_stage(workspace: Path) -> None:
    box = ToolBox(workspace)
    assert len(box.tool_names) == 7
    diag_names = {schema["name"] for schema in box.schemas("issue_diagnosis")}
    assert diag_names == {"read_file", "list_files", "search_docs"}
    coding_names = {schema["name"] for schema in box.schemas("coding")}
    assert {"read_file", "list_files", "search_docs", "edit_file", "write_file"} == coding_names
    assert len(box.schemas()) == 7


def test_disabled_tools_are_hidden_and_rejected(workspace: Path) -> None:
    """关闭知识库能力开关后 search_docs 不再暴露且调用返回 [DISABLED]。"""
    box = ToolBox(workspace, disabled_tools=frozenset({"search_docs"}))
    names = {schema["name"] for schema in box.schemas("issue_diagnosis")}
    assert "search_docs" not in names
    res = box.execute("issue_diagnosis", "search_docs", {"query": "traceback"})
    assert res["ok"] is False and "[DISABLED]" in res["error"]
    # 其余只读工具不受影响
    assert box.execute("issue_diagnosis", "list_files", {})["ok"] is True
