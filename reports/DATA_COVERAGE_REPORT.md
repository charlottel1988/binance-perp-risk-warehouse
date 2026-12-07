# 市场数据覆盖率与可获得性审计报告 (`DATA_COVERAGE_REPORT.md`)

- 对应源代码：`src/mart/build_coverage_v3.py`（持久化表：`meta.data_coverage_daily`）
- 说明：仅基于本地已入库真实 Binance 历史数据统计，**不人为填补任何缺失区间**，明确区分正常、部分缺失、采集缺口与月度文件边界过期。

## 1. 四大核心数据集日级覆盖总览（Symbol-Day 粒度）

| dataset | 总 Symbol-Days | 平均日覆盖率 | OK 天数 | PARTIAL 天数 | 缺失/过期天数 |
|---|---|---|---|---|---|
| `funding` | 192,986 | 98.95% | 191,152 | 258 | 1,576 |
| `klines_8h` | 192,986 | 98.70% | 190,133 | 511 | 2,342 |
| `metrics_5m` | 192,986 | 93.91% | 170,714 | 14,926 | 7,346 |
| `premium_8h` | 192,986 | 97.62% | 188,272 | 189 | 4,525 |

## 2. 按数据集与入库状态明细

| dataset | ingestion_status | Symbol-Days | 占比 |
|---|---|---|---|
| `funding` | `OK` | 191,152 | 99.05% |
| `funding` | `NO_SETTLEMENT_OR_MISSING` | 1,576 | 0.82% |
| `funding` | `PARTIAL` | 258 | 0.13% |
| `klines_8h` | `OK` | 190,133 | 98.52% |
| `klines_8h` | `INGEST_GAP_OR_HALTED` | 2,342 | 1.21% |
| `klines_8h` | `PARTIAL` | 511 | 0.26% |
| `metrics_5m` | `OK` | 170,714 | 88.46% |
| `metrics_5m` | `PARTIAL` | 14,926 | 7.73% |
| `metrics_5m` | `INGEST_GAP_PENDING_RETRY` | 7,346 | 3.81% |
| `premium_8h` | `OK` | 188,272 | 97.56% |
| `premium_8h` | `MISSING_OR_GAP` | 4,525 | 2.34% |
| `premium_8h` | `PARTIAL` | 189 | 0.10% |

## 3. 扩展市场数据源可获得性评估（Mark Price / Index Price / Liquidation / Order Book）

| 数据源 | Binance Vision 免费历史可获得性 | 当前项目状态与定位说明 |
|---|---|---|
| `markPriceKlines` / `indexPriceKlines` | 公开按月/按天 zip 可获得（路径同 `klines`） | 本版本已具备 `premiumIndexKlines`（永续相对现货基差）；Mark/Index 单独入库列为可选增量扩展 |
| `aggTrades` / `bookTicker` | 公开按天 zip 可获得，但单日全市场体积达数十 GB | 超过本地笔记本存储与研究性价比，不强行拉取全量逐笔 |
| `Liquidation Events`（公开强平流） | Binance Vision **不提供**历史完整强平归档（仅 WebSocket 实时推送或付费第三方） | **明确不可获得**：本项目尾部风险标签严格定义为「市场极端价格波动与去杠杆风险」，不将其谎称为真实用户强平事件 |

## 4. 样本选择偏差与历史资产池边界声明
- 标的池 `data/universe.json`（481 个合约）由「采集时点成交额前 80 活跃合约 + S3 仓库历史已下架合约」构成，历史上曾经活跃但目前跌出前 80 的中尾活跃合约未包含在内，因此仍存在部分样本选择偏差。
- 官方退市公告时间戳在历史行情仓库中不可直接获得，因此 V3 退市窗口严格采用客观命名（如 `1_Final_0_7d_Before_LastTradableBar`），不再使用未经证实的 `PreAnn`/`PostAnn` 术语。
