# Strongback

面向工程研发（主场景 Android / Kotlin）的**零第三方依赖、事件溯源、确定性 Agent Harness**。

## 核心特性

- **零运行时依赖**：基于 Python 3.11+ 标准库与内置 `sqlite3` (FTS5) 构建。
- **事件溯源与断点恢复**：全量状态落盘至 `events.jsonl`（`flush + fsync`），支持 `kill -9` 后 `resume` 续跑与纯离线 `replay`。
- **两段式 Skills 加载**：Catalog 轻量注入 + 按阶段按需注入 `SKILL.md` 正文，避免上下文膨胀。
- **本地运行时知识库**：SQLite FTS5 + BM25 检索，强制附带 `source` 来源链接。
- **四阶段有界闭环**：`Issue Diagnosis → Coding → Review → Validation`，支持 Review 打回或测试失败后携带上下文有界重试。
- **阶段权限分级与沙箱**：按阶段隔离工具读写权限，内置路径逃逸拦截、`edit_file` 唯一性校验与默认禁 Shell 策略。

## 文档导航

- [实施指南](Strongback-实施指南.md)
- [产品设计与技术方案](docs/01-产品设计与技术方案.md)
- [项目计划](docs/02-项目计划.md)
- [UI / UX 设计规范](docs/03-UI-UX设计.md)
- [开发文档](docs/04-开发文档.md)
- [测试文档](docs/05-测试文档.md)

## 快速验证

```powershell
\$env:PYTHONPATH = "src"
python -m strongback --version
python -m pytest -q
```
