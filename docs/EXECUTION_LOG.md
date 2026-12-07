# 实际执行记录、测试结果与已知问题 (`EXECUTION_LOG.md`)

本文档所有数字均来自实际本地命令运行日志，未做任何编造或修改。

## 1. 单元测试结果 (`pytest -v`)
```text
platform darwin -- Python 3.11.8, pytest-9.2.0
tests/test_pipeline.py::test_parse_klines_headerless_and_zombie_bar PASSED [ 25%]
tests/test_pipeline.py::test_parse_funding_jitter_rounding_and_dynamic_interval PASSED [ 50%]
tests/test_pipeline.py::test_parse_metrics_dedup_and_sort PASSED         [ 75%]
tests/test_pipeline.py::test_funding_8h_bucket_alignment_no_lookahead PASSED [100%]
4 passed in 0.90s
```

## 2. Silver 层入库与数据质量检查（2026-12-02 06:36 UTC）
- **入库耗时**：12.0 分钟（增量入库首批 `129,230` 个已下载 zip 文件）
- **入库规模**：
  - `silver.klines_8h`：`751,605` 行（2023-01-01 → 2026-11-28），覆盖 **469 个合约**，其中 **149 个已下架/停牌**
  - `silver.premium_8h`：`610,893` 行（2023-01-01 → 2026-11-28）
  - `silver.funding`：`814,397` 行（2023-01-01 → 2026-10-31）
  - `silver.metrics_5m`：`24,009,063` 行（2023-01-01 → 2026-11-28）
- **DQ 核心发现（完整表见 `data/dq_report.md`）**：
  - 零错误：`ohlc_inconsistent = 0`、`non_positive_price = 0`、`misaligned_time = 0`、`taker_gt_total = 0`、`funding.off_grid = 0`
  - 业务脏数据：`zombie_bars = 182,257 (24.249%)`、`funding.while_untradable = 53,864 (6.614%)`、`funding.interval_changes = 341 次（覆盖 151 个合约）`、`metrics_5m.non_positive = 28,991 (0.121%)`（已在 Gold 层 SQL 聚合中做 `> 0` 防御性清洗）。

## 3. Gold 层构建与市场风控评估结果
- **Gold 层构建耗时**：`2.7 秒`（DuckDB）
  - `gold.perp_panel_8h`：`569,348` 行，覆盖 `463` 个可交易合约
  - `gold.risk_alerts_8h`：`569,348` 行（含前向标签有效样本 `567,959` 行）
- **风控规则分层表现（预测未来 24h ±15% 尾部风险）**：
  - `CRITICAL`（1.9 alerts/day）：Precision **36.12%**，Lift **7.18x**
  - `HIGH`（36.2 alerts/day）：Precision **16.87%**，Lift **3.35x**
  - `MEDIUM`（129.1 alerts/day）：Precision **5.93%**，Lift **1.18x**
  - `NORMAL`（230.5 alerts/day）：Precision **2.41%**，Lift **0.48x**
- **样本外 ML 对比（Train <= 2024-12-31 共 215,197 行 | Test >= 2025-01-01 共 351,836 行，基准率 5.35%）**：
  - 规则引擎：ROC-AUC `0.7257`，PR-AUC `0.1775`，Precision@Top1% `34.79%`，Precision@Top5% `25.10%`
  - `HistGradientBoosting`：ROC-AUC **0.8014**，PR-AUC **0.2934**，Precision@Top1% **61.94%**，Precision@Top5% **34.46%**
- **退市前兆对比**：
  - `0_Active_Control`（314 合约）：8h 中位成交额 `12.74M USD`，24h 尾部风险率 `4.01%`
  - `2_Delist_8_14d` / `3_Delist_15_30d`（149 合约）：8h 中位成交额萎缩至 `0.96M–0.98M USD`（下降 >92%）
  - `1_Delist_0_7d`（149 合约）：绝对资金费率飙升至 `21.54 bps`（12x），绝对基差飙升至 `44.42 bps`（9x），24h 尾部风险率暴涨至 **30.48%**（7.6x）
- **主流合约截面因子（4,197 期）**：
  - `Funding Carry`：Rank IC `0.0205`，年化 ICIR `4.01`，多空毛收益 `4.37 bps/8h`，毛 Sharpe `2.00`
  - `Basis Reversion`：Rank IC `0.0260`，年化 ICIR `5.10`，多空毛收益 `5.20 bps/8h`，毛 Sharpe `2.23`

## 4. 已知问题与待改进点（供代码审查与后续优化）
1. **下载补采未完成**：首轮下载结束后 `manifest.csv` 累计 `188,771 ok`、`95,088 missing`、`80,386 error`（其中 `79,966` 为代理断流期间的 `daily/metrics`，涉及 `DOGEUSDT`、`BNBUSDT` 等 185 个合约）；当前 DuckDB 库内为首批入库的 `129,230` 文件，待补采完成后重跑增量 `build_silver load` 即可覆盖 100%。
2. **当月资金费未补齐**：`silver.funding` 覆盖至 `2026-10-31`（因为 Binance Vision 仓库仅提供按月 fundingRate 文件，2026-11 当月需通过 `build_silver backfill-funding` 调用 FAPI 补齐，受限于代理节点 `HTTP 451` 尚未执行）。
3. **因子回测尚未扣除交易手续费与滑点**：当前 `eval_factors` 仅扣除了资金费收支（`net_long_ret`），未计入换手率与 5 bps Taker 手续费，后续优化可加入换手率统计与净费后 Sharpe。
4. **ML 模型可进一步深化**：当前仅训练了单模型 `HistGradientBoostingClassifier` 做 OOT 对比，尚未输出 SHAP / Permutation Importance 特征归因、概率校准（Calibration）及按币种市值分层的稳健性检验。
