---
name: env-build-doctor
description: 排查 Python 解释器、虚拟环境、依赖安装、Git 安全目录与 pytest 收集阶段的构建环境问题
stage: issue_diagnosis, validation
---

# 环境与构建诊断（env-build-doctor）

当问题表现为“命令找不到 / 导入失败 / 收集阶段直接报错 / Git 拒绝访问仓库”而非业务断言失败时使用本 Skill。

## 排查顺序

1. **确认解释器与虚拟环境**：核对 `python --version`、`sys.executable`、`sys.prefix` 是否与项目预期一致；优先使用项目内 `python -m pytest` 而非裸 `pytest`，避免 PATH 指向其他环境。
2. **确认依赖是否缺失**：`ModuleNotFoundError: No module named 'xxx'` 时，先判断 `xxx` 是第三方包（检查 `pyproject.toml` / `requirements.txt` 是否声明）还是项目内模块（`src` 布局需要 `PYTHONPATH=src` 或 `pythonpath` 配置）。
3. **确认导入路径**：`src/` 布局项目在仓库根运行 `PYTHONPATH=src python -m pytest`；不要在 `src/` 目录内部运行测试，否则顶层包导入会错位。
4. **Git 安全目录**：`fatal: detected dubious ownership in repository` 属于 Git 2.35+ 的目录属主保护，不要删除 `.git`；在确认仓库可信后按提示通过 `git config --global --add safe.directory <path>` 放行。
5. **pytest 收集阶段错误**：`ERROR collecting ...` / `Interrupted: N errors during collection` 先单独运行 `python -m pytest --collect-only -q` 定位具体文件；`conftest.py` 导入失败会级联影响整棵目录。
6. **编码与路径**：Windows 下设置 `PYTHONUTF8=1` 可避免默认 GBK 解码导致的 `UnicodeDecodeError`；路径拼接统一用 `pathlib.Path`，避免混用 `\` 与 `/`。

## 输出要求

- 每条结论必须附带可核对的证据：具体文件路径、行号或命令输出片段。
- 未实际执行命令时，不得断言“环境已正常”。
- 给出唯一一个最可能的 `next_action`，例如“在仓库根以 `PYTHONPATH=src python -m pytest --collect-only -q` 复现收集错误”。
