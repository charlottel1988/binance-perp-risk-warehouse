# 风控规则引擎、机器学习模型与因子回测配置 (`MODEL_CONFIG.md`)

所有配置与参数均严格对应 `src/mart/build_gold.py` 和 `src/analysis/market_risk_report.py` 中的实际实现。

## 1. 目标标签定义（Tail-Risk Event）
- **标签名**：`fwd_tail_risk_24h`（二分类 `0/1`）
- **定义**：未来 24 小时（下 3 根 8h K 线）满足以下任一条件即为正样本：
  - `|fwd_ret_24h| >= 15%`
  - `fwd_max_drawdown_24h <= -15%`（多头强平/闪崩尾部风险）
  - `fwd_max_runup_24h >= 20%`（空头逼空/轧空尾部风险）
- **测试集正样本基准率**：`5.35%`（典型不平衡风控分类任务，因此核心指标为 **PR-AUC** 与 **Precision@Top1% / Top5%**，而非单纯 Accuracy）。

## 2. 可解释风控规则引擎（Baseline，`gold.risk_alerts_8h`）

| 规则 Flag | 触发条件 | 权重分 |
|---|---|---|
| `flag_extreme_funding` | `|funding_8h_sum| >= 0.001` OR (`|funding_zscore_30d| >= 3.0` AND `|funding_8h_sum| >= 0.0004`) OR `funding_regime_shifted` | +28 |
| `flag_basis_depeg` | `|prem_close| >= 0.005` OR (`|basis_zscore_30d| >= 3.5` AND `|prem_close| >= 0.002`) | +25 |
| `flag_leverage_squeeze` | `oi_change_8h >= 0.15` AND (`oi_to_vol_ratio >= 2.5` OR `|ln(top_pos_ls_close)| >= 0.5`) | +22 |
| `flag_extreme_vol` | `rv_7d_ann >= 1.50` | +20 |
| `flag_liquidity_dryup` | `vol_ratio_7d_30d <= 0.25` AND `quote_vol_7d_avg < 1,000,000` | +15 |
| 连续偏离加分 | `MIN(10.0, |funding_zscore_30d| * 2.0)` | 0–10 |

- **总分封顶**：`risk_score = MIN(100.0, sum)`
- **风险分级**：`CRITICAL (>= 60)`、`HIGH (35–59)`、`MEDIUM (20–34)`、`NORMAL (< 20)`。

## 3. 样本外（Out-of-Time）机器学习模型配置
- **算法**：`sklearn.ensemble.HistGradientBoostingClassifier`（原生支持高频特征缺失值，无需人工插补引入偏差）
- **超参数**：
  - `max_iter = 150`
  - `max_depth = 5`
  - `learning_rate = 0.05`
  - `min_samples_leaf = 200`（防止小币种过拟合）
  - `random_state = 42`
- **切分方式（严禁随机 K-Fold）**：
  - 训练集：`open_time < 2025-01-01 00:00:00 UTC`（实际 `215,197` 行）
  - 测试集：`open_time >= 2025-01-01 00:00:00 UTC`（实际 `351,836` 行）
- **输入特征列表（13 个纯向后特征）**：
  `funding_8h_sum`, `funding_zscore_30d`, `funding_regime_shifted`, `prem_close`, `basis_zscore_30d`, `rv_7d_ann`, `bar_range_8h`, `oi_change_8h`, `oi_to_vol_ratio`, `smart_money_divergence`, `vol_ratio_7d_30d`, `cross_sec_vol_rank`, `taker_buy_ratio`
- **评估指标**：ROC-AUC、PR-AUC（Average Precision）、Precision@Top1%、Precision@Top5%、PR 曲线。

## 4. 截面因子验证配置（`eval_factors`）
- **标的过滤**：每期截面流动性排名前 50%（`cross_sec_vol_rank >= 0.5`）且剔除极端异常收益（`|fwd_ret_8h| < 0.8`）。
- **收益口径**：`net_long_ret = fwd_ret_8h - COALESCE(fwd_funding_8h, 0)`（已计入下期资金费收支）。
- **因子**：
  - `Funding Carry`: `-funding_8h_sum`
  - `Basis Reversion`: `-prem_close`
- **评价方式**：逐期 Spearman Rank IC（每期至少 15 个标的）、年化 ICIR（`sqrt(3 * 365)`）、Top 20% 做多 / Bottom 20% 做空等权组合毛收益（bps/8h）与年化毛 Sharpe。
