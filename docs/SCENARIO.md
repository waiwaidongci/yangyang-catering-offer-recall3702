# 团餐报价操作演示

在新数据库中运行 `python3 -m service --db state/demo.sqlite3 demo`。输出包含逐步的动作名和结构化结果。下表按顺序列出动作与每步预期响应。

| 步骤 | 动作 | 预期响应字段 |
| --- | --- | --- |
| 1 | `publish-territory` | revision |
| 2 | `publish-offer` | offer_id, active |
| 3 | `publish-capacity` | available |
| 4 | `recall-offers` | eligible_count |
| 5 | `hold-quote` | status, quote_cents |
| 6 | `recall-offers` | eligible_count, excluded_counts |
| 7 | `release-quote` | status |
| 8 | `publish-capacity` | available |
| 9 | `recall-offers` | eligible_count, excluded_counts |
| 10 | `publish-capacity` | available |
| 11 | `publish-territory` | revision |
| 12 | `recall-offers` | eligible_count, excluded_counts |
| 13 | `recall-offers` | eligible_count |
| 14 | `publish-offer` | active |
| 15 | `recall-offers` | eligible_count, excluded_counts |
