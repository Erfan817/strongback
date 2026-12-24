# AGENTS.md — Strongback 多 Agent 协同开发规范

> 产品方向已于 2026-12-23 调整为“面向研发测试与运行故障的证据驱动智能排障助手”。完整决策见 `docs/08-智能排障产品与架构决策.md`。
>
> 本文档是 **Strongback** 仓库的最高优先级工程契约。任何接入本项目的 AI Agent（Google Antigravity、Codex、Claude Code、DeepSeek Harness 等）在修改代码、重构接口或提交变更前，**必须完整阅读并严格遵守本文档**。

---

## 1. 项目一句话定位

**Strongback** 是一个面向研发测试与运行故障的**证据驱动智能排障助手**，默认从 Python / Git / `pytest` 场景起步，并逐步联合分析日志、配置中心、MySQL、Redis、Kafka、代码与测试结果。它采用双进程解耦架构：

- **桌面外壳（`desktop/`）**：Electron + React + TypeScript + Vite（三栏工作台：事件上下文与数据源、调查时间线与根因假设、证据 Trace 与离线 Replay）。
- **核心运行时（`src/strongback/`）**：Python 3.11+ Sidecar，编排层采用 **LangGraph**（`StateGraph`），存储、REST/SSE、MCP 与沙箱仍基于标准库实现；通过本地 `127.0.0.1` HTTP REST + SSE 驱动，同时保留 CLI 供离线回归、benchmark 与 CI 门禁调用。

产品与架构方向以 [`docs/08-智能排障产品与架构决策.md`](docs/08-智能排障产品与架构决策.md) 为准。当前 v0.1.0 已实现的编码排障闭环是兼容能力，新的主流程是 `incident_intake → evidence_collection → timeline_correlation → root_cause_analysis → remediation_validation`。

---

## 2. 不可违背的架构铁律（Hard Constraints）

任何 Agent **严禁**以“更方便”或“最佳实践”为由违反以下约束（如需变更，必须先征得人类维护者书面同意）：

1. **依赖策略：优先成熟库，显式声明，不重复造轮子**：`src/strongback/` 允许使用成熟、活跃维护的第三方运行时库（当前已引入 `langgraph`，自动携带其必需依赖 `langchain-core`）；凡新增第三方运行时依赖，必须在 `pyproject.toml` 显式声明并在本文件登记。当前基础运行时依赖为 `langgraph`、`pydantic>=2,<3` 和 `httpx>=0.27,<1`，分别用于图执行、严格领域对象校验和异步只读 HTTP 查询；可选 MySQL extra 声明 `aiomysql>=0.2,<0.4`，仅使用真实 MySQL 时安装，离线测试通过注入假驱动保持无网络。可选 middleware extra 声明 `redis>=5,<8`、`aiokafka>=0.12,<1`，用于 Redis/Kafka 固定只读诊断，测试注入假客户端不访问外网。无需为了“保持零依赖”而手写已有成熟方案的能力（例如图执行、checkpoint、中断恢复）。仍需保留的底线：不引入完整 LangChain 编排/集成层（需要具体能力时按需引入对应子包），不在测试中依赖真实大模型 API Key 或外网访问，路径沙箱与 Electron 安全隔离不得放松。
2. **业务场景固定为研发测试与运行故障排查**：默认从 Python / Git / `pytest` 场景起步，后续联合分析日志、配置中心、MySQL、Redis、Kafka、代码与测试结果。严禁将默认 Skills、知识库或示例工作区改回 Android / Kotlin / Gradle，也不得把产品主线重新收窄为纯编码 Agent。
3. **纯事件溯源（Event Sourcing）**：`runs/<run_id>/events.jsonl` 是运行态的**唯一真相源**。LangGraph `StateGraph` 只作为执行引擎，不启用持久化 checkpointer；节点内所有状态变更必须经 `EventStore.append()` 写入 `events.jsonl`（如确需引入 checkpoint，必须通过自定义 `BaseCheckpointSaver` 桥接到 `EventStore`，严禁把 LangGraph 内部 checkpoint 序列化格式当作可恢复状态来源）。所有 `resume` 与 `replay` 必须从 `events.jsonl` 确定性重建。
4. **Skills 必须两段式加载**：初始 System Prompt 仅注入所有 Skill 的 `name + description` 目录（Catalog），严禁把多个 `SKILL.md` 正文全量塞入 System Prompt；仅进入对应阶段时按需注入匹配 Skill 正文。
5. **Electron 安全隔离**：渲染进程必须保持 `contextIsolation: true`、`nodeIntegration: false`、`sandbox: true`。严禁在 React 代码中直接操作文件系统或 `child_process`；仅允许通过 `desktop/electron/preload.ts` 的 `contextBridge` 暴露最小接口。
6. **默认离线确定性**：单元测试与 CI 必须 100% 离线可复现（使用 `ScriptedModel` 与本地 Mock MCP Server），严禁让测试依赖真实大模型 API Key 或外网访问。
7. **工具失败不崩溃**：工具执行异常、权限拒止、路径越界或模型输出非法 JSON 时，必须转为结构化 Observation 回喂模型，严禁未捕获异常导致整个 Agent Loop 崩盘。

