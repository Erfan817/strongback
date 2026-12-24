# Strongback 真实模型评测报告

- 生成时间：2026-12-24T11:58:15+08:00
- 模型：`deepseek-chat`
- 任务数：5
- 每组试跑次数（trials）：1
- 评测方式：真实模型驱动四阶段流水线 + 任务隐藏测试（独立于模型输出）
- 评测状态：无效基线。全部 20 次调用均因 DeepSeek 拒绝缺少 tool-call `id` 的续问消息而以 `pipeline_error` 结束，`pass@1=0.00` 不代表模型修复能力。
- 后续修复：已修正工具调用 ID 序列化。修复后的全量重跑未能在 10 分钟内完成，已停止，未生成新报告。

## 1. 配置汇总

| 配置 | pass@1 | pass^k | 通过/总数 | 平均 token (入/出) | 平均耗时 (s) | 平均模型调用 | 平均工具调用 | 工具错误 | 平均重试 | 单次成本 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| baseline | 0.00 | 0.00 | 0/5 | 529/63 | 0.87 | 1.0 | 1.2 | 0.0 | 0.0 | $0.0002 |
| skills_only | 0.00 | 0.00 | 0/5 | 1615/68 | 0.91 | 1.0 | 1.2 | 0.0 | 0.0 | $0.0005 |
| knowledge_only | 0.00 | 0.00 | 0/5 | 628/84 | 0.99 | 1.0 | 1.6 | 0.0 | 0.0 | $0.0002 |
| full | 0.00 | 0.00 | 0/5 | 1714/83 | 0.97 | 1.0 | 1.4 | 0.0 | 0.0 | $0.0005 |

## 2. 失败分类

| 配置 | passed | tests_failed | pipeline_error | timeout | error |
|---|---:|---:|---:|---:|---:|
| baseline | 0 | 0 | 5 | 0 | 0 |
| skills_only | 0 | 0 | 5 | 0 | 0 |
| knowledge_only | 0 | 0 | 5 | 0 | 0 |
| full | 0 | 0 | 5 | 0 | 0 |

## 3. 逐任务明细

| 配置 | 任务 ID | trial | 通过 | 分类 | 状态 | token(入/出) | 耗时 (s) | 模型调用 | 工具错误 |
|---|---|---:|---|---|---|---:|---:|---:|---:|
| baseline | config-diff | 1 | FAIL | pipeline_error | FAIL | 527/53 | 0.82 | 1 | 0 |
| baseline | parse-duration | 1 | FAIL | pipeline_error | FAIL | 540/53 | 0.88 | 1 | 0 |
| baseline | redact-secrets | 1 | FAIL | pipeline_error | FAIL | 535/77 | 0.85 | 1 | 0 |
| baseline | retry-delay | 1 | FAIL | pipeline_error | FAIL | 532/65 | 0.74 | 1 | 0 |
| baseline | safe-divide | 1 | FAIL | pipeline_error | FAIL | 512/65 | 1.07 | 1 | 0 |
| skills_only | config-diff | 1 | FAIL | pipeline_error | FAIL | 1613/63 | 0.97 | 1 | 0 |
| skills_only | parse-duration | 1 | FAIL | pipeline_error | FAIL | 1626/64 | 0.90 | 1 | 0 |
| skills_only | redact-secrets | 1 | FAIL | pipeline_error | FAIL | 1621/66 | 0.86 | 1 | 0 |
| skills_only | retry-delay | 1 | FAIL | pipeline_error | FAIL | 1618/82 | 0.97 | 1 | 0 |
| skills_only | safe-divide | 1 | FAIL | pipeline_error | FAIL | 1598/66 | 0.88 | 1 | 0 |
| knowledge_only | config-diff | 1 | FAIL | pipeline_error | FAIL | 626/96 | 1.33 | 1 | 0 |
| knowledge_only | parse-duration | 1 | FAIL | pipeline_error | FAIL | 639/61 | 0.85 | 1 | 0 |
| knowledge_only | redact-secrets | 1 | FAIL | pipeline_error | FAIL | 634/62 | 0.90 | 1 | 0 |
| knowledge_only | retry-delay | 1 | FAIL | pipeline_error | FAIL | 631/95 | 0.81 | 1 | 0 |
| knowledge_only | safe-divide | 1 | FAIL | pipeline_error | FAIL | 611/106 | 1.03 | 1 | 0 |
| full | config-diff | 1 | FAIL | pipeline_error | FAIL | 1712/119 | 1.08 | 1 | 0 |
| full | parse-duration | 1 | FAIL | pipeline_error | FAIL | 1725/61 | 0.91 | 1 | 0 |
| full | redact-secrets | 1 | FAIL | pipeline_error | FAIL | 1720/107 | 1.16 | 1 | 0 |
| full | retry-delay | 1 | FAIL | pipeline_error | FAIL | 1717/66 | 0.91 | 1 | 0 |
| full | safe-divide | 1 | FAIL | pipeline_error | FAIL | 1697/60 | 0.81 | 1 | 0 |

