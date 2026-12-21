# Strongback 实施指南

> 面向工程研发（主场景 Android/Kotlin）的 **Agent Harness**
> 预计周期：4—6 周（每周 10—15 小时）

---

## 一、项目定位与核心价值

**一句话**：Strongback 是一个零第三方依赖的确定性 **Agent Harness**。它通过 **两段式 Skills**、**本地运行时知识库（SQLite FTS5）** 与 **阶段权限隔离的工具层**，驱动 Coding Agent 完成 **Issue Diagnosis → Coding → Review → Validation** 四阶段有界闭环，并将全量状态落盘为可断点恢复、可离线回放的 **JSONL 事件日志**，配套可复现的 **A/B 评测与 CI 门禁**。

### 相比旧版指南的核心升级

| 维度 | 旧版（ClientHarness） | 新版（Strongback） |
|---|---|---|
| **上下文管理** | 仅在参考清单提及，模块中缺失 | 新增 **Context Budget & Compaction**：工具输出截断 + 阶段间结构化交接，防止长链路撑爆上下文 |
| **流水线容错** | 单向直线四阶段，失败即终止 | 升级为 **有界反馈闭环**：Review 阻塞或 Validation 失败可携带上下文回退至 Coding（`max_retries` 兜底） |
| **工具安全边界** | 仅路径逃逸检查 + `--allow-shell` | 增加 **按阶段权限分级**（Diagnosis/Review 只读，Coding 可写，Validation 仅测试）、命令超时与唯一性编辑校验 |
| **模型鲁棒性** | 假定模型返回永远合法 | 增加 **Tool Call 自愈**（JSON/参数校验失败时将错误作为 Observation 喂回模型修正）与 Token/耗时统计 |
| **评测区分度** | 单一规则（是否包含来源链接） | **分层评分器**：结构化契约校验 + 关键路径命中 + 来源引用 + 真实补丁/测试验证 |
| **工程落地** | 缺少从零初始化清单 | 新增 **Phase 0 仓库骨架规范**，统一包名 `strongback` 与 CLI 入口 |

---

## 二、技术选型（先定死，中途别换）

| 层 | 选择 | 原则 |
|---|---|---|
| 语言 | Python 3.11+ | 标准库优先，面试/评审可零配置运行 |
| 依赖 | **零第三方依赖**（标准库 + `sqlite3` FTS5） | 不引入 LangChain / Typer / 向量库，避免环境与抽象负担 |
| CLI | `argparse`（统一入口 `strongback`） | 简洁可控 |
| 状态存储 | JSONL 事件日志（`events.jsonl` + `fsync`） | 状态只从日志重建，不依赖内存可变状态 |
| 知识检索 | SQLite FTS5 | 离线可用、支持来源溯源 |
| 模型层 | `ScriptedModel`（离线确定性）+ `OpenAICompatModel` | 单元测试与 CI 100% 离线确定性运行 |
| 测试与门禁 | `pytest` + GitHub Actions | 单元测试 + A/B 评测回归门禁 |

**明确不做（控制范围）**：Docker/gVisor 沙箱、向量数据库、Web UI、多 Agent 复杂编排。

---

## 三、工程目录规范（Phase 0 起步骨架）

```text
D:\Strongback\
├── pyproject.toml              # 包定义与 strongback CLI 入口
├── README.md
├── .gitignore
├── .github/workflows/ci.yml    # pytest + eval 回归门禁
├── src/strongback/
│   ├── __init__.py
│   ├── __main__.py
│   ├── cli.py                  # run / trace / replay / resume / skills / eval
│   ├── model.py                # ModelProtocol, ScriptedModel, OpenAICompatModel
│   ├── store.py                # JSONL 事件溯源存储与状态重建
│   ├── harness.py              # Agent Loop、上下文压缩与断点恢复
│   ├── pipelines.py            # 四阶段状态机与有界回退闭环
│   ├── skills.py               # 两段式 SkillLoader（catalog + 按需注入）
│   ├── knowledge.py            # SQLite FTS5 知识库切片与检索
│   ├── tools.py                # 阶段权限分级工具集、路径沙箱与超时控制
│   └── eval.py                 # A/B 对比评测与分层评分器
├── skills/                     # 各阶段专用 SKILL.md
├── knowledge/                  # 带 source 元数据的本地 Markdown 知识文档
├── runs/                       # 运行期生成的 trace（gitignore）
├── reports/                    # 评测生成的 report.md
└── tests/                      # 覆盖 loop / store / skills / knowledge / tools / pipeline / eval
```

