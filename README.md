<div align="center">

<img src="brand/strongback-kit/exports/strongback-icon.png" width="112" alt="Strongback logo" />

# Strongback

**面向研发测试与运行故障的证据驱动智能排障助手**
Electron + React 三栏工作台 · Python / LangGraph Sidecar · 多数据源调查 · 事件溯源 · 人工审批 · 离线 Replay

[![Release](https://img.shields.io/github/v/release/Erfan817/strongback?style=flat-square)](https://github.com/Erfan817/strongback/releases)
[![CI](https://github.com/Erfan817/strongback/actions/workflows/ci.yml/badge.svg)](https://github.com/Erfan817/strongback/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![Electron](https://img.shields.io/badge/Electron-45-47848F?style=flat-square&logo=electron&logoColor=white)](https://www.electronjs.org/)
[![License](https://img.shields.io/github/license/Erfan817/strongback?style=flat-square)](LICENSE)

[下载 Windows 安装包](https://github.com/Erfan817/strongback/releases/latest) · [查看分层评测报告](reports/report.md) · [开发文档](docs/04-开发文档.md)

</div>

---

## Strongback 是什么？

Strongback 是一个可观察、可恢复、可评测的**证据驱动智能排障助手**，面向研发测试与运行故障。它从 **Python / Git / `pytest`** 场景起步，规划联合分析日志、配置中心、MySQL、Redis、Kafka、代码和测试结果。

它不把排障简化成黑盒聊天，而是围绕一次 `Incident` 组织多数据源调查：

```text
incident_intake → evidence_collection → timeline_correlation
                                      → root_cause_analysis
                                      → remediation_validation
```

当前已实现的 `issue_diagnosis → coding → review → validation` 继续作为编码排障兼容流程保留。每一次模型推理、工具调用、阶段交接与人工审批都会落盘到 `events.jsonl`。新的五阶段只读 Mock 调查已沿用这条事件溯源链路，支持查询、时间线、根因报告、修复建议和验证事件，因此可以：

- 实时观察 Agent 的每一步 Trace；
- 在崩溃或中断后从事件日志确定性恢复；
- 零模型调用离线 Replay 任意历史 Run；
- 对 Skills、知识库与 MCP 的增益进行可复现的 A/B 分层评测。

## 核心特性

> 当前 v0.1.0 已实现的能力与规划中的智能排障能力分开描述。源码版 CLI 与桌面已支持本地 JSONL 日志和 JSON 配置快照调查、报告与证据回放。MySQL 固定只读统计适配器已通过离线假驱动与隔离 MySQL 8.0.43 非 TLS/TLS 互操作验证，生产接入仍待验收；Redis/Kafka 固定只读适配器已通过假客户端测试，真实集群互操作仍待建设；Loki/Nacos 已有 HTTPS 固定只读 CLI 查询和离线 Mock 测试，真实服务互操作待验证。

| 能力 | 说明 |
|---|---|
| **双进程解耦架构** | Electron 桌面外壳负责可视化工作台与审批交互，Python Sidecar 通过本地 `127.0.0.1` REST + SSE 驱动，进程间使用 `STRONGBACK_READY` 握手与 Bearer Token 鉴权。 |
| **LangGraph 编排内核** | 阶段流水线与阶段内循环基于 LangGraph `StateGraph`，支持条件路由、工具自愈与有界回退重试；所有状态变更仍以 `EventStore.append()` 写入事件日志。 |
| **纯事件溯源** | `runs/<run_id>/events.jsonl` 是运行态唯一真相源，每行独立 JSON，写入强制 `flush + os.fsync`，`seq` 严格连续递增。支持 `resume` 幂等续跑与 `replay` 离线回放。 |
| **两段式 Skills** | 初始 System Prompt 只注入 Skill Catalog（`name + description`）；进入对应阶段时才按需注入匹配的 `SKILL.md` 正文，避免上下文污染。 |
| **本地知识库 + 溯源** | 基于 SQLite FTS5 与 BM25 的中文/英文混合检索，知识文档强制声明 `source` URL，诊断证据必须引用真实检索来源。 |
| **四阶段有界闭环** | 每个阶段有独立 Stage ACL、结构化交接契约与最大回退次数；Review `BLOCK` 或 Validation 失败会带上下文回退至 Coding。 |
| **安全沙箱与人工审批** | `Workspace.resolve_safe()` 拦截路径逃逸与越界符号链接；`edit_file` / `write_file` / `run_tests` 等高危工具在桌面端触发审批挂起，等待人工允许或拒绝。 |
| **`stdio` MCP Client** | 基于标准库 `subprocess` + JSON-RPC 2.0 接入外部 MCP Server，复用 Stage ACL、事件日志与工具输出截断预算。 |
| **离线确定性评测** | 内置 17 道离线契约回归题与四维评分器，对比 `baseline` / `skills_only` / `full` 三组配置，CI 自动执行区分度门禁。 |
| **开箱即用的 Windows 安装包** | 内置 PyInstaller 打包的 Sidecar，不依赖本机预装 Python；用户数据（`runs/`、知识库索引、演示工作区）位于 `%APPDATA%\strongback-desktop`。 |
| **只读调查链路** | `Incident`、`Evidence`、`Hypothesis` 和 `Connector` 支持五阶段调查、证据时间线、根因报告、数值验证、事件恢复与 Replay。桌面入口仅接受本地文件和离线剧本。CLI 可在显式确认后查询 Loki/Nacos HTTPS 端点。MySQL 已完成隔离实例互操作验证，Loki/Nacos 仅通过 HTTP Mock 测试，Redis/Kafka 仅通过假客户端测试。 |

## 架构总览

```mermaid
flowchart TB
    subgraph D["桌面外壳 desktop/ · Electron + React + TypeScript"]
        UI["三栏工作台<br/>Sidebar · CenterPanel · TracePanel"]
        PRELOAD["preload.ts<br/>contextBridge 最小接口"]
        MAIN["主进程<br/>BrowserWindow · IPC · Sidecar 生命周期"]
        UI --> PRELOAD --> MAIN
    end

    subgraph S["核心运行时 src/strongback/ · Python 3.11+ + LangGraph"]
        API["本地 REST + SSE Sidecar<br/>动态端口 + Bearer Token"]
        PIPE["诊断 StateGraph<br/>Incident · Evidence · Hypothesis"]
        COMPAT["编码兼容流程<br/>issue_diagnosis → coding → review → validation"]
        EVENTS["EventStore<br/>runs/&lt;run_id&gt;/events.jsonl"]
        TOOLS["ToolBox / Connector<br/>ACL · 脱敏 · 审批"]
        SKILLS["两段式 Skills"]
        KB["SQLite FTS5 知识库"]
        MCP["stdio MCP Client"]
        API --> PIPE
        API --> COMPAT
        PIPE --> EVENTS
        COMPAT --> EVENTS
        PIPE --> TOOLS
        COMPAT --> TOOLS
        PIPE --> SKILLS
        TOOLS --> KB
        TOOLS --> MCP
    end

    MAIN -->|"启动握手 / REST + SSE"| API
```

## 快速开始

### 方式一：下载 Windows 安装包

前往 [Releases](https://github.com/Erfan817/strongback/releases/latest) 下载 `Strongback-0.1.0-Setup.exe`，安装后直接启动即可。安装包已内置 Python Sidecar、Skills、知识库与演示工作区。

> 当前版本未配置代码签名，Windows SmartScreen 可能提示“未知发布者”。

### 方式二：从源码运行

环境要求：

- Python **3.11+**
- Node.js **20+** 与 npm
- Windows 为当前主要验证平台；Linux / macOS 开发环境亦可用于内核测试

**1. 安装 Python 内核依赖并运行测试**

```powershell
Set-Location D:\Strongback
$env:PYTHONPATH = "src"

python -m pip install -e . pytest
python -m strongback --version
python -m pytest -q

# 桌面离线测试与真实 Electron 调查冒烟（会打开测试窗口）
npm --prefix desktop test
npm --prefix desktop run test:native
```

**2. 启动桌面端开发模式**

```powershell
Set-Location D:\Strongback\desktop
npm install
npm run dev
```

需要配置真实模型时，在启动 Electron 前设置环境变量（兼容 OpenAI Chat Completions 端点）：

```powershell
$env:OPENAI_API_KEY = "sk-..."
$env:OPENAI_BASE_URL = "https://api.openai.com/v1"   # 可选
$env:STRONGBACK_MODEL = "gpt-4o-mini"                # 可选
npm run dev
```

源码版桌面默认选择 `examples/local_incident/`，可直接通过“本地只读调查”模式使用 `plan.json`、`sources.json` 与 `analysis.json`。分析答案和日志内容均为预置合成数据，未执行真实修复。打包配置已登记该示例，尚未重新生成安装包。

编码兼容流程的离线演示可使用 `STRONGBACK_SCRIPT` 指向 `ScriptedModel` 剧本 JSON 文件；设置 `STRONGBACK_AUTO_RUN=1` 后，新建任务会在后台自动执行四阶段流水线。

## CLI 速查

所有命令均可通过 `python -m strongback <subcommand>` 调用（需设置 `PYTHONPATH=src` 或安装为包）。

```powershell
# 查看版本
python -m strongback --version

# 启动 Sidecar（开发调试，可显式传入 token）
$env:STRONGBACK_TOKEN = "dev-token"
python -m strongback serve --host 127.0.0.1 --port 0

# 在指定工作区执行四阶段流水线（离线剧本或真实模型）
python -m strongback run `
  --task "修复 safe_divide 除零缺陷" `
  --workspace examples/demo_py_workspace `
  --script path\to\script.json `
  --auto-approve

# 本地文件只读调查（合成日志/配置，预置模型答案，无网络访问）
python -m strongback investigate --workspace examples/local_incident --plan plan.json --sources sources.json --script analysis.json --run-id local-investigation --json

# 从事件日志回放本地调查，不重新读取数据源或调用模型
python -m strongback investigate --workspace examples/local_incident --plan plan.json --sources sources.json --script analysis.json --run-id local-investigation --replay --json

# 分层评测并生成 Markdown 报告
python -m strongback eval --report reports/report.md

# 真实模型能力评测（配置方式见 benchmarks/README.md，会产生模型 API 费用）
python -m strongback bench --tasks-dir benchmarks/tasks --trials 1 --configs baseline,skills_only,knowledge_only,full --report reports/bench-first-batch.md

# 查看 Skills Catalog / 阶段注入 / 单个 Skill
python -m strongback skills
python -m strongback skills --stage issue_diagnosis
python -m strongback skills --name traceback-diagnose

# 构建知识库索引并检索
python -m strongback knowledge --rebuild --query "ZeroDivisionError 除零异常"

# 查看事件、离线回放与断点续跑
python -m strongback trace --run-id <run_id>
python -m strongback replay --run-id <run_id>
python -m strongback resume --run-id <run_id>
```

`serve` 还支持 `--auto-run`、`--mcp-config`、`--skills-dir`、`--knowledge-dir`、`--knowledge-db` 等参数，便于桌面端与打包态定制运行时路径。

## 分层评测

评测对比三组配置：

- `baseline`：关闭 Skills、知识库与 MCP；
- `skills_only`：仅启用 Skills；
- `full`：全部能力开启。

评分维度与权重固定为 **契约合规 20% + 过程规范 20% + 知识溯源 30% + 验证结果 30%**，门禁要求：`full pass@1 >= 0.85`、`baseline pass@1 <= 0.20`、差值 `>= 0.50`。

当前 17 题离线题库结果：

| 配置 | pass@1 | 平均分 | 契约合规 | 过程规范 | 知识溯源 | 验证结果 |
|---|---:|---:|---:|---:|---:|---:|
| `baseline` | 0.00 | 0.20 | 1.00 | 0.00 | 0.00 | 0.00 |
| `skills_only` | 0.00 | 0.70 | 1.00 | 1.00 | 0.00 | 1.00 |
| `full` | **1.00** | **1.00** | 1.00 | 1.00 | 1.00 | 1.00 |

完整逐题明细见 [reports/report.md](reports/report.md)。评测 100% 离线确定性执行，不依赖真实大模型 API Key 或外网。

## 发布说明

### v0.1.0 — 2026-12-22

首个 Windows 桌面端版本：

- 交付 `Strongback-0.1.0-Setup.exe`（Windows x64 NSIS 安装包），内置 Sidecar、Skills、知识库与演示工作区，无需本机预装 Python。
- 完成四阶段闭环、事件溯源 `resume` / `replay`、两段式 Skills、SQLite FTS5 知识库、`stdio` MCP、桌面端审批与 Trace 工作台。
- 分层评测门禁通过：`full pass@1 = 1.00`、`baseline pass@1 = 0.00`、差值 `1.00`。
- 安装包随附 `LICENSE`，项目采用 GNU AGPL v3.0（`AGPL-3.0-only`）。
- 已知限制：暂未配置代码签名，5 分钟演示视频尚未录制。

完整发布说明与 SHA-256 校验信息见 [docs/06-发布说明.md](docs/06-发布说明.md)，历史版本见 [GitHub Releases](https://github.com/Erfan817/strongback/releases)。

## 项目结构

```text
Strongback/
├── src/strongback/              # Python 内核与 Sidecar
│   ├── store.py                 # Append-only JSONL 事件溯源与状态重建
│   ├── model.py                 # ModelProtocol / ScriptedModel / OpenAICompatModel
│   ├── harness.py               # 单阶段 LangGraph 循环、自愈、Context Budget
│   ├── pipelines.py             # 四阶段有界闭环与契约校验
│   ├── tools.py                 # 7 个核心工具、路径沙箱、Stage ACL、审批
│   ├── skills.py                # 两段式 Skills 加载器
│   ├── knowledge.py             # SQLite FTS5 + BM25 知识库
│   ├── mcp_client.py            # stdio JSON-RPC 2.0 MCP 客户端
│   ├── mock_mcp_server.py       # 本地 Mock MCP Server
│   ├── server.py                # REST + SSE Sidecar、鉴权、审批唤醒
│   ├── eval.py                  # 分层评测器与报告生成
│   └── cli.py                   # 命令行入口
├── desktop/                     # Electron + React + TypeScript 桌面外壳
│   ├── electron/                # main / sidecar / preload / types
│   ├── src/                     # 三栏工作台、Diff 卡片、审批条、Trace 面板
│   ├── resources/               # 应用图标
│   └── electron-builder.yml     # Windows NSIS 打包配置
├── packaging/                   # PyInstaller Sidecar 构建入口与脚本
├── skills/                      # PC 排障 Skills（SKILL.md）
├── knowledge/                   # 带 source URL 的 Python / Git / pytest 知识文档
├── examples/demo_py_workspace/  # 可运行 pytest 的演示排障工程
├── tests/                       # pytest 自动化测试套件
├── reports/                     # 分层评测报告
└── docs/                        # 产品、计划、UI、开发与测试文档
```

## 开发与验证

```powershell
# 1. Python 内核测试（必须全绿）
Set-Location D:\Strongback
$env:PYTHONPATH = "src"
python -m pytest -q

# 2. 分层评测门禁
python -m strongback eval --report reports/report.md

# 3. 桌面端类型检查与构建
Set-Location D:\Strongback\desktop
npm run typecheck
npm run build

# 4. 构建 Windows 安装包（需先 pip install pyinstaller）
npm run dist:win
```

打包脚本会依次执行 Electron 构建、PyInstaller Sidecar 构建与 `electron-builder` NSIS 打包，产物位于 `desktop/release/Strongback-<version>-Setup.exe`。

## 安全边界

- **Electron 隔离**：渲染进程强制 `contextIsolation: true`、`nodeIntegration: false`、`sandbox: true`，仅通过 `preload.ts` 暴露最小接口。
- **路径沙箱**：所有文件工具必须经过 `Workspace.resolve_safe()`，拒绝绝对路径、`../` 越界与指向工作区外的符号链接。
- **排障数据最小权限**：规划中的外部 Connector 默认只读，使用专用账号、查询超时、结果上限、查询审计和脱敏策略。
- **证据可追溯**：根因结论必须引用统一 `Evidence` 对象，包含来源、范围、时间窗口和 `evidence_id`。
- **Stage ACL**：编码兼容流程中诊断与审查阶段只读；仅 Coding 允许写文件；仅 Validation 允许执行测试。新的排障流程默认只读，修复动作独立审批。
- **精准编辑**：`edit_file` 要求 `old_string` 在文件中严格唯一匹配，否则返回结构化错误与行号提示。
- **高危审批**：写文件、执行测试、敏感数据访问和修复动作在桌面端挂起等待人工审批，审批结果写入事件日志。
- **上下文预算**：长工具输出自动截断并保留头尾，后续连接器结果需要支持分页或落盘引用。

> 当前版本的路径沙箱只约束内置文件工具，`run_tests` 仍可能以当前用户权限执行工作区代码。完整执行隔离和真实数据源连接器属于后续建设项。

## 文档导航

- [AGENTS.md](AGENTS.md)：多 Agent 协同开发规范与架构铁律
- [Strongback-实施指南.md](Strongback-实施指南.md)：全局实施路线图
- [产品设计与技术方案](docs/01-产品设计与技术方案.md)：双进程架构、REST + SSE 契约、MCP 与 ADR
- [项目计划](docs/02-项目计划.md)：Phase 0–5 WBS 与排期
- [UI / UX 设计](docs/03-UI-UX设计.md)：三栏布局、审批条与 CLI 规范
- [开发文档](docs/04-开发文档.md)：模块接口、事件 Schema 与 Electron 边界
- [测试文档](docs/05-测试文档.md)：L1–L4 测试矩阵与评测门禁
- [发布说明](docs/06-发布说明.md)：版本发布记录、验证结果与已知限制
- [对标改进清单](docs/07-对标改进清单.md)：对照同类开源项目的能力缺口与优化排期
- [智能排障产品与架构决策](docs/08-智能排障产品与架构决策.md)：Incident、Evidence、Connector 与根因分析主线

## License

[GNU Affero General Public License v3.0](LICENSE)（`AGPL-3.0-only`）© 2026 Strongback Contributors

本项目以 AGPL-3.0-only 许可开源。若修改本软件并通过网络向用户提供其功能，需按许可证要求向用户提供对应源代码。
