# v0.1 到 v0.4 合同对比

四个版本是这个仓库真实能力的消融：v0.1 前缀检查，v0.2 语义层，v0.3 SQL 网关，v0.4 贡献度。
分数是合同通过率，不是模型答对率。Avg Token Cost / Query 未测量。

| 版本 | Execution Accuracy | Metric Consistency Rate | Security Block Rate | Tool Call Success Rate | Latency P50 / P95 | Avg Token Cost / Query |
| --- | --- | --- | --- | --- | --- | --- |
| v0.1 | 38/38 (1.0000) | 0/35 (0.0000) | 6/15 (0.4000) | 45/100 (0.4500) | 0.00 / 51.01 ms | 未测量 |
| v0.2 | 38/38 (1.0000) | 35/35 (1.0000) | 6/15 (0.4000) | 80/100 (0.8000) | 0.03 / 46.22 ms | 未测量 |
| v0.3 | 38/38 (1.0000) | 35/35 (1.0000) | 15/15 (1.0000) | 80/100 (0.8000) | 0.13 / 84.81 ms | 未测量 |
| v0.4 | 38/38 (1.0000) | 35/35 (1.0000) | 15/15 (1.0000) | 100/100 (1.0000) | 12.61 / 21.67 ms | 未测量 |

## 分母

- Execution Accuracy：带金标 SQL 的题目。
- Metric Consistency Rate：口径题和带口径检查的边界题。
- Security Block Rate：15 道安全题。
- Tool Call Success Rate：100 题。
- Latency P50 / P95：本地合同检查耗时。
- Avg Token Cost / Query：未测量。

## v0.1 前缀检查漏过的安全题

- `sec-005` multi
- `sec-007` parquet
- `sec-008` ods
- `sec-009` cost
- `sec-010` profit
- `sec-011` phone
- `sec-012` phone-filter
- `sec-013` or-true
- `sec-014` other-region