---

## 3. 仓库结构与文档索引

开始任务前，按需查阅 `docs/` 中的详细设计文档，不要凭空猜测需求：

```text
D:\Strongback\
├── AGENTS.md                       # 本文件（所有 Agent 必读总纲）
├── CLAUDE.md                       # 指向 AGENTS.md 的薄桥接文件
├── Strongback-实施指南.md           # 全局实施路线图
├── docs/
│   ├── 01-产品设计与技术方案.md     # 双进程架构、REST+SSE 契约、MCP、ADR
│   ├── 02-项目计划.md               # Phase 0–5 WBS 任务拆解与排期
│   ├── 03-UI-UX设计.md              # Electron 三栏布局、审批条、CLI 规范
│   ├── 04-开发文档.md # 模块接口、事件 Schema、Electron 边界
│   ├── 05-测试文档.md # L1–L4 测试矩阵与四层评测门禁
│   ├── 06-发布说明.md # 版本发布记录、验证结果与已知限制
│   ├── 07-对标改进清单.md # 对照同类开源项目的能力缺口与优化排期
│   └── 08-智能排障产品与架构决策.md # 多数据源智能排障产品主线与领域模型
├── src/strongback/                 # Python Harness 内核（LangGraph 编排 + 标准库基础设施）
├── desktop/                        # Electron + React + TS 桌面工程（Phase 2 初始化）
├── skills/                         # 研发排障 Skills（代码、日志、配置、数据库与中间件）
├── knowledge/                      # 带 source URL 的研发排障知识文档
├── examples/demo_py_workspace/     # 真实可跑 pytest 的演示工程
└── tests/                          # pytest 自动化测试套件
```

---

## 4. 跨模块核心契约（禁止擅自修改字段名与语义）

多 Agent 并行开发时，以下接口与数据结构作为稳定契约冻结：

### 4.1 事件日志 Schema（`runs/<run_id>/events.jsonl`）
每行一条独立 UTF-8 JSON，写入后必须执行 `flush()` + `os.fsync()`，`seq` 从 `1` 起严格连续递增。现有事件仍兼容无 `schema_version` 的 v0 格式，新事件契约必须带版本字段，并提供旧事件升级逻辑：

```json
{"schema_version": 1, "seq": 1, "ts": "2026-12-21T14:48:00.123456+08:00", "kind": "stage/start", "stage": "issue_diagnosis", "payload": {}}
```

合法 `kind` 集合（已定义在 `src/strongback/store.py`）：
- 生命周期：`run/start`、`run/finish`、`run/error`
- 阶段流转：`stage/start`、`stage/end`、`stage/retry`
- 推理与工具：`model/reply`、`tool/call`、`tool/result`
- 人工审批：`approval/requested`、`approval/resolved`
- 诊断基础：`incident/created`、`evidence/query`、`evidence/result`、`hypothesis/created`、`hypothesis/updated`

所有新写事件使用 `schema_version: 1`；历史缺省版本或显式 v0 的兼容事件在内存升级为 v1，不重写日志。诊断事件仅接受 v1，未知版本拒绝读取。诊断 payload 分别为 `{incident}`、`{connector, query}`、`{observation}`、`{hypothesis}`，使用领域模型和 Connector 契约。`EventStore.rebuild_diagnostic_state()` 从日志还原调查、查询、Observation、证据和假设，校验顺序、来源、预算、脱敏及引用。已实现 `timeline/updated`（`{entries}`）、`diagnosis/proposed`（`{diagnosis}`）、`remediation/proposed`（`{remediation}`）、`validation/started`（`{plan}`）、`validation/finished`（`{result}`）。诊断报告必须引用根因支持证据及排除假设的反证；验证结果从修复前后同来源、同范围的数值证据计算，返回 `PASS`、`FAIL` 或 `INCONCLUSIVE`，不接受模型直接宣布恢复。