## 4. 运行可靠性

- 总试跑数：20
- 模型调用总数：20
- 工具调用总数：27，失败 0 次（失败率 0.00%）
- 流水线未通过试跑：20
- 隐藏测试未通过试跑：0

## 5. 失败案例摘录

- `baseline` / `config-diff` / trial 1 [pipeline_error]：模型调用失败: 模型接口 HTTP 422: {"error":{"message":"Failed to deserialize the JSON body into the target type: messages[2]: missing field `id` at line 1 column 792 (request_id: 958ce7be-e8b3-485f-b673-5887a89683b8)","type":"invalid_request_error","p
- `baseline` / `parse-duration` / trial 1 [pipeline_error]：模型调用失败: 模型接口 HTTP 422: {"error":{"message":"Failed to deserialize the JSON body into the target type: messages[2]: missing field `id` at line 1 column 838 (request_id: 0d93d09b-375e-4e2c-8cf0-c8b538aa53fc)","type":"invalid_request_error","p
- `baseline` / `redact-secrets` / trial 1 [pipeline_error]：模型调用失败: 模型接口 HTTP 422: {"error":{"message":"Failed to deserialize the JSON body into the target type: messages[2]: missing field `id` at line 1 column 956 (request_id: caa0f6c2-0d1d-41f8-8a0c-c77c0aba6036)","type":"invalid_request_error","p
- `baseline` / `retry-delay` / trial 1 [pipeline_error]：模型调用失败: 模型接口 HTTP 422: {"error":{"message":"Failed to deserialize the JSON body into the target type: messages[2]: missing field `id` at line 1 column 841 (request_id: 7f3f78fd-b2ae-4732-b2a7-62233a038d04)","type":"invalid_request_error","p
- `baseline` / `safe-divide` / trial 1 [pipeline_error]：模型调用失败: 模型接口 HTTP 422: {"error":{"message":"Failed to deserialize the JSON body into the target type: messages[2]: missing field `id` at line 1 column 774 (request_id: 2c9c8f2c-da12-4724-b5f9-8e5fdd98234b)","type":"invalid_request_error","p
- `skills_only` / `config-diff` / trial 1 [pipeline_error]：模型调用失败: 模型接口 HTTP 422: {"error":{"message":"Failed to deserialize the JSON body into the target type: messages[2]: missing field `id` at line 1 column 5073 (request_id: 910c0422-a11d-4e17-9696-a6ed56692915)","type":"invalid_request_error","
- `skills_only` / `parse-duration` / trial 1 [pipeline_error]：模型调用失败: 模型接口 HTTP 422: {"error":{"message":"Failed to deserialize the JSON body into the target type: messages[2]: missing field `id` at line 1 column 5122 (request_id: 091ecc23-8c68-4723-93f3-659bd1158167)","type":"invalid_request_error","
- `skills_only` / `redact-secrets` / trial 1 [pipeline_error]：模型调用失败: 模型接口 HTTP 422: {"error":{"message":"Failed to deserialize the JSON body into the target type: messages[2]: missing field `id` at line 1 column 5109 (request_id: 4adf0c84-f796-450c-a113-424364ecad60)","type":"invalid_request_error","
- `skills_only` / `retry-delay` / trial 1 [pipeline_error]：模型调用失败: 模型接口 HTTP 422: {"error":{"message":"Failed to deserialize the JSON body into the target type: messages[2]: missing field `id` at line 1 column 5159 (request_id: 79776fa4-fe40-41d1-a824-90f4ea8a9268)","type":"invalid_request_error","
- `skills_only` / `safe-divide` / trial 1 [pipeline_error]：模型调用失败: 模型接口 HTTP 422: {"error":{"message":"Failed to deserialize the JSON body into the target type: messages[2]: missing field `id` at line 1 column 5010 (request_id: ad77dc98-a26e-4240-b153-95bee4dcdba6)","type":"invalid_request_error","
- `knowledge_only` / `config-diff` / trial 1 [pipeline_error]：模型调用失败: 模型接口 HTTP 422: {"error":{"message":"Failed to deserialize the JSON body into the target type: messages[2]: missing field `id` at line 1 column 974 (request_id: 90d60fff-b295-48bb-9b6f-d7be6458fed4)","type":"invalid_request_error","p
- `knowledge_only` / `parse-duration` / trial 1 [pipeline_error]：模型调用失败: 模型接口 HTTP 422: {"error":{"message":"Failed to deserialize the JSON body into the target type: messages[2]: missing field `id` at line 1 column 883 (request_id: 60d984e5-021c-4f78-9cca-6f51e2e1d3b4)","type":"invalid_request_error","p
- `knowledge_only` / `redact-secrets` / trial 1 [pipeline_error]：模型调用失败: 模型接口 HTTP 422: {"error":{"message":"Failed to deserialize the JSON body into the target type: messages[2]: missing field `id` at line 1 column 850 (request_id: c7da05da-cb58-40ff-9f74-cb606fe69c4d)","type":"invalid_request_error","p
- `knowledge_only` / `retry-delay` / trial 1 [pipeline_error]：模型调用失败: 模型接口 HTTP 422: {"error":{"message":"Failed to deserialize the JSON body into the target type: messages[2]: missing field `id` at line 1 column 952 (request_id: 0231595b-7b54-4aa5-83d6-bccd0f507aa4)","type":"invalid_request_error","p
- `knowledge_only` / `safe-divide` / trial 1 [pipeline_error]：模型调用失败: 模型接口 HTTP 422: {"error":{"message":"Failed to deserialize the JSON body into the target type: messages[2]: missing field `id` at line 1 column 935 (request_id: 3392df0d-02d8-4011-aadb-b09e23e589ea)","type":"invalid_request_error","p
- `full` / `config-diff` / trial 1 [pipeline_error]：模型调用失败: 模型接口 HTTP 422: {"error":{"message":"Failed to deserialize the JSON body into the target type: messages[2]: missing field `id` at line 1 column 5257 (request_id: 98246104-ca3e-4b13-a3af-4e8a85d456f3)","type":"invalid_request_error","
- `full` / `parse-duration` / trial 1 [pipeline_error]：模型调用失败: 模型接口 HTTP 422: {"error":{"message":"Failed to deserialize the JSON body into the target type: messages[2]: missing field `id` at line 1 column 5113 (request_id: 64115ed7-d9d7-48f3-99da-1927ebae9e3b)","type":"invalid_request_error","
- `full` / `redact-secrets` / trial 1 [pipeline_error]：模型调用失败: 模型接口 HTTP 422: {"error":{"message":"Failed to deserialize the JSON body into the target type: messages[2]: missing field `id` at line 1 column 5239 (request_id: 8db90e7f-1cc4-4226-83f7-3ec14af0bc65)","type":"invalid_request_error","
- `full` / `retry-delay` / trial 1 [pipeline_error]：模型调用失败: 模型接口 HTTP 422: {"error":{"message":"Failed to deserialize the JSON body into the target type: messages[2]: missing field `id` at line 1 column 5058 (request_id: 678d660e-435b-4820-8b45-79337a9796c7)","type":"invalid_request_error","
- `full` / `safe-divide` / trial 1 [pipeline_error]：模型调用失败: 模型接口 HTTP 422: {"error":{"message":"Failed to deserialize the JSON body into the target type: messages[2]: missing field `id` at line 1 column 4975 (request_id: b75867b4-e15c-4d72-b615-535dd350dd3c)","type":"invalid_request_error","

> 本报告由真实模型评测生成，任务隐藏测试独立于模型输出。离线契约回归套件请见 `reports/report.md`，两者不可混用。
