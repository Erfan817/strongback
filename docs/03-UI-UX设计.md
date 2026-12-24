# Strongback UI / UX 设计规范

> 主界面：**Electron 三栏智能排障工作台**
> 辅助界面：**`strongback` CLI**（面向离线诊断、benchmark、`pytest` 与 CI 门禁）
>
> 当前四阶段编码闭环界面继续兼容，主界面逐步迁移到事件上下文、调查时间线、根因假设和证据 Trace。

---

## 1. 设计理念

不做“又一个单栏聊天框”。Strongback 桌面端的核心设计目标是让 **Harness 底层机制肉眼可见**：
1. **状态透明**：当前处于四阶段哪一步、触发过几次重试、注入了哪份 Skill、消耗了多少 Token，一眼可见。
2. **安全可控**：高危操作（写文件、执行 `pytest`）以清晰的内联审批条呈现，而非静默执行或让用户背 CLI 参数。
3. **排障直觉**：右栏事件流与中栏执行卡片双向联动，点任意历史 Run 即可零消耗离线 `Replay`。

---

## 2. Electron 三栏工作台布局

后续主界面以一次 `Incident` 调查为中心。当前四阶段编码闭环继续兼容，新的布局职责如下：

- 左栏：事件标题、服务、环境、时间窗口、发布版本、数据源连接和权限状态。
- 中栏：调查时间线、根因假设、支持证据、反证、下一步查询和诊断结论。
- 右栏：Evidence Trace、查询耗时、返回规模、脱敏状态、模型用量和离线 Replay。


```text
+-----------------------------------------------------------------------------------+
| Strongback v0.1.0  |  Workspace: D:\demo_py_workspace [切换]  | Sidecar: ● Ready   |
+--------------------+--------------------------------------+-----------------------+
| 左栏 (240px)       | 中栏 (自适应主工作区)                  | 右栏 (340px)          |
|                    |                                      |                       |
| [+ 新建任务]        | [1.诊断 ✓]─>[2.编码 ●]─>[3.审查]─>[4.验证]| Trace 透视 [实时/回放] |
|                    |              ▲    └─(重试 1/2)─┘     |                       |
| 历史 Runs           |                                      | #01 STAGE_START       |
| ● sb-003 RUNNING   | > Tool: read_file(src/calc.py)  3ms  | #02 TOOL_CALL         |
| ✓ sb-002 PASS      | > Tool: search_docs("pytest")   5ms  | #03 TOOL_OK (3 hits)  |
| ! sb-001 INTERRUPT |                                      | #04 STAGE_END [PASS]  |
|   [▶ Resume 续跑]  | ┌─ 待审批：edit_file ──────────────┐  | #05 APPROVAL_REQ  ◀── |
|                    | │ 目标: src/calc.py (+2 / -1)      │  |                       |
| 能力开关 (A/B)      | │ - return a / b                   │  | ─── 节点详情 ────────  |
| [x] Skills (3)     | │ + return a / b if b else 0       │  | 注入 Skill:           |
| [x] FTS5 知识库(4)  | │        [拒绝]      [允许执行]     │  |  traceback-diagnose   |
| [x] MCP (1 server) | └──────────────────────────────────┘  | 来源引用:             |
| [x] 高危操作需审批  |                                      |  https://docs.python..|
+--------------------+--------------------------------------+-----------------------+
```

---

## 3. 核心交互流程规范

### 3.1 左栏：任务控制与能力开关
- **Workspace 切换**：点击后调用 Electron 原生目录选择对话框，自动校验目录存在性并展示当前 Git 分支。
- **历史 Runs 列表**：展示 `PASS`（绿）、`FAIL`（红）、`RUNNING`（蓝）、`WAITING_APPROVAL`（琥珀）、`INTERRUPTED`（灰）五种状态徽章；对 `INTERRUPTED` 任务直接显示 **「Resume 续跑」** 按钮。
- **能力开关**：勾选框实时控制新任务的 `enable_skills`、`enable_knowledge`、`enable_mcp` 与 `require_approval`，直观演示 A/B 对比效果。

### 3.2 中栏：四阶段闭环与人工审批
- **四阶段状态条**：顶部固定展示 `Issue Diagnosis → Coding → Review → Validation`。发生 Review `BLOCK` 或 Validation 失败回退时，高亮显示回退连线与当前重试次数（如 `Retry 1/2`）。
- **工具调用卡片**：默认折叠为单行（工具名、关键参数、耗时、是否截断），点击展开完整入参与输出；`edit_file` / `git_diff` 使用红绿 Unified Diff 视图渲染。
- **人工审批条**：收到 `approval/requested` 事件后，中栏底部平滑弹出审批卡片，展示目标文件 Diff 预览或完整 `pytest` 命令，提供 **「允许」** 与 **「拒绝（可填原因）」** 两个按钮；决策后卡片冻结为已审批记录。

### 3.3 右栏：Trace 时间线与离线 Replay
- **实时模式**：随 SSE 推送自动滚动，显示事件序号 `#seq`、相对耗时、事件类型与 Token 消耗。
- **节点透视**：点击任意事件节点，下半区展示对应 Payload、该阶段实际注入的 `SKILL.md` 名称、Context 截断标记，以及可点击跳转的知识库 `source` URL。
- **离线 Replay**：选中任意历史 Run 点击「Replay」，按序重放整条时间线且顶部明确标注 `OFFLINE REPLAY · 0 API CALLS`。

---

## 4. 底层 CLI 视图规范（供 `pytest` 与 CI 使用）

保留 CLI 子命令，输出支持 `--json` 供自动化脚本消费：

```text
strongback
├── serve      [--port 0] [--parent-pid PID] [--runs-dir runs]
├── run        --issue "..." [--workspace .] [--model scripted|openai] [--allow-shell] [--run-id ID]
├── resume     --run-id ID [--allow-shell]
├── trace      --run-id ID [--verbose] [--json]
├── replay     --run-id ID
├── skills     {list | show <name>}
├── knowledge  {index | search <query> [-k 3]}
└── eval       [--tasks 15] [--out reports/report.md] [--min-full-pass 0.85]
```

错误拦截文案统一遵循 **「发生了什么 + 原因 + 修复建议」** 三段式：
- `[DENIED] Tool 'run_tests' requires approval or --allow-shell.`
- `[SANDBOX] Access denied: '../../etc/passwd' resolves outside workspace root.`
- `[EDIT_ERROR] Target snippet matched 2 locations in app.py (lines 14, 42). Provide more context.`
