# 永续合约数仓与市场风控评估报告

基于真实 Binance USDⓈ-M 永续合约历史数据（含已下架合约，消除幸存者偏差），在 DuckDB 分层数仓（Bronze → Silver → Gold）之上完成风控策略回测、样本外尾部风险建模与截面因子验证。

## 1. 风控规则引擎分层表现（目标：预测未来 24h ±15% 尾部极端波动）

| risk_tier | n_bars | alerts_per_day | true_positives | precision | recall_share | lift |
| --- | --- | --- | --- | --- | --- | --- |
| CRITICAL | 2766 | 1.9000 | 999.00 | 0.3612 | 0.0349 | 7.1800 |
| HIGH | 51749 | 36.20 | 8,729.00 | 0.1687 | 0.3054 | 3.3500 |
| MEDIUM | 184296 | 129.10 | 10,923.00 | 0.0593 | 0.3821 | 1.1800 |
| NORMAL | 329148 | 230.50 | 7,933.00 | 0.0241 | 0.2775 | 0.4800 |

### 单规则归因（含误报率 FPR 与日均告警负载）

| rule | desc | alerts_per_day | precision | recall | fpr | lift |
| --- | --- | --- | --- | --- | --- | --- |
| flag_extreme_funding | 极端资金费/调频 | 146.50 | 0.0824 | 0.6027 | 0.3559 | 1.6400 |
| flag_basis_depeg | 基差脱锚 | 4.2000 | 0.2010 | 0.0421 | 0.0089 | 3.9900 |
| flag_leverage_squeeze | 高杠杆挤仓 | 1.0000 | 0.2153 | 0.0106 | 0.0020 | 4.2800 |
| flag_liquidity_dryup | 流动性枯竭 | 2.8000 | 0.0371 | 0.0052 | 0.0072 | 0.7400 |
| flag_extreme_vol | 极端实现波动率 | 49.00 | 0.1729 | 0.4235 | 0.1074 | 3.4400 |

![风控阈值与告警负载权衡](figures/01_risk_threshold_tradeoff.png)

## 2. 样本外（Out-of-Time）ML 风控模型 vs 规则引擎对比

- 切分方式：`Train <= 2024-12-31 | Test >= 2025-01-01`（训练集 `215,197` 行，测试集 `351,836` 行）
- 测试集基准尾部风险发生率：`5.35%`

| 模型 | ROC-AUC | PR-AUC | Precision@Top1% | Precision@Top5% |
|---|---|---|---|---|
| 可解释规则引擎 (`risk_score`) | 0.7257 | 0.1775 | 34.79% | 25.10% |
| HistGradientBoosting (OOT) | 0.8014 | 0.2934 | 61.94% | 34.46% |

![样本外 PR 曲线](figures/02_oot_pr_curve.png)

## 3. 已下架合约退市前风险衰减研究（防幸存者偏差）

| lifecycle_bucket | n_bars | n_symbols | median_8h_vol_usd | avg_vol_ratio_7d_30d | avg_rv_7d_ann | avg_abs_funding_bps | avg_abs_basis_bps | tail_risk_24h_rate | liquidity_dryup_flag_rate | avg_risk_score |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 0_Active_Control | 323449 | 314 | 12,739,689.61 | 1.0169 | 1.5796 | 1.8272 | 5.0627 | 0.0401 | 0.0036 | 10.80 |
| 1_Delist_0_7d | 3278 | 149 | 2,341,451.40 | 1.5079 | 2.0228 | 21.54 | 44.42 | 0.3048 | 0.0113 | 36.79 |
| 2_Delist_8_14d | 3129 | 149 | 962,183.58 | 1.0343 | 1.1565 | 4.4975 | 6.1813 | 0.0866 | 0.0323 | 26.20 |
| 3_Delist_15_30d | 7152 | 149 | 982,837.70 | 0.9945 | 1.1819 | 3.5359 | 5.9085 | 0.0649 | 0.0358 | 25.77 |
| 4_Delist_30d_plus | 232340 | 149 | 2,627,087.42 | 0.9650 | 1.0762 | 2.5037 | 4.3976 | 0.0597 | 0.0108 | 18.72 |

![退市前兆分析](figures/03_delisting_pre_study.png)

## 4. 主流流动性合约因子有效性验证（含资金费净收益）

| factor | n_periods | rank_ic_mean | icir_ann | ls_8h_bps | ls_sharpe_gross |
| --- | --- | --- | --- | --- | --- |
| Funding Carry (-funding_8h) | 4197 | 0.0205 | 4.0100 | 4.3700 | 2.0000 |
| Basis Reversion (-prem_close) | 4197 | 0.0260 | 5.1000 | 5.2000 | 2.2300 |
