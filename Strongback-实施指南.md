# Strongback 实施指南

> 面向研发测试与运行故障的**证据驱动智能排障助手**
> 架构：**Electron（React + TypeScript）桌面外壳 + LangGraph 编排的 Python 3.11+ Sidecar 内核**
> 当前基础版本：v0.1.0；后续重点建设日志、配置中心、MySQL、Redis、Kafka 与代码测试的多数据源调查

---

## 一、项目定位与核心价值

**一句话**：Strongback 是一个面向研发测试与运行故障的证据驱动智能排障助手，采用桌面工作台与 Python Sidecar 双进程架构。当前 v0.1.0 已实现编码排障兼容流程、两段式 Skills、本地知识库（SQLite FTS5）、`stdio` MCP Client、事件溯源、离线 Replay 和 CI 回归门禁。新的智能排障主流程与多数据源连接器仍在建设中，完整边界见 [docs/08-智能排障产品与架构决策.md](docs/08-智能排障产品与架构决策.md)。

### 核心设计亮点

| 维度 | Strongback 实现方案 |
|---|---|
| **双进程解耦** | Electron 仅负责原生窗口与交互；Python Sidecar 通过本地随机端口 REST + SSE 提供服务，CLI 保留给 `pytest` 与 CI |
| **LangGraph 编排内核** | 编排层仅依赖 `langgraph`（及其必需依赖 `langchain-core`），`events.jsonl` 仍为唯一真相源；不引入完整 LangChain 编排层，其余基础设施保持标准库 |
| **事件溯源与恢复** | 全量状态落盘至 `runs/<run_id>/events.jsonl`（`flush + fsync`），支持崩溃后 `resume` 幂等续跑与零模型调用 `replay` |
| **上下文预算管理** | 工具输出头尾截断防爆窗；阶段切换仅传递校验通过的结构化交接契约，不透传全量历史对话 |
| **四阶段有界闭环** | `Issue Diagnosis → Coding → Review → Validation`，Review `BLOCK` 或测试失败携带上下文回退至 Coding（`max_retries=2`） |
| **安全与人工审批** | 路径沙箱 + Stage ACL 权限分级 + `edit_file` 唯一性校验；高危写文件/Shell 操作支持桌面端「允许 / 拒绝」审批挂起 |
| **协议扩展与评测** | 标准库 `stdio` JSON-RPC 2.0 MCP Client 接入外部工具；四层防作弊评分器 + GitHub Actions 回归门禁 |

---

## 二、智能排障产品主线

新的核心流程为 `incident_intake → evidence_collection → timeline_correlation → root_cause_analysis → remediation_validation`。一次调查围绕 `Incident` 组织，Connector 查询日志、配置中心、MySQL、Redis、Kafka、代码和测试结果，并将结果统一转换为 `Evidence`。Agent 维护 `Hypothesis` 和 `Timeline`，根因结论必须引用 Evidence。

现有编码流程 `issue_diagnosis → coding → review → validation` 作为兼容能力保留。代码修改、配置发布、服务重启和回滚属于诊断后的可选修复动作，默认只读并需要独立审批。

首个完整演示链路是“配置变更 → 应用日志 → MySQL 诊断 → 根因报告 → 验证”。完整决策和领域对象见 [docs/08-智能排障产品与架构决策.md](docs/08-智能排障产品与架构决策.md)。

## 三、技术选型（定案）

| 层 | 选择 | 原则 |
|---|---|---|
| **内核语言与依赖** | Python 3.11+ + `langgraph`（编排层唯一第三方依赖） | 基础设施、存储、MCP 与沙箱仍用标准库 + `sqlite3` FTS5 |
| **内核服务通信** | 标准库 `ThreadingHTTPServer` + SSE | 本地 `127.0.0.1:0` 动态端口 + `STRONGBACK_TOKEN` 鉴权 |
| **桌面外壳** | Electron + React + TypeScript + Vite | 遵循 `contextIsolation: true`、`nodeIntegration: false` 安全规范 |
| **状态存储** | Append-only JSONL（`events.jsonl` + `fsync`） | 状态只从事件日志重建，内存不存唯一真相 |
| **知识检索** | SQLite FTS5 (BM25) | 离线秒级建库、强制附带 `source` 来源溯源 |
| **协议扩展** | 标准库 `subprocess` + JSON-RPC 2.0 (`stdio` MCP) | 复用 Stage ACL、事件日志与上下文截断 |
| **模型层** | `ScriptedModel`（离线）+ `OpenAICompatModel`（`urllib`） | 单测与 CI 100% 离线确定性运行；真实模型评测由 `strongback bench` 显式触发 |
| **测试与门禁** | `pytest` + GitHub Actions | 单元测试 + A/B 分层评测门禁 |