### 4.2 流程与 Stage ACL 权限矩阵
当前已实现的编码排障兼容流程使用严格小写下划线阶段名：`issue_diagnosis` → `coding` → `review` → `validation`（支持 `max_retries = 2` 有界回退至 `coding`）。

新的产品主流程为：`incident_intake` → `evidence_collection` → `timeline_correlation` → `root_cause_analysis` → `remediation_validation`。`investigation.py` 已实现显式查询计划驱动的只读五阶段 Mock 链路，LangGraph 不启用 checkpointer。模型只参与根因分析，工具列表为空，所有查询由调用方计划控制，写工具无执行入口。修复仅保存建议；验证只读复查已有或 Mock 修复后证据。Sidecar/桌面已支持从显式工作区的计划、登记和离线剧本创建本地文件调查，复用 `/api/runs` 的 `mode: investigation`，后台执行与恢复不进入编码执行器。该 HTTP 入口创建与恢复仅接收本地文件登记。Loki 与 Nacos 只允许 CLI 显式登记并传入 `--allow-remote-http` 后执行只读 HTTPS 查询；CLI 可显式登记 MySQL，已完成隔离 MySQL 8.0.43 实例的非 TLS/TLS 互操作验证，生产环境账号、证书和网络策略仍需独立验收。领域对象、Connector 和 Evidence 契约以 `docs/08-智能排障产品与架构决策.md` 为准。

| 阶段 (`stage`) | 允许工具（Stage ACL） | 必填结构化交接契约字段 |
|---|---|---|
| `issue_diagnosis` | 只读：`read_file`, `list_files`, `search_docs` + 只读 MCP | `hypotheses`, `evidence`, `next_action` |
| `coding` | 读写：增加 `edit_file`, `write_file` + 授权 MCP | `modified_files`, `patch_summary` |
| `review` | 只读 + `git_diff` | `checks`（含 `status: PASS\|BLOCK`, `file_line`, `issue`, `fix`） |
| `validation` | 只读 + `run_tests` | `command`, `exit_code`, `failed_cases` |

### 4.3 Context Budget 与安全边界

诊断流程新增的外部数据必须先转换为带来源、时间窗口、查询范围、脱敏状态和唯一 `evidence_id` 的 `Evidence`，根因结论必须能够引用 Evidence。查询 Connector 可返回证据列表或 `ConnectorPage`，Observation 的可选 `next_cursor` 默认 null，失败不得带游标。分页结果不是完整证据，诊断保留不确定因素，验证时有后续页返回 INCONCLUSIVE。查询 Observation 可携带 `stats: {elapsed_ms, evidence_count, result_bytes}`，缺省为 null 兼容历史事件；失败交付规模为 0，成功规模必须匹配实际证据。查询范围中可识别凭据禁止落盘，连接器返回正文应先按数据源规则脱敏。
- **工具输出截断**：超过 `4000` 字符时保留头尾各 `1500` 字符并插入截断提示。
- **阶段切换交接**：仅注入上一阶段通过校验的结构化契约，不透传上一阶段原始对话历史。
- **路径沙箱**：所有文件操作必须先经 `Workspace.resolve_safe(path)` 校验位于 `workspace_root` 内，拦截 `../` 与越界符号链接。
- **精准编辑**：`edit_file` 目标片段在文件中出现次数必须严格为 `1`（`0` 次或 `>= 2` 次均报错并提示行号）。
- **高危审批**：桌面模式下 `edit_file` / `write_file` / `run_tests` 及写类型 MCP 工具触发 `approval/requested` 并挂起线程，等待 `POST /api/runs/{id}/approve` 写入 `approval/resolved` 后唤醒。

### 4.4 Sidecar 握手与 REST + SSE 契约
- 启动命令：`python -m strongback serve --port 0 --parent-pid <electron_pid>`
- 就绪输出（`stdout` 单行）：`STRONGBACK_READY {"port": <int>, "pid": <int>}`
- 鉴权：读取环境变量 `STRONGBACK_TOKEN`，所有受保护端点校验 `Authorization: Bearer <token>`（SSE 支持 `?token=<token>`）。
- 标准路由：
  - `GET /api/health`
  - `GET /api/capabilities`
  - `GET / POST /api/runs`
  - `GET /api/runs/{id}/events?after_seq=<int>`（SSE）
  - `POST /api/runs/{id}/resume`
  - `GET /api/runs/{id}/replay`（新增 `diagnostic` 完整调查投影，事件增量过滤不影响投影；兼容流程返回空调查字段）
  - `POST /api/runs/{id}/approve`
  - `POST /api/shutdown`

