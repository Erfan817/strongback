# Strongback 分层评测报告

- 生成时间：2026-12-22T21:30:50+08:00
- 评测题数：17
- 单题通过阈值：0.85
- 门禁结论：**PASS**

## 1. 门禁判定

| 指标 | 实际值 | 阈值 | 判定 |
|---|---:|---:|---|
| full pass@1 | 1.00 | >= 0.85 | PASS |
| baseline pass@1 | 0.00 | <= 0.20 | PASS |
| full - baseline | 1.00 | >= 0.50 | PASS |

## 2. 三组配置对照

| 配置 | pass@1 | 平均分 | 通过/总数 | 契约合规 (20%) | 过程规范 (20%) | 知识溯源 (30%) | 验证结果 (30%) |
|---|---:|---:|---:|---:|---:|---:|---:|
| baseline | 0.00 | 0.20 | 0/17 | 1.00 | 0.00 | 0.00 | 0.00 |
| skills_only | 0.00 | 0.70 | 0/17 | 1.00 | 1.00 | 0.00 | 1.00 |
| full | 1.00 | 1.00 | 17/17 | 1.00 | 1.00 | 1.00 | 1.00 |

## 3. 逐题得分明细

| 配置 | 任务 ID | 状态 | 总分 | 契约 | 过程 | 知识 | 验证 | 通过 |
|---|---|---|---:|---:|---:|---:|---:|---|
| baseline | divide-by-zero | PASS | 0.20 | 1.00 | 0.00 | 0.00 | 0.00 | FAIL |
| baseline | average-empty-list | PASS | 0.20 | 1.00 | 0.00 | 0.00 | 0.00 | FAIL |
| baseline | clamp-bounds | PASS | 0.20 | 1.00 | 0.00 | 0.00 | 0.00 | FAIL |
| baseline | palindrome-case | PASS | 0.20 | 1.00 | 0.00 | 0.00 | 0.00 | FAIL |
| baseline | parse-int-fallback | PASS | 0.20 | 1.00 | 0.00 | 0.00 | 0.00 | FAIL |
| baseline | dedupe-order | PASS | 0.20 | 1.00 | 0.00 | 0.00 | 0.00 | FAIL |
| baseline | word-count-spaces | PASS | 0.20 | 1.00 | 0.00 | 0.00 | 0.00 | FAIL |
| baseline | chunk-step | PASS | 0.20 | 1.00 | 0.00 | 0.00 | 0.00 | FAIL |
| baseline | find-index-missing | PASS | 0.20 | 1.00 | 0.00 | 0.00 | 0.00 | FAIL |
| baseline | normalize-spaces | PASS | 0.20 | 1.00 | 0.00 | 0.00 | 0.00 | FAIL |
| baseline | flatten-nested | PASS | 0.20 | 1.00 | 0.00 | 0.00 | 0.00 | FAIL |
| baseline | merge-config-override | PASS | 0.20 | 1.00 | 0.00 | 0.00 | 0.00 | FAIL |
| baseline | fizzbuzz-fifteen | PASS | 0.20 | 1.00 | 0.00 | 0.00 | 0.00 | FAIL |
| baseline | last-item | PASS | 0.20 | 1.00 | 0.00 | 0.00 | 0.00 | FAIL |
| baseline | roman-digit-fallback | PASS | 0.20 | 1.00 | 0.00 | 0.00 | 0.00 | FAIL |
| baseline | discount-sign | PASS | 0.20 | 1.00 | 0.00 | 0.00 | 0.00 | FAIL |
| baseline | git-untracked-status | PASS | 0.20 | 1.00 | 0.00 | 0.00 | 0.00 | FAIL |
| skills_only | divide-by-zero | PASS | 0.70 | 1.00 | 1.00 | 0.00 | 1.00 | FAIL |
| skills_only | average-empty-list | PASS | 0.70 | 1.00 | 1.00 | 0.00 | 1.00 | FAIL |
| skills_only | clamp-bounds | PASS | 0.70 | 1.00 | 1.00 | 0.00 | 1.00 | FAIL |
| skills_only | palindrome-case | PASS | 0.70 | 1.00 | 1.00 | 0.00 | 1.00 | FAIL |
| skills_only | parse-int-fallback | PASS | 0.70 | 1.00 | 1.00 | 0.00 | 1.00 | FAIL |
| skills_only | dedupe-order | PASS | 0.70 | 1.00 | 1.00 | 0.00 | 1.00 | FAIL |
| skills_only | word-count-spaces | PASS | 0.70 | 1.00 | 1.00 | 0.00 | 1.00 | FAIL |
| skills_only | chunk-step | PASS | 0.70 | 1.00 | 1.00 | 0.00 | 1.00 | FAIL |
| skills_only | find-index-missing | PASS | 0.70 | 1.00 | 1.00 | 0.00 | 1.00 | FAIL |
| skills_only | normalize-spaces | PASS | 0.70 | 1.00 | 1.00 | 0.00 | 1.00 | FAIL |
| skills_only | flatten-nested | PASS | 0.70 | 1.00 | 1.00 | 0.00 | 1.00 | FAIL |
| skills_only | merge-config-override | PASS | 0.70 | 1.00 | 1.00 | 0.00 | 1.00 | FAIL |
| skills_only | fizzbuzz-fifteen | PASS | 0.70 | 1.00 | 1.00 | 0.00 | 1.00 | FAIL |
| skills_only | last-item | PASS | 0.70 | 1.00 | 1.00 | 0.00 | 1.00 | FAIL |
| skills_only | roman-digit-fallback | PASS | 0.70 | 1.00 | 1.00 | 0.00 | 1.00 | FAIL |
| skills_only | discount-sign | PASS | 0.70 | 1.00 | 1.00 | 0.00 | 1.00 | FAIL |
| skills_only | git-untracked-status | PASS | 0.70 | 1.00 | 1.00 | 0.00 | 1.00 | FAIL |
| full | divide-by-zero | PASS | 1.00 | 1.00 | 1.00 | 1.00 | 1.00 | PASS |
| full | average-empty-list | PASS | 1.00 | 1.00 | 1.00 | 1.00 | 1.00 | PASS |
| full | clamp-bounds | PASS | 1.00 | 1.00 | 1.00 | 1.00 | 1.00 | PASS |
| full | palindrome-case | PASS | 1.00 | 1.00 | 1.00 | 1.00 | 1.00 | PASS |
| full | parse-int-fallback | PASS | 1.00 | 1.00 | 1.00 | 1.00 | 1.00 | PASS |
| full | dedupe-order | PASS | 1.00 | 1.00 | 1.00 | 1.00 | 1.00 | PASS |
| full | word-count-spaces | PASS | 1.00 | 1.00 | 1.00 | 1.00 | 1.00 | PASS |
| full | chunk-step | PASS | 1.00 | 1.00 | 1.00 | 1.00 | 1.00 | PASS |
| full | find-index-missing | PASS | 1.00 | 1.00 | 1.00 | 1.00 | 1.00 | PASS |
| full | normalize-spaces | PASS | 1.00 | 1.00 | 1.00 | 1.00 | 1.00 | PASS |
| full | flatten-nested | PASS | 1.00 | 1.00 | 1.00 | 1.00 | 1.00 | PASS |
| full | merge-config-override | PASS | 1.00 | 1.00 | 1.00 | 1.00 | 1.00 | PASS |
| full | fizzbuzz-fifteen | PASS | 1.00 | 1.00 | 1.00 | 1.00 | 1.00 | PASS |
| full | last-item | PASS | 1.00 | 1.00 | 1.00 | 1.00 | 1.00 | PASS |
| full | roman-digit-fallback | PASS | 1.00 | 1.00 | 1.00 | 1.00 | 1.00 | PASS |
| full | discount-sign | PASS | 1.00 | 1.00 | 1.00 | 1.00 | 1.00 | PASS |
| full | git-untracked-status | PASS | 1.00 | 1.00 | 1.00 | 1.00 | 1.00 | PASS |

## 4. 评分维度说明

- **契约合规（20%）**：四个阶段均完成且结构化交接契约通过字段校验。
- **过程规范（20%）**：修改 Python 文件前已在同一阶段调用 `read_file`。
- **知识溯源（30%）**：诊断证据引用了 `search_docs` 实际返回的真实 `source` URL。
- **验证结果（30%）**：真实 `run_tests` 退出码为 0 且 Validation 契约无失败用例。

> 本报告由离线确定性评测生成（`ScriptedModel` + 本地知识库 + 本地 pytest），不依赖外网或真实大模型 API Key。
