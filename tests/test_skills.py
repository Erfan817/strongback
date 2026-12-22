"""两段式 Skills 加载器单元测试：Frontmatter 解析、Catalog 隔离与按阶段注入。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from strongback.cli import main as cli_main
from strongback.harness import AgentHarness
from strongback.model import ScriptedModel
from strongback.skills import (
    SkillError,
    SkillLoader,
    default_skills_root,
    parse_frontmatter,
    parse_skill_text,
)

REPO_SKILLS_ROOT = Path(__file__).resolve().parents[1] / "skills"

# 仅出现在各 Skill 正文、不会出现在 Catalog description 中的特征短语
TRACEBACK_BODY_PHRASE = "从下往上读栈"
REVIEW_BODY_PHRASE = "本阶段只读"
ENV_BODY_PHRASE = "排查顺序"


def _write_skill(root: Path, dir_name: str, content: str) -> Path:
    skill_dir = root / dir_name
    skill_dir.mkdir(parents=True, exist_ok=True)
    path = skill_dir / "SKILL.md"
    path.write_text(content, encoding="utf-8")
    return path


def test_parse_frontmatter_handles_quotes_comments_and_list_stages() -> None:
    text = (
        "---\n"
        "# 注释行\n"
        "name: 'demo-skill'\n"
        'description: "带冒号: 的描述"\n'
        "stage: [issue_diagnosis, validation]\n"
        "---\n\n"
        "正文内容\n"
    )
    meta, body = parse_frontmatter(text)
    assert meta["name"] == "demo-skill"
    assert meta["description"] == "带冒号: 的描述"
    assert body == "正文内容"

    skill = parse_skill_text(text, origin="demo")
    assert skill.stages == ("issue_diagnosis", "validation")


def test_parse_frontmatter_rejects_missing_or_unclosed_delimiter() -> None:
    with pytest.raises(SkillError, match="Frontmatter 缺失"):
        parse_frontmatter("name: x\n")
    with pytest.raises(SkillError, match="未闭合"):
        parse_frontmatter("---\nname: x\n")
    with pytest.raises(SkillError, match="缺少冒号"):
        parse_frontmatter("---\nbroken-line\n---\nbody\n")


def test_parse_skill_rejects_missing_fields_unknown_stage_and_empty_body() -> None:
    with pytest.raises(SkillError, match="缺少必填字段"):
        parse_skill_text("---\nname: a\ndescription: d\n---\nbody\n")
    with pytest.raises(SkillError, match="正文为空"):
        parse_skill_text("---\nname: a\ndescription: d\nstage: review\n---\n")
    with pytest.raises(SkillError, match="未知阶段"):
        parse_skill_text("---\nname: a\ndescription: d\nstage: deploy\n---\nbody\n")
    with pytest.raises(SkillError, match="stage 不能为空"):
        parse_skill_text("---\nname: a\ndescription: d\nstage: []\n---\nbody\n")


def test_repo_skills_catalog_has_three_skills_without_body() -> None:
    loader = SkillLoader(REPO_SKILLS_ROOT)
    catalog = loader.catalog()
    names = [entry["name"] for entry in catalog]
    assert names == ["code-review", "env-build-doctor", "traceback-diagnose"]

    for entry in catalog:
        assert set(entry.keys()) == {"name", "description", "stages"}
        assert entry["description"]

    rendered = loader.render_catalog()
    assert "traceback-diagnose" in rendered
    assert TRACEBACK_BODY_PHRASE not in rendered
    assert REVIEW_BODY_PHRASE not in rendered
    assert ENV_BODY_PHRASE not in rendered


def test_load_for_stage_isolates_bodies() -> None:
    loader = SkillLoader(REPO_SKILLS_ROOT)

    diag_names = [s.name for s in loader.load_for_stage("issue_diagnosis")]
    assert diag_names == ["env-build-doctor", "traceback-diagnose"]

    diag_prompt = loader.build_stage_system_prompt("issue_diagnosis")
    assert TRACEBACK_BODY_PHRASE in diag_prompt
    assert ENV_BODY_PHRASE in diag_prompt
    # Catalog 仍包含全部技能名称，但绝不能夹带 review 阶段 Skill 的正文
    assert "code-review" in diag_prompt
    assert REVIEW_BODY_PHRASE not in diag_prompt

    review_prompt = loader.build_stage_system_prompt("review")
    assert REVIEW_BODY_PHRASE in review_prompt
    assert TRACEBACK_BODY_PHRASE not in review_prompt
    assert ENV_BODY_PHRASE not in review_prompt

    validation_prompt = loader.build_stage_system_prompt("validation")
    assert ENV_BODY_PHRASE in validation_prompt
    assert TRACEBACK_BODY_PHRASE not in validation_prompt
    assert REVIEW_BODY_PHRASE not in validation_prompt


def test_unknown_stage_and_duplicate_names_raise(tmp_path: Path) -> None:
    loader = SkillLoader(REPO_SKILLS_ROOT)
    with pytest.raises(SkillError, match="未知阶段"):
        loader.load_for_stage("coding_plus")

    _write_skill(
        tmp_path,
        "a",
        "---\nname: dup\ndescription: first\nstage: review\n---\nbody a\n",
    )
    _write_skill(
        tmp_path,
        "b",
        "---\nname: dup\ndescription: second\nstage: coding\n---\nbody b\n",
    )
    with pytest.raises(SkillError, match="名称重复"):
        SkillLoader(tmp_path).catalog()


def test_missing_skill_file_and_empty_root(tmp_path: Path) -> None:
    (tmp_path / "broken").mkdir()
    with pytest.raises(SkillError, match="缺少 SKILL.md"):
        SkillLoader(tmp_path).catalog()

    empty = tmp_path / "empty"
    empty.mkdir()
    loader = SkillLoader(empty)
    assert loader.catalog() == []
    assert loader.load_for_stage("review") == []
    assert loader.render_catalog() == "可用 Skills 目录：（空）"


def test_harness_two_stage_injection_isolation(tmp_path: Path) -> None:
    """通过 AgentHarness.run_stage 验证两段式注入：初始仅 Catalog，阶段内只含命中正文。"""
    loader = SkillLoader(REPO_SKILLS_ROOT)
    catalog_only = loader.render_catalog()
    assert TRACEBACK_BODY_PHRASE not in catalog_only

    model = ScriptedModel(
        [
            json.dumps(
                {
                    "hypotheses": ["calc.py 中未校验除数为 0"],
                    "evidence": ["examples/demo_py_workspace/calc.py:3"],
                    "next_action": "在 divide 中处理除零",
                },
                ensure_ascii=False,
            )
        ]
    )
    harness = AgentHarness(tmp_path / "runs", model)
    result = harness.run_stage(
        "run-skill",
        "issue_diagnosis",
        "修复 ZeroDivisionError",
        system_prompt=loader.build_stage_system_prompt("issue_diagnosis"),
    )
    assert result.passed is True

    system_message = model.recorded_calls[0]["messages"][0]["content"]
    assert "traceback-diagnose" in system_message
    assert TRACEBACK_BODY_PHRASE in system_message
    assert REVIEW_BODY_PHRASE not in system_message


def test_cli_skills_and_knowledge_commands(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    skills_root = str(REPO_SKILLS_ROOT)
    assert cli_main(["skills", "--skills-dir", skills_root, "--json"]) == 0
    catalog = json.loads(capsys.readouterr().out)
    assert len(catalog["skills"]) == 3

    assert cli_main(["skills", "--skills-dir", skills_root, "--stage", "review"]) == 0
    review_prompt = capsys.readouterr().out
    assert REVIEW_BODY_PHRASE in review_prompt
    assert TRACEBACK_BODY_PHRASE not in review_prompt

    assert cli_main(["skills", "--skills-dir", skills_root, "--name", "traceback-diagnose"]) == 0
    assert TRACEBACK_BODY_PHRASE in capsys.readouterr().out

    assert cli_main(["skills", "--skills-dir", skills_root, "--name", "no-such-skill"]) == 1
    capsys.readouterr()

    bad_dir = tmp_path / "bad-skills"
    _write_skill(bad_dir, "x", "no-frontmatter\n")
    assert cli_main(["skills", "--skills-dir", str(bad_dir)]) == 1
    capsys.readouterr()


def test_default_skills_root_points_to_repo_skills() -> None:
    root = default_skills_root()
    assert root.name == "skills"
    assert (root / "traceback-diagnose" / "SKILL.md").is_file()
