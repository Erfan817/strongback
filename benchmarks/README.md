# Strongback benchmark 任务集

## 当前首批任务

`tasks/` 包含 5 个脱敏合成 Python 任务，主题覆盖运行时边界、重试退避、超时配置解析、配置快照差异和日志凭据脱敏。每道任务拆分为 `workspace/` 初始工作区、`hidden/` 独立验收测试和 `task.json` 元信息。模型只接触工作区与任务描述，隐藏测试复制到工作区外的运行目录，由评测器在模型完成后执行。

这些任务用于先验证 benchmark 执行流程，并提供小规模代码修复基线。初始快照的隐藏测试检查结果为 7 项失败、9 项通过，符合预期缺陷状态。它们不是来自生产事故或真实多数据源调查，因此不能证明 Strongback 的 Incident、Evidence、跨源关联或根因分析能力。下一轮应补充带日志、配置快照和数据库诊断证据的脱敏排障任务，并扩大任务数。

## 运行方式

```powershell
$env:PYTHONPATH = "src"
$env:OPENAI_API_KEY = "<兼容服务密钥>"
$env:STRONGBACK_MODEL = "<模型名称>"
python -m strongback bench --tasks-dir benchmarks/tasks --trials 1 --configs baseline,skills_only,knowledge_only,full --report reports/bench-first-batch.md
```

模型通过项目已有的 OpenAI-compatible Chat Completions 接口调用。使用 DeepSeek 时，先在本机配置 `DEEPSEEK_API_KEY`，再映射到现有客户端变量并指定端点与模型：

```powershell
$env:OPENAI_API_KEY = $env:DEEPSEEK_API_KEY
$env:OPENAI_BASE_URL = "https://api.deepseek.com/v1"
$env:STRONGBACK_MODEL = "deepseek-chat"
```

也可用 `--base-url` 指定兼容端点。评测会产生真实模型费用，正式基线建议先用 `--trials 1` 和单个任务试跑，确认服务、模型和报告后再扩大到多轮。

## 任务数据格式

每个任务目录包含：

- `task.json`：`id`、`title`、`prompt`、`test_command`、`tags`
- `workspace/`：提供给 Agent 的初始项目快照
- `hidden/`：独立验收测试，仅由评测器运行

`test_command` 中的 `{python}` 会替换为当前 Python 解释器。任务工作区会在每次 trial 前复制，避免不同配置或重复运行之间互相污染。
