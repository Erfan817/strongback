"""Strongback 两段式 Skills 加载器（Frontmatter 解析、Catalog 生成、按 Stage 注入正文）。

架构铁律（见 AGENTS.md 第 2.4 条）：
- 第一段：初始 System Prompt 仅注入所有 Skill 的 ``name + description`` 目录（Catalog），
  绝不包含 ``SKILL.md`` 正文；
- 第二段：仅在进入对应阶段时，按 ``stage`` 匹配并仅注入命中 Skill 的正文。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from strongback.store import DEFAULT_STAGE_ORDER

# Skill 允许声明的阶段集合（严格对应四阶段流水线）
VALID_SKILL_STAGES: frozenset[str] = frozenset(DEFAULT_STAGE_ORDER)

_REQUIRED_FIELDS: tuple[str, ...] = ("name", "description", "stage")
_SKILL_FILENAME = "SKILL.md"


class SkillError(RuntimeError):
    """Skill 文件缺失、Frontmatter 非法、字段缺失或阶段未知时抛出的异常。"""


@dataclass(frozen=True, slots=True)
class Skill:
    """单个已解析的 Skill 实体（正文不进入 Catalog）。"""

    name: str
    description: str
    stages: tuple[str, ...]
    body: str
    path: Path

    def to_catalog_entry(self) -> dict[str, Any]:
        """返回仅含目录信息（name + description + stage）的 Catalog 条目，禁止夹带正文。"""
        return {
            "name": self.name,
            "description": self.description,
            "stages": list(self.stages),
        }


def parse_frontmatter(text: str, *, origin: str = "<memory>") -> tuple[dict[str, str], str]:
    """解析 Markdown 顶部的 ``---`` 分隔 Frontmatter，返回 (字段字典, 正文)。

    支持 ``key: value`` 单行声明，``key: a, b`` 逗号列表，以及 ``[a, b]`` 行内列表；
    值两侧成对的单/双引号会被剥离。缺少闭合分隔符时抛出 :class:`SkillError`。
    """
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        raise SkillError(f"Frontmatter 缺失：{origin} 必须以独占一行的 '---' 开头")

    end_index: int | None = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_index = idx
            break
    if end_index is None:
        raise SkillError(f"Frontmatter 未闭合：{origin} 缺少结束分隔符 '---'")

    meta: dict[str, str] = {}
    for raw_line in lines[1:end_index]:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if ":" not in line:
            raise SkillError(f"Frontmatter 行格式非法（缺少冒号）：{origin} -> {raw_line!r}")
        key, value = line.split(":", 1)
        key = key.strip()
        value = value.strip()
        if not key:
            raise SkillError(f"Frontmatter 字段名为空：{origin} -> {raw_line!r}")
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        meta[key] = value

    body = "\n".join(lines[end_index + 1 :]).strip()
    return meta, body


def _parse_stages(raw_stage: str, *, origin: str) -> tuple[str, ...]:
    """解析 ``stage`` 字段（支持单值、逗号分隔或 ``[a, b]`` 列表），并校验属于四阶段。"""
    value = raw_stage.strip()
    if value.startswith("[") and value.endswith("]"):
        value = value[1:-1]
    stages = tuple(part.strip() for part in re.split(r"[,，]", value) if part.strip())
    if not stages:
        raise SkillError(f"Skill stage 不能为空：{origin}")
    for stage in stages:
        if stage not in VALID_SKILL_STAGES:
            raise SkillError(
                f"Skill 声明了未知阶段 {stage!r}：{origin}（合法阶段：{', '.join(DEFAULT_STAGE_ORDER)}）"
            )
    # 去重并保留声明顺序
    return tuple(dict.fromkeys(stages))


def parse_skill_file(path: Path) -> Skill:
    """读取并校验单个 ``SKILL.md`` 文件。"""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise SkillError(f"无法读取 Skill 文件 {path}: {exc}") from exc

    return parse_skill_text(text, origin=str(path), path=path)


def parse_skill_text(text: str, *, origin: str = "<memory>", path: Path | None = None) -> Skill:
    """从 Markdown 文本解析并校验 Skill 实体。"""
    meta, body = parse_frontmatter(text, origin=origin)
    missing = [field for field in _REQUIRED_FIELDS if not meta.get(field, "").strip()]
    if missing:
        raise SkillError(f"Skill Frontmatter 缺少必填字段 {', '.join(missing)}：{origin}")
    if not body:
        raise SkillError(f"Skill 正文为空：{origin}")

    name = meta["name"].strip()
    stages = _parse_stages(meta["stage"], origin=origin)
    return Skill(
        name=name,
        description=meta["description"].strip(),
        stages=stages,
        body=body,
        path=path or Path(f"<memory>/{name}/{_SKILL_FILENAME}"),
    )


def default_skills_root() -> Path:
    """定位默认 Skills 根目录：优先当前工作目录下的 ``skills/``，否则回退至仓库根。"""
    cwd_candidate = Path.cwd() / "skills"
    if cwd_candidate.is_dir():
        return cwd_candidate
    return Path(__file__).resolve().parents[2] / "skills"


def default_knowledge_root() -> Path:
    """定位默认知识库根目录：优先当前工作目录下的 ``knowledge/``，否则回退至仓库根。"""
    cwd_candidate = Path.cwd() / "knowledge"
    if cwd_candidate.is_dir():
        return cwd_candidate
    return Path(__file__).resolve().parents[2] / "knowledge"


class SkillLoader:
    """两段式 Skill 加载器：``catalog()`` 仅暴露目录，``load_for_stage()`` 按阶段取正文。"""

    def __init__(self, skills_root: Path | str | None = None) -> None:
        self.skills_root = Path(skills_root) if skills_root is not None else default_skills_root()

    def discover_paths(self) -> list[Path]:
        """列出 ``<root>/*/SKILL.md``，按目录名排序保证加载顺序确定。"""
        if not self.skills_root.is_dir():
            return []
        return sorted(
            (entry / _SKILL_FILENAME for entry in self.skills_root.iterdir() if entry.is_dir()),
            key=lambda p: p.parent.name,
        )

    def load_all(self) -> list[Skill]:
        """加载全部 Skill；文件缺失时返回空列表，解析失败或重名时抛出 :class:`SkillError`。"""
        skills: list[Skill] = []
        seen: dict[str, Path] = {}
        for path in self.discover_paths():
            if not path.is_file():
                raise SkillError(f"Skill 目录缺少 {_SKILL_FILENAME}: {path.parent}")
            skill = parse_skill_file(path)
            if skill.name in seen:
                raise SkillError(
                    f"Skill 名称重复 {skill.name!r}: {seen[skill.name]} 与 {path}"
                )
            seen[skill.name] = path
            skills.append(skill)
        return sorted(skills, key=lambda s: s.name)

    def catalog(self) -> list[dict[str, Any]]:
        """第一段加载：返回仅含 name / description / stages 的目录，不含任何正文。"""
        return [skill.to_catalog_entry() for skill in self.load_all()]

    def load_for_stage(self, stage: str) -> list[Skill]:
        """第二段加载：仅返回声明包含当前 ``stage`` 的 Skill（含正文）。"""
        if stage not in VALID_SKILL_STAGES:
            raise SkillError(f"未知阶段 {stage!r}（合法阶段：{', '.join(DEFAULT_STAGE_ORDER)}）")
        return [skill for skill in self.load_all() if stage in skill.stages]

    def get(self, name: str) -> Skill | None:
        """按名称查找单个 Skill，不存在时返回 ``None``。"""
        for skill in self.load_all():
            if skill.name == name:
                return skill
        return None

    def render_catalog(self) -> str:
        """将 Catalog 渲染为注入初始 System Prompt 的紧凑文本（不含正文）。"""
        entries = self.catalog()
        if not entries:
            return "可用 Skills 目录：（空）"
        lines = ["可用 Skills 目录（仅在对应阶段按需加载正文）："]
        for entry in entries:
            stages = ", ".join(entry["stages"])
            lines.append(f"- {entry['name']} [{stages}]: {entry['description']}")
        return "\n".join(lines)

    def render_stage_injection(self, stage: str) -> str:
        """构造某阶段的完整 Skill 注入文本：Catalog 摘要 + 命中 Skill 的正文。"""
        matched = self.load_for_stage(stage)
        if not matched:
            return f"当前阶段 `{stage}` 未匹配到任何 Skill。"
        parts = [f"当前阶段 `{stage}` 命中 Skills: {', '.join(s.name for s in matched)}"]
        for skill in matched:
            parts.append(f"## Skill: {skill.name}\n{skill.body}")
        return "\n\n".join(parts)

    def build_stage_system_prompt(
        self,
        stage: str,
        *,
        base_prompt: str | None = None,
    ) -> str:
        """组合阶段 System Prompt：基础指令 + 全量 Catalog + 当前阶段命中 Skill 正文。

        正文仅包含与 ``stage`` 匹配的 Skill；其他阶段 Skill 的正文绝不会出现。
        """
        base = base_prompt or (
            f"你是 Strongback 执行器，当前处于阶段 `{stage}`。"
            "请严格遵守阶段权限与输出契约；完成后输出结构化 JSON 结果。"
        )
        sections = [base, self.render_catalog()]
        matched = self.load_for_stage(stage)
        if matched:
            for skill in matched:
                sections.append(f"## 已注入 Skill: {skill.name}\n{skill.body}")
        return "\n\n".join(sections)