---

## 四、核心模块设计（按依赖顺序推进）

### 模块 1：Agent Loop 内核与上下文预算 ⭐地基

**做什么**
- 实现统一消息循环：`system` / `user` / `assistant(tool_calls)` / `tool`。
- 实现 `ModelProtocol`：先完成 `ScriptedModel`（按预设脚本返回响应与 tool_call），再实现 `OpenAICompatModel`（标准库 `urllib.request` 调用 OpenAI 兼容接口）。
- **Tool Call 自愈**：当模型输出的 JSON 或参数类型不合法时，不直接崩溃，而是捕获校验异常并作为 `tool` Observation 返回给模型，允许其在步数预算内修正。
- **Context Budget & Compaction**：
  - 工具返回值超过阈值（如 4000 字符）时，保留头尾并提示截断信息。
  - 阶段切换时**不把上一阶段的全量对话历史硬塞给下一阶段**，而是仅传递上一阶段通过校验的「结构化交接契约」，大幅降低 Token 消耗与注意力漂移。

**验收标准**
- `strongback run --task "..."` 使用 `ScriptedModel` 可完整跑通。
- 有单测验证：工具报错或模型输出非法 JSON 时，Loop 不崩溃且错误被正确记录。

---

### 模块 2：事件日志、Trace 与断点恢复 ⭐核心亮点

**做什么**
- 每次 `stage/start`、`stage/end`、`stage/retry`、`model/reply`、`tool/call`、`tool/result`、`run/finish` 均追加写入 `runs/<run_id>/events.jsonl`：`{"seq", "ts", "kind", "stage", "payload"}`。
- 每条记录写入后执行 `flush()` + `os.fsync()`。
- **纯事件溯源（Event Sourcing）**：`resume` 启动时读取 `events.jsonl` 重建已完成阶段与上下文，跳过已完成的阶段，从中断处继续。
- `strongback trace --run-id <id>` 输出可读时间线与 Token/耗时汇总；`strongback replay --run-id <id>` 纯离线回放，不触发模型调用。

**验收标准**
- 模拟进程在阶段 2 中途崩溃，新进程执行 `resume` 后，阶段 1 不会重复执行（日志中只有一次 `stage/start`）。
- `replay` 输出与原始 `trace` 一致。

---

### 模块 3：两段式 Skills 加载

**做什么**
- 在 `skills/<name>/SKILL.md` 中使用 YAML Frontmatter 定义 `name`、`description` 与适用 `stage`。
- **两段式加载**：
  1. 初始 System Prompt 仅注入所有 Skill 的 `name + description` 目录（Catalog）。
  2. 进入特定阶段时，仅将该阶段匹配的 `SKILL.md` 正文动态注入上下文。
- CLI 支持 `strongback skills list` 与 `strongback skills show <name>`。

**验收标准**
- 单测断言：阶段 A 的请求上下文包含 Skill A 正文，且不包含 Skill B 正文。

---

### 模块 4：本地运行时知识库（SQLite FTS5）

**做什么**
- `knowledge/*.md` 顶部声明 `source: <URL>` 与主题标签。
- 启动或索引时按段落切分（超长段落硬折），写入 SQLite FTS5 虚表。
- 提供 `search_docs(query, k=3)` 工具，返回「命中片段 + 文档标题 + 来源 URL」。
- 支持 BM25 排序；无匹配结果时返回结构化空提示，而非抛异常。

**验收标准**
- 准备 4 篇核心文档（Gradle 构建失败、Android 生命周期崩溃、Compose 重组、Kotlin 单测），构造 10 个查询至少 8 个命中正确文档且每条带 `source`。

---

### 模块 5：四阶段有界闭环流水线

**做什么**