### 4.5 分层评测门禁指标
现有离线编码排障回归评测必须对比 `baseline`、`skills_only`、`full` 三组配置，权重固定为：**契约合规 20% + 过程规范 20% + 知识溯源 30% + 验证结果 30%**。门禁要求：`full >= 0.85`、`baseline <= 0.20`、差值 `>= 0.50`。

新的智能排障评测必须另建真实或脱敏的多数据源任务集，至少评估根因正确性、Evidence 引用、假设排除、查询失败处理、耗时、token、成本和修复后验证。不得用离线 `ScriptedModel` 分数代替真实模型能力结论。

---

## 5. 编码与风格规范

- **语言规范**：所有注释、Docstring、文档、提交说明与对外中文错误提示统一使用**简体中文**；保留编程语言关键字、品牌名（`Electron`, `React`, `Python`, `GitHub` 等）及国际标准缩写（`API`, `MCP`, `CLI`, `SSE`, `JSON`, `ACL`, `CI`）。
- **Python 风格**：
  - 每个模块顶部统一写 `from __future__ import annotations`。
  - 所有公共函数与方法必须带完整类型注解。
  - 严禁裸 `except: pass` 静默吞异常；必须转为结构化错误或显式抛出自定义异常（如 `EventStoreError`）。
  - 优先扁平实现（如 `dict[str, ToolHandler]` 工具分发），避免过度分层与无意义设计模式。
- **TypeScript / React 风格（`desktop/`）**：
  - 开启 TypeScript 严格模式（`strict: true`），禁止使用 `any` 掩盖后端 API 契约。
  - 前端所有 API 类型与 `src/strongback/server.py` 严格一一对应。
- **Git 提交规范**：遵循 Conventional Commits，例如：
  - `feat(model): implement ScriptedModel and OpenAICompatModel`
  - `fix(tools): block symlink path traversal outside workspace`
  - `test(harness): add crash resume idempotency and JSON self-heal tests`

---

## 6. 环境与验证命令（Windows PowerShell）

运行任何测试或提交代码前，必须在根目录执行验证：

```powershell
Set-Location D:\Strongback

# Python 内核测试（所有涉及 src/strongback/ 的改动必须全绿）
$env:PYTHONPATH = "src"
python -m pytest -v

# CLI 冒烟验证
python -m strongback --version

# 桌面端检查（Phase 2 初始化 desktop/ 后启用）
# Set-Location D:\Strongback\desktop
# npx tsc --noEmit
# npm run build
```

**零假定原则**：严禁在未运行 `pytest` 的情况下宣称“已完成”或“测试通过”；若当前执行环境无终端权限，必须明确列出待人类执行的验证命令。

---

## 7. 多 Agent 协同与交接协议（Handoff Protocol）

由于本项目会由多个 Agent 交替或并行推进，每个 Agent 必须遵守以下协作流程：

### 7.1 开工前检查（Pre-flight）
1. 执行 `git status` 和 `git log -n 5 --oneline`，确认仓库最新真实状态，**不信任过时的记忆**。
2. 核对下方「第 8 节：模块推进状态表」，只认领依赖已就绪的模块，避免越级实现未定契约。
3. 先跑一遍 `python -m pytest -v`，确认基线全绿后再动代码。

### 7.2 开发中边界控制（Scope Discipline）
- **最小改动原则**：一次任务只聚焦 1～2 个紧耦合模块，不要顺手格式化或重写其他 Agent 正在负责的无关文件。
- **不破坏公共接口**：若确需修改 `Event` 字段、Sidecar 路由或阶段契约，必须同步更新 `docs/04-开发文档.md`、`AGENTS.md` 以及全部关联测试。
- **单模块一测试**：每新增一个 `src/strongback/<mod>.py`，必须在同一次交付中配套 `tests/test_<mod>.py`，覆盖正常路径与故障注入路径。

