# 组合构建与风控优化实验报告 (`PORTFOLIO_OPTIMIZATION_REPORT.md`)

- 对应源代码：`src/research/portfolio_optimization.py`
- **严格防过拟合与诚实披露**：
  1. 多因子组合成分严格仅在 **Train/Val (2023–2024)** 上按 24h Rank IC 与两两相关性 `< 0.60` 贪婪筛选并冻结，**未在 2025–2026 上调参**。
  2. **诚实说明**：2025–2026 数据在 V1–V3 历史报告中曾被查看过，因此属于「预注册 Walk-Forward 样本外验证（Pre-registered Walk-Forward OOS）」，而非绝对未见过的盲测集。
  3. 本次 Train/Val 冻结的多因子成分（等权截面秩合成）：`low_vol_7d, prem_level, liq_rank, rev_24h`。
  4. 回测引擎包含 Tie-Safe 排名、非正权益破产终止检查与严格权益守恒断言（对账误差 `< $0.01`）。

## 1. 七种组合构建方法消融对比（基础单边总成本 = 6 bps：4 bps 手续费 + 2 bps 滑点）

| strategy | full_gross_sharpe | full_net_sharpe | full_max_dd | avg_turn_8h | avg_abs_beta | train_net_sharpe | oos_net_sharpe | oos_max_dd | oos_ann_ret | bankrupted |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 01_Baseline_Basis_EW_24h | 1.4900 | 0.6000 | -0.3046 | 0.2130 | 0.1040 | 0.4100 | 0.7500 | -0.3046 | 0.2420 | False |
| 02_RankBuffer_20_35 | 1.7700 | 0.9800 | -0.2350 | 0.1660 | 0.0970 | 0.6200 | 1.2700 | -0.2350 | 0.4535 | False |
| 03_InvVol_Weighted | 1.6300 | 0.3700 | -0.2544 | 0.2215 | 0.1190 | 0.1900 | 0.5100 | -0.2544 | 0.1060 | False |
| 04_Liquidity_Weighted | 1.7600 | 0.9900 | -0.3608 | 0.2219 | 0.1290 | 0.7900 | 1.1600 | -0.3608 | 0.5295 | False |
| 05_InvVol_PosCap_5pct | 1.7200 | 0.6500 | -0.3190 | 0.2187 | 0.1090 | 0.8000 | 0.5200 | -0.2808 | 0.1163 | False |
| 06_InvVol_Cap_BTCBetaNeutral | 2.1600 | 1.0500 | -0.2067 | 0.1831 | 0.0120 | 0.6200 | 1.4500 | -0.1722 | 0.3727 | False |
| 07_MultiFactor_Optimized | 1.1400 | 0.4200 | -0.2799 | 0.1341 | 0.0140 | 0.5800 | 0.2700 | -0.2799 | 0.0378 | False |

![组合构建优化净值对比](figures/research_02_portfolio_optimization.png)

## 2. 交易成本与滑点敏感性检验（单边 2 / 4 / 6 / 10 bps）

| strategy | one_way_cost_bps | full_net_sharpe | oos_net_sharpe | oos_max_dd | oos_ann_ret |
| --- | --- | --- | --- | --- | --- |
| 01_Baseline_Basis_EW_24h | 2.0000 | 1.1900 | 1.2000 | -0.2793 | 0.4800 |
| 01_Baseline_Basis_EW_24h | 4.0000 | 0.8900 | 0.9800 | -0.2907 | 0.3558 |
| 01_Baseline_Basis_EW_24h | 6.0000 | 0.6000 | 0.7500 | -0.3046 | 0.2420 |
| 01_Baseline_Basis_EW_24h | 10.00 | 0.0100 | 0.3100 | -0.3384 | 0.0422 |
| 06_InvVol_Cap_BTCBetaNeutral | 2.0000 | 1.7800 | 2.0700 | -0.1665 | 0.5911 |
| 06_InvVol_Cap_BTCBetaNeutral | 4.0000 | 1.4200 | 1.7600 | -0.1687 | 0.4779 |
| 06_InvVol_Cap_BTCBetaNeutral | 6.0000 | 1.0500 | 1.4500 | -0.1722 | 0.3727 |
| 06_InvVol_Cap_BTCBetaNeutral | 10.00 | 0.3100 | 0.8300 | -0.2321 | 0.1841 |
| 07_MultiFactor_Optimized | 2.0000 | 0.9000 | 0.6900 | -0.2331 | 0.1613 |
| 07_MultiFactor_Optimized | 4.0000 | 0.6600 | 0.4800 | -0.2555 | 0.0978 |
| 07_MultiFactor_Optimized | 6.0000 | 0.4200 | 0.2700 | -0.2799 | 0.0378 |
| 07_MultiFactor_Optimized | 10.00 | -0.0600 | -0.1400 | -0.3434 | -0.0727 |

## 3. Train/Val (2023–2024) 候选因子 24h Rank IC（多因子冻结依据）

| factor | train_ic_24h | train_icir |
| --- | --- | --- |
| low_vol_7d | 0.0956 | 6.7300 |
| bar_range_rev | 0.0880 | 6.5000 |
| prem_level | 0.0228 | 2.6100 |
| liq_rank | 0.0155 | 1.7000 |
| funding_level | 0.0148 | 1.6400 |
| rev_24h | 0.0120 | 1.0900 |
| rel_str_btc_24h | 0.0120 | 1.0900 |
| prem_z30 | 0.0086 | 0.9900 |
| rev_8h | 0.0067 | 0.6200 |
| taker_imbalance | 0.0008 | 0.0900 |
| oi_chg_8h | -0.0049 | -0.5100 |
| funding_z30 | -0.0135 | -1.5400 |
| mom_30d | -0.0290 | -2.3900 |
| mom_7d | -0.0443 | -3.8800 |

