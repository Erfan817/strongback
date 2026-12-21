# Strongback UI / UX 设计规范

> 定位：以 **CLI 终端体验** 为核心（借鉴 `earendil-works/pi` 与 `Claude Code` 的信息密度控制），兼顾人机可读性与脚本可解析性。

---

## 1. 设计原则

1. **零噪音、高信噪比**：默认隐藏冗长的原始 JSON 与全量文件内容，仅展示当前阶段、关键动作摘要、状态徽章与耗时/Token 指标。
2. **渐进式披露（Progressive Disclosure）**：日常运行看简洁进度流；排障时通过 `strongback trace --verbose` 展开完整事件负载。
3. **人类与机器双友好**：终端交互支持 ANSI 彩色排版（自动检测 `isatty` 与 `NO_COLOR` 环境变量）；同时提供 `--json` 输出模式供 CI 或上层脚本消费。
4. **安全操作显式确认与清晰拒止**：默认禁用 Shell 执行，未授权调用时给出可直接复制执行的修复提示，而不是冷冰冰的栈跟踪。

---

## 2. CLI 命令信息架构

```text
strongback
├── run        --issue "..." [--workspace .] [--model scripted|openai] [--allow-shell] [--run-id ID]
├── resume     --run-id ID [--allow-shell]
├── trace      --run-id ID [--verbose] [--json]
├── replay     --run-id ID
├── skills     {list | show <name>}
├── knowledge  {index | search <query> [-k 3]}
└── eval       [--tasks 20] [--out reports/report.md]
```

---

## 3. 终端运行时交互设计（`run` / `resume`）

### 3.1 运行启动横幅
```text
Strongback v0.1.0 | Run ID: sb-20261221-a1b2 | Model: scripted | Shell: DISABLED
Workspace: D:\Strongback\examples\demo_android
------------------------------------------------------------------------
```

### 3.2 四阶段流转与工具调用呈现
每个阶段切换时输出醒目的阶段头，工具调用采用单行紧凑格式（含耗时与状态）：
```text
[Stage 1/4] Issue Diagnosis (skill: logcat-diagnose)
  -> read_file(app/build.gradle.kts) .................... OK (42 lines, 3ms)
  -> search_docs("Could not resolve dependency") ........ OK (3 hits, 5ms)
  [PASS] Contract verified: 2 hypotheses, 1 source cited | 184 tokens | 0.12s

[Stage 2/4] Coding (skill: gradle-build-doctor)
  -> read_file(gradle/libs.versions.toml) ............... OK (28 lines, 2ms)
  -> edit_file(gradle/libs.versions.toml) ............... OK (+1/-1 lines, 4ms)
  [PASS] Contract verified: 1 file modified | 210 tokens | 0.15s

[Stage 3/4] Review (skill: compose-review)
  -> git_diff() ......................................... OK (+1/-1, 18ms)
  [BLOCK] Found 1 blocking issue -> Retry Coding (1/2)
         [BLOCK] gradle/libs.versions.toml:14 | Version downgrade breaks KSP
```

### 3.3 最终汇总卡片
```text
------------------------------------------------------------------------
Run Completed: PASS (4 stages, 1 retry)
Total Steps: 9 | Total Tokens: 842 | Elapsed: 0.64s
Event Log: runs/sb-20261221-a1b2/events.jsonl
Next: strongback trace --run-id sb-20261221-a1b2
```

---

## 4. `trace` 时间线可视化排版

`strongback trace --run-id <id>` 将 `events.jsonl` 渲染为结构化时间线，帮助开发者 5 秒内定位卡点或失败原因：

```text
Trace: sb-20261221-a1b2 (status: PASS, events: 18, duration: 640ms)

#01  00:00.000  [STAGE_START]  issue_diagnosis
#02  00:00.012  [TOOL_CALL]    read_file {"path": "app/build.gradle.kts"}
#03  00:00.015  [TOOL_OK]      42 lines (truncated: false)
#04  00:00.045  [TOOL_CALL]    search_docs {"query": "gradle dependency"}
#05  00:00.050  [TOOL_OK]      3 chunks (sources: 2)
#06  00:00.120  [STAGE_END]    issue_diagnosis [PASS]
...
#11  00:00.380  [STAGE_RETRY]  review -> coding (attempt 1/2: Version downgrade)
```

---

## 5. 错误与安全边界提示 UX

所有拦截与异常必须遵循 **「发生了什么 + 为什么被拦 + 下一步怎么修」** 三段式文案：

| 触发场景 | 终端提示文案示例 |
|---|---|
| 未开 `--allow-shell` 调用 `run_tests` | `[DENIED] Tool 'run_tests' is disabled in safe mode. Re-run with --allow-shell to permit test execution.` |
| 路径逃逸 `../../etc/passwd` | `[SANDBOX] Access denied: '../../etc/passwd' resolves outside workspace root.` |
| `edit_file` 匹配多处 | `[EDIT_ERROR] Target snippet matched 3 locations in MainActivity.kt (lines 12, 45, 89). Provide more surrounding context.` |
| 断点续跑无未完成任务 | `[INFO] Run 'sb-20261221-a1b2' already finished at 2026-12-21T14:10:02. Use 'trace' or 'replay' to inspect.` |

---

## 6. 未来可选扩展：只读 Web Trace Viewer（v0.2+）

当前阶段严格保持零依赖 CLI；后续如需增强演示效果，可基于 Python 内置 `http.server` 提供单页只读看板：
- 左侧：Runs 列表与状态筛选（PASS / FAIL / INTERRUPTED）。
- 中部：四阶段瀑布流与重试回退连线。
- 右侧：点击任意事件节点查看模型 Prompt、Tool Call 入参与 FTS5 命中的知识来源链接。
