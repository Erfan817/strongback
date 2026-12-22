---
name: traceback-diagnose
description: 依据异常类型与栈回溯（Traceback）定位 Python 故障根因，并产出可被验证的排查假设
stage: issue_diagnosis
---

# 栈回溯诊断（traceback-diagnose）

当输入包含 Python 异常、`pytest` 失败输出或断言差异时使用本 Skill。目标是把“现象”收敛为“带证据的根因假设”，并给出下一步动作。

## 分析步骤

1. **从下往上读栈**：最后一个 `File "...", line N, in <func>` 是抛出点；向上追溯最近的**项目源码帧**（排除 `site-packages`、标准库与 `pytest` 内部帧），那里才是需要修改的位置。
2. **按异常类型分类**：
   - `ZeroDivisionError` / `TypeError` / `AttributeError`：优先核对当前帧的入参与对象类型。
   - `AssertionError`：对照 `assert` 左右两侧的期望值与实际值，确认是代码缺陷还是测试期望过时。
   - `NameError` / `ImportError`：多半是拼写、作用域或导入路径问题。
   - `KeyError` / `IndexError`：检查键名、默认值与边界条件。
3. **核对上下文**：用 `read_file` 读取抛出点前后各 10～20 行，确认函数契约与调用方是否一致；不要只看报错那一行。
4. **区分根因与表象**：同一根因可能触发多处失败；先解释“为什么这里会得到这个值”，再提出最小修复方向。
5. **检索知识库**：用 `search_docs` 查询相关主题，并在证据中引用返回的 `source` URL。

## 输出契约提醒

诊断阶段的最终输出必须包含：

- `hypotheses`：按置信度排序的根因假设列表（每条说明机制，而非只写“有 bug”）；
- `evidence`：文件路径（建议 `path:line` 格式）或知识库 `source` URL 列表；
- `next_action`：下一步最小排查或修复动作。

严禁在诊断阶段修改任何文件。