**当前明确不做**：重型向量数据库、多 Agent 复杂编排、完整 LangChain 编排/集成层封装。执行隔离、真实数据源连接器和领域查询依赖具体安全需求逐步引入。Strongback 不重新实现完整日志采集、指标存储或链路追踪平台。

---

## 四、工程目录规范

```text
D:\Strongback\
├── AGENTS.md                       # 多 Agent 协同开发最高契约
├── CLAUDE.md                       # 指向 AGENTS.md 的薄桥接文件
├── pyproject.toml                  # Python 包定义与 strongback CLI 入口
├── README.md
├── LICENSE
├── .gitignore
├── .github/workflows/ci.yml        # pytest + 离线评测回归门禁
├── src/strongback/                 # Python Harness 内核（LangGraph 编排 + 标准库基础设施）
│   ├── __init__.py
│   ├── __main__.py
│   ├── store.py                    # JSONL 事件溯源存储与状态重建
│   ├── model.py                    # ModelProtocol, ScriptedModel, OpenAICompatModel
│   ├── harness.py                  # Agent Loop、Tool 自愈、Context Budget、Resume/Replay
│   ├── server.py                   # 纯标准库 HTTP REST + SSE Sidecar 服务
│   ├── cli.py                      # run / resume / trace / replay / serve / skills / knowledge / eval
│   ├── skills.py                   # 两段式 SkillLoader（catalog + 按阶段注入）
│   ├── knowledge.py                # SQLite FTS5 知识库切片与 BM25 检索
│   ├── tools.py                    # 路径沙箱、Stage ACL、人工审批挂起与 7 个内置工具
│   ├── pipelines.py                # 四阶段有界闭环状态机
│   ├── mcp_client.py               # stdio JSON-RPC 2.0 MCP Client
│   ├── eval.py                     # 离线 A/B 契约回归评测与四层评分器
│   └── bench.py                    # 真实模型能力评测执行器（CLI 已接入，任务集仍待建设）
├── desktop/                        # Electron + React + TS 桌面工作台
│   ├── package.json
│   ├── electron/
│   │   ├── main.ts                 # 原生窗口、目录选择、托管 Python Sidecar
│   │   ├── sidecar.ts              # 拉起 Sidecar、捕获 READY 端口、优雅关闭
│   │   └── preload.ts              # contextBridge 安全 IPC 桥接
│   └── src/                        # React 三栏工作台 UI
├── skills/                         # PC 研发排障 SKILL.md
│   ├── env-build-doctor/SKILL.md
│   ├── traceback-diagnose/SKILL.md
│   └── code-review/SKILL.md
├── knowledge/                      # Python / Git / pytest 排障知识文档（含 source）
├── examples/demo_py_workspace/     # 真实可跑 pytest 的小型 Python 示例工程
├── runs/                           # 运行期 trace（gitignore）
├── reports/                        # 评测输出 report.md
└── tests/                          # 单元测试、恢复测试、Sidecar 鉴权与评测门禁
```

---

## 五、核心模块设计（按依赖顺序推进）

### 模块 1：事件溯源、诊断证据与状态重建（`store.py`）⭐地基

事件日志继续是唯一真相源。后续新增诊断事件必须带 `schema_version`，并保存查询范围、连接器、Evidence ID、敏感级别和操作 ID。
- 每次状态变化追加写入 `runs/<run_id>/events.jsonl`：`{"seq", "ts", "kind", "stage", "payload"}`，写入后立即 `flush()` + `os.fsync()`。
- 支持事件类型：`run/start`、`stage/start`、`stage/end`、`stage/retry`、`model/reply`、`tool/call`、`tool/result`、`approval/requested`、`approval/resolved`、`run/finish`、`run/error`。
- 提供线程安全的 `EventStore.append()`、增量拉取 `load_events(after_seq)`（供 SSE 断线补推）以及 `rebuild_state()`（供 `resume` 幂等续跑）。

### 模块 2：Agent Loop、上下文预算与本地 Sidecar（`model.py`, `harness.py`, `server.py`）
- **Tool Call 自愈**：模型返回非法 JSON 或参数缺失时，不崩溃，将校验错误作为 `tool` Observation 回喂模型修正。
- **Context Budget**：工具输出超过 `4000` 字符保留头尾 `1500` 字符并标注截断；阶段切换仅交接结构化契约。
- **Sidecar 握手协议**：`python -m strongback serve --port 0 --parent-pid <pid>` 绑定空闲端口后向 `stdout` 输出单行 `STRONGBACK_READY {"port": ..., "pid": ...}`，所有 API 校验 `Authorization: Bearer <STRONGBACK_TOKEN>`，并由后台线程监听父进程存活防止僵尸残留。

