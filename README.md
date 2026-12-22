# Strongback

面向 PC 研发排障（默认场景：Python / Git / `pytest`）的**桌面端 Agent Harness 工作台**：采用 **Electron（React + TypeScript）桌面外壳** 与 **LangGraph 编排的 Python Sidecar 内核** 双进程解耦架构。

## 核心特性

- **双进程解耦架构**：Electron 提供三栏可视化工作台（任务与开关控制、四阶段闭环与人工审批、实时 Trace 回放），底层由 Python 3.11+ Sidecar 通过本地 REST + SSE 驱动。
- **LangGraph 编排内核**：阶段流水线与阶段内循环基于 LangGraph `StateGraph`，复用图执行、条件回边与重试能力；`events.jsonl` 仍为唯一真相源。运行时依赖在 `pyproject.toml` 中显式声明（`langgraph` 及其必需依赖 `langchain-core`），存储、Sidecar、MCP 与沙箱基于标准库与内置 `sqlite3` (FTS5)。
- **事件溯源与断点恢复**：全量状态落盘至 `runs/<run_id>/events.jsonl`（`flush + fsync`），支持崩溃后 `resume` 幂等续跑与零模型调用离线 `replay`。
- **两段式 Skills 加载**：System Prompt 仅注入轻量 Catalog，进入对应阶段时按需注入 `SKILL.md` 正文。
- **本地运行时知识库**：SQLite FTS5 + BM25 检索，强制附带 `source` 来源溯源。
- **四阶段有界闭环与 Stage ACL**：`Issue Diagnosis → Coding → Review → Validation`，支持 Review `BLOCK` 或测试失败带上下文回退重试，按阶段隔离读写与 Shell 权限，高危操作支持桌面端「允许 / 拒绝」审批挂起。
- **`stdio` MCP Client**：基于标准库 `subprocess` + JSON-RPC 2.0 接入外部 MCP Server，复用 Stage ACL、事件日志与上下文截断。

## 文档导航

- [多 Agent 协同规范 (AGENTS.md)](AGENTS.md)
- [实施指南](Strongback-实施指南.md)
- [产品设计与技术方案](docs/01-产品设计与技术方案.md)
- [项目计划](docs/02-项目计划.md)
- [UI / UX 设计规范](docs/03-UI-UX设计.md)
- [开发文档](docs/04-开发文档.md)
- [测试文档](docs/05-测试文档.md)

## 快速验证（Python 内核）

```powershell
$env:PYTHONPATH = "src"
python -m pip install -e . pytest
python -m strongback --version
python -m pytest -v
```