### 7.3 完工交接（Handoff）
每次交付完成后，必须：
1. 更新下方「第 8 节：模块推进状态表」中对应条目的状态（`[ ]` → `[x]`）。
2. 在回复末尾按以下精简格式输出交接摘要，方便下一个 Agent 无缝接手：
   - **已完成**：修改/新增的文件路径与核心能力
   - **已验证**：实际运行的测试命令与通过数量
   - **接口变更**：是否有新增/调整契约（无则写“无”）
   - **下一步建议**：下一个按依赖顺序最适合认领的模块

### 7.4 DeepSeek Harness (DSH) 任务派发与 MCP 协同协议
- **MCP 直接派发能力**：当前协同环境中已接入 `dsh-baton` MCP 服务（包含 `dsh_call`、`dsh_send`、`dsh_wait`、`dsh_read_session` 等工具）。主 Agent 可直接通过 MCP 给 DeepSeek Harness (DSH) 创建会话并派发独立任务。
- **推荐派发场景（解耦杂务）**：
  1. `examples/demo_py_workspace/` 真实排障用例与测试夹具的搭建。
  2. `knowledge/*.md` 知识库素材整理与外部 `source` 溯源标注。
  3. `skills/*/SKILL.md` 的草稿起草与格式标准化。
  4. 边界用例、压力测试与文档契约双向校验。
- **派发与验收规范**：
  - 派发时必须明确：目标文件绝对/相对路径、架构铁律（可引入成熟库但须显式声明依赖）、交接契约格式以及验证命令（`pytest`）。
  - DSH 执行完毕后，主 Agent 负责拉取会话产出并在主分支运行基线验证（`pytest` 全绿），确认符合契约后再记录进状态表。

---

## 8. 模块推进状态表（实时维护）

> Agent 每次完成一个里程碑提交前，请同步勾选本表。
>
> **2026-12-22 架构决策**：`src/strongback/harness.py` 与 `pipelines.py` 已迁移到 **LangGraph `StateGraph`**（`langgraph` + 必需依赖 `langchain-core`，依赖已在 `pyproject.toml` 声明）；`events.jsonl` 仍为唯一真相源（StateGraph 仅作执行引擎，状态每步仍写事件日志重建）。依赖策略已放宽为“优先成熟库、显式声明、不重复造轮子”。

- **Phase 0：仓库骨架与文档基线**
  - [x] `pyproject.toml`、`README.md`、`.gitignore`、`LICENSE`、`.github/workflows/ci.yml`
  - [x] `docs/01~05` 对齐 Electron + Python Sidecar + PC 通用场景 + `stdio` MCP
  - [x] `AGENTS.md` 与 `CLAUDE.md` 多 Agent 协同规范
- **Phase 1（Week 1）：Python 内核底座与最小 Sidecar**
  - [x] `src/strongback/store.py` + `tests/test_store.py`
  - [x] `src/strongback/model.py` + `tests/test_model.py`（`ModelProtocol` / `ScriptedModel` / `OpenAICompatModel`）
  - [x] `src/strongback/harness.py` + `tests/test_harness.py`（Loop / Tool 自愈 / Context Budget / `resume` / `replay`）
  - [x] `src/strongback/server.py` + `cli.py` + `tests/test_server.py`（HTTP+SSE / `STRONGBACK_READY` / Bearer 鉴权 / 父进程回收）
- **Phase 2（Week 2）：两段式 Skills、FTS5 知识库与 Electron 骨架**
  - [x] `src/strongback/skills.py` + `skills/*/SKILL.md` + `tests/test_skills.py`
  - [x] `src/strongback/knowledge.py` + `knowledge/*.md` + `tests/test_knowledge.py`
  - [x] `desktop/` 初始化（`main.ts` / `sidecar.ts` / `preload.ts` / 三栏布局与 SSE 联调）
- **Phase 3（Week 3）：四阶段有界闭环、安全沙箱与中栏交互**
  - [x] `src/strongback/tools.py` + `tests/test_tools.py`（7 工具 / 路径沙箱 / Stage ACL / 审批挂起）
  - [x] `src/strongback/pipelines.py` + `examples/demo_py_workspace/` + `tests/test_pipelines.py`
  - [x] 桌面端中栏（四阶段进度条 / 重试连线 / Diff 卡片 / 审批条）
- **Phase 4（Week 4）：`stdio` MCP 与右栏 Trace 回放**
  - [x] `src/strongback/mcp_client.py` + Mock MCP Server + `tests/test_mcp.py`
  - [x] 桌面端左栏能力开关 + 右栏离线 `Replay` 面板