### 模块 3：两段式 Skills 与本地知识库（`skills.py`, `knowledge.py`）
- `skills/` 内置 3 个 PC 排障 Skill：`env-build-doctor`（环境/依赖冲突）、`traceback-diagnose`（Python 栈回溯与异常定位）、`code-review`（最小补丁审查）。
- 初始 System Prompt 仅注入 Catalog（`name + description`），进入对应阶段时动态注入匹配 `SKILL.md` 正文。
- `knowledge/*.md` 准备 4 篇核心文档（Python 依赖与虚拟环境排障、常见运行时 Traceback 与编码坑、Git 冲突与 Diff 规范、`pytest` Fixture 与断言排障），顶部声明 `source: <URL>`，经 SQLite FTS5 + BM25 检索并返回带来源片段。

### 模块 4：智能排障调查循环与人工审批沙箱（`pipelines.py`, `tools.py`）

新增调查循环规划为 `incident_intake → evidence_collection → timeline_correlation → root_cause_analysis → remediation_validation`。连接器默认只读，修复动作独立审批。
- 状态机：`Issue Diagnosis → Coding → Review → Validation`，支持 `max_retries=2` 带失败上下文回退至 Coding。
- 按阶段权限隔离（Stage ACL）：Diagnosis 只读、Coding 读写、Review 只读 + `git_diff`、Validation 只读 + `run_tests`。
- **交互审批挂起**：桌面端模式下，写文件或执行 `run_tests` 触发 `approval/requested` 事件并挂起当前执行线程，待桌面端调用 `POST /api/runs/{id}/approve` 写入 `approval/resolved` 后继续或拒绝。

### 模块 5：Connector 与 `stdio` MCP Client（`mcp_client.py`）

MCP 作为外部系统扩展边界，返回结果必须先转换为 Evidence。第一批领域连接器规划为日志、配置中心和 MySQL，随后增加 Redis 与 Kafka。
- 基于标准库 `subprocess.Popen` + JSON-RPC 2.0 实现 `initialize` → `tools/list` → `tools/call`。
- 外部 MCP 工具统一纳入 `ToolBox` 调度，自动继承 Stage ACL 只读/写分级、事件日志落盘（离线 `replay` 无需重启 MCP Server）与 Context Budget 截断。

### 模块 6：Electron 三栏智能排障工作台（`desktop/`）

左栏展示 Incident 和数据源，中栏展示 Timeline 与 Hypothesis，右栏展示 Evidence Trace 和 Replay。旧的阶段条、Diff 和审批条继续支持编码兼容流程。
- **左栏**：选择本地 Workspace、查看历史 Runs 与状态标签、一键 `Resume`、可视化开关 Skills / 知识库 / MCP。
- **中栏**：四阶段状态条与重试连线、工具调用折叠卡片、可视化代码 Diff、高危操作「允许 / 拒绝」审批条。
- **右栏**：实时 SSE 滚动的 `events.jsonl` 时间线、Prompt 与动态注入 Skill 透视、零模型调用离线 `Replay`。

### 模块 7：离线回归、真实模型 benchmark 与 CI 门禁（`eval.py`, `bench.py`, `.github/workflows/ci.yml`）

离线契约回归继续使用 `ScriptedModel` 和本地测试夹具。`strongback bench` 命令与真实模型评测执行器已实现，可运行四组消融并输出 pass@1、pass^k、token、耗时、成本估算和失败分类；当前仓库尚无正式 `benchmarks/tasks/` 任务集，也没有真实模型评测结果，因此不能据此声称模型能力已验证。
- 离线回归对比 `baseline`、`skills_only`、`full` 三组配置，采用四层评分（契约合规 20% + 过程规范 20% + 知识溯源 30% + 测试验证 30%）。
- 输出 `reports/report.md`；CI 校验 `pytest` 全绿且 `full` 与 `baseline` 保持显著区分度。真实模型评测通过显式 `strongback bench` 命令运行，不参与 CI 门禁。

---

## 六、后续实施排期

| 周期 | 阶段目标 | 关键交付物 |
|---|---|---|
| **D0** | 领域模型与事件契约 | `Incident`、`Evidence`、`Hypothesis`、`Connector` 类型、事件版本化与离线 Replay |
| **D1** | Mock 证据链 | 配置变更 → 应用日志 → MySQL 诊断 → 根因报告 → 验证的确定性链路 |
| **D2** | 真实只读连接器 | 日志、配置中心、MySQL，具备权限、超时、结果上限、审计和脱敏 |
| **D3** | 中间件调查 | Redis、Kafka 与跨系统 Timeline 关联 |
| **D4** | 桌面调查体验 | Incident 上下文、Evidence Timeline、Hypothesis、Evidence Trace 和 Replay |
| **D5** | 真实任务评测 | 10—20 个真实或脱敏任务，记录根因正确率、证据引用、耗时、token、成本和验证结果 |

> **优先级底线**：后续若时间紧张，可延后 `.exe` 分发、复杂美化和更多中间件，但 **Incident / Evidence / Connector 领域模型、Mock 证据链、事件溯源、根因结论验证和离线测试** 不可裁剪。