```text
Issue Diagnosis ──▶ Coding ──▶ Review ──▶ Validation
                       ▲          │            │
                       └──────────┴────────────┘
                       (有界回退: max_retries=2)
```

每个阶段必须产出**可机器校验的结构化交接契约**（而非自由散文）：

| 阶段 | 允许的工具权限 | 必须产出的结构化契约 |
|---|---|---|
| **Issue Diagnosis** | 只读（`read_file`, `list_files`, `search_docs`） | 根因假设（按置信度排序）+ 证据（文件路径/日志/知识库来源）+ 修复方向 |
| **Coding** | 读写（增加 `edit_file`, `write_file`） | 修改文件列表 + 最小 Patch 摘要（强制先读后改） |
| **Review** | 只读 + `git_diff` | 逐项检查清单：`status (PASS/BLOCK) \| file:line \| issue \| fix` |
| **Validation** | 只读 + `run_tests` | 执行命令 + `exit_code` + 失败用例摘要 |

- **有界回退**：若 Review 出现 `BLOCK` 或 Validation `exit_code != 0`，且未超过 `max_retries`，将具体失败原因注入下一轮 Coding 上下文并记录 `stage/retry`。

**验收标准**
- 单条命令跑通四阶段；模拟一次 Review 打回或测试失败，验证能自动回退至 Coding 修复并最终通过。

---

### 模块 6：工具层与安全边界

**做什么**
- 核心工具集：`read_file`、`edit_file`、`write_file`、`list_files`、`search_docs`、`run_tests`、`git_diff`。
- **路径沙箱**：所有文件操作必须先 `Path.resolve()` 并校验位于 `workspace_root` 之内，拒绝 `../../` 逃逸与越界符号链接。
- **精准编辑校验**：`edit_file` 检查 `old` 字符串在目标文件中的出现次数；`0` 次或 `>1` 次均报错并提示行号，杜绝静默改错位置。
- **Shell 防护**：默认禁用 `run_tests` 与 `git_diff`，仅在显式开启 `--allow-shell` 且处于对应授权阶段时允许执行，并强制设置 `timeout`（如 30 秒）。

**验收标准**
- 单测覆盖：路径逃逸被拦截、多处匹配 `edit_file` 报错、未开启 `--allow-shell` 时 `run_tests` 返回明确拒绝信息。

---

### 模块 7：分层评测与 CI 门禁

**做什么**
- 同一套任务集对比三种配置：`baseline`（无 Skill 无知识库）、`skills_only`、`full`（Skills + 知识库）。
- **分层评分器**：
  1. 契约合规分（四阶段输出是否满足结构化字段）。
  2. 过程分（是否按顺序调用关键工具，如先 `read_file` 后 `edit_file`）。
  3. 知识溯源分（诊断结论是否引用了 `search_docs` 返回的真实 `source`）。
  4. 结果分（`Validation` 阶段测试是否通过）。
- 输出 `reports/report.md` 对比表（`pass@1`、平均 Token、平均步数、工具准确率）。
- GitHub Actions 配置：每次 Push 自动运行 `pytest` 与离线评测，若 `full` 配置分数低于阈值则 CI Fail。

---

## 五、4 周实施排期

| 周次 | 核心目标 | 周末可演示成果 |
|---|---|---|
| **Week 1** | Phase 0 骨架 + 模块 1（Loop/上下文截断）+ 模块 2（JSONL 日志/Resume） | `strongback run` / `trace` / `resume` 跑通，含中断恢复单测 |
| **Week 2** | 模块 3（两段式 Skills）+ 模块 4（SQLite FTS5 知识库） | `skills` CLI 与 `search_docs` 可用，知识检索准确率达标 |
| **Week 3** | 模块 5（四阶段有界闭环）+ 模块 6（权限分级与路径沙箱） | 完整四阶段跑通，含 Review 打回重试与路径逃逸单测 |
| **Week 4** | 模块 7（分层评测 + `report.md` + GitHub Actions）+ README 完善 | 一键生成 A/B 评测报告，CI 全绿通过 |

> **优先级底线**：如果时间紧张，可先裁剪 `git_diff` 与 CI 自动门禁，但 **模块 1—5 与本地评测** 不可删减。