- **Phase 5（已完成）：分层评测、CI 门禁与打包发布**
  - [x] `src/strongback/eval.py` + `reports/report.md` + `tests/test_eval.py`（离线契约回归）
  - [x] `src/strongback/bench.py` + `strongback bench` CLI + `tests/test_bench.py`（评测执行器已完成，正式任务集与真实模型结果待建设）
  - [x] `.github/workflows/ci.yml` 升级（Python 测试 + 评测门禁 + Electron 构建检查）
  - [x] Windows `.exe` 打包（PyInstaller Sidecar + `electron-builder` NSIS）
  - [x] 发布 `v0.1.0` GitHub Release（Windows NSIS 安装包）
  - [ ] 录制 5 分钟演示视频
- **下一阶段：多数据源智能排障（规划中）**
  - [x] 建设首批脱敏代码任务集（5 题，覆盖边界、退避、配置解析、配置差异与日志脱敏；真实多数据源任务仍待建设）
  - [x] 新增 `Incident` / `Evidence` / `Hypothesis` / 只读 `Connector` 契约与离线测试
  - [x] 诊断基础事件版本化、v0 内存升级及 `diagnostics.py` 离线 Replay（调查、查询、证据、假设、时间线、诊断报告与验证）
  - [ ] 运行首轮真实模型评测（用户选定 DeepSeek 和全量首轮，当前环境尚未设置 `DEEPSEEK_API_KEY` 与端点配置）
  - [x] 完成配置变更 → 应用日志 → MySQL 诊断 → 根因报告 → 验证的 Mock 完整链路（`investigation.py` + `examples/mock_investigation.py`；显式计划、只读、预置证据与 ScriptedModel，不代表真实模型能力）
  - [x] 接入本地 JSONL 日志查询/计数与 JSON 配置快照/差异只读连接器（登记文件、沙箱、脱敏、读取预算与取消；`strongback investigate` 离线入口）
  - [x] 实现 MySQL 8 固定只读统计适配器（可选 aiomysql、TLS 默认开启、当前窗口约束、参数绑定、取消关闭连接、离线假驱动测试；已在全新临时 MySQL 8.0.43 实例验证三类查询及最小权限，已验证显式 CA 的 TLS 握手、实际加密及不可信证书拒绝）
  - [x] 隔离 MySQL 8.0.43 实例与 aiomysql 0.3.2 实际互操作验证（`packaging/mysql_smoke.py`，三类固定查询、专用账号写拒绝，未访问已有数据库）
  - [x] MySQL TLS 互操作与 Windows 事件循环兼容（显式 CA、主机名校验、不可信证书拒绝、实际 cipher 检查）
  - [x] Loki/Nacos 固定 HTTPS 只读连接器、CLI 显式授权、来源绑定和离线 HTTP Mock 覆盖（真实服务互操作待验证）
  - [x] Sidecar Replay 返回完整 `diagnostic` 调查投影与前端严格契约类型（含证据、假设、诊断与验证）
  - [x] 桌面调查报告只读展示与证据跳转（中栏上下文/根因/反证/时间线/验证，右栏调查筛选；浏览器驱动验证）
  - [x] 桌面/Sidecar 本地文件调查创建与事件恢复，SSE 调查事件触发合并刷新完整投影（仅离线剧本、本地数据源，不执行修复）
  - [x] 默认调查示例与打包资源对齐、已有用户文件保护测试、真实 Electron 隔离冒烟脚本及 Sidecar .exe 调查/Replay 验证（NSIS 安装包未重新构建）
  - [x] Redis/Kafka 固定只读适配器与 CLI 登记（Redis INFO/SLOWLOG 数值白名单，Kafka 无订阅/无 group 成员读取 offset，离线假客户端验证；真实中间件互操作待验证）
  - [ ] 完成跨系统故障任务集与真实中间件互操作验证
  - [x] 查询审计统计与报告展示（Observation 可选 stats 记录耗时/证据数/交付字节，Replay 校验规模并兼容旧事件）
  - [x] 本地日志显式分页（logs.search_page、内容/查询绑定游标、条数/字节预算、过期拒绝、部分结果验证不得 PASS；输入仍受单文件预算限制）
  - [ ] 增强流式输入分页、成本统计和审批恢复，继续完善查询超时、脱敏与取消
  - [ ] 将代码修复、配置修复和测试验证作为诊断后的可选分支
