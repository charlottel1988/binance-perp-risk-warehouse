# 量化因子严谨回测报告（V2：移除未来信息筛选 + 全成本与换手拆解）

- 对应源代码：`src/analysis/quant_backtest_v2.py`
- **核心修复**：彻底移除 V1 中 `ABS(fwd_ret_8h) < 0.8` 的未来信息过滤；严格剔除 `2026-11` 资金费过期区间；引入真实单边换手率、Taker 手续费（4 bps）+ 滑点（2 bps）及退市/不可交易强平退出惩罚（1%）。

## 1. 主回测总览（费前 vs 费后诚实对比）

| strategy | n_periods | rank_ic_mean | icir_ann | avg_turnover_8h | gross_8h_bps | cost_8h_bps | net_8h_bps | gross_sharpe | net_sharpe | max_dd_gross | max_dd_net | delist_forced_exits |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| FundingCarry_8hRebal | 4198 | 0.0197 | 3.8700 | 0.3517 | 4.2600 | 4.2200 | 0.0400 | 1.7000 | 0.0100 | -0.5179 | -0.6607 | 24 |
| FundingCarry_24hRebal | 4198 | 0.0197 | 3.8700 | 0.1446 | 1.5400 | 1.7400 | -0.1900 | 0.6600 | -0.0800 | -0.5403 | -0.6043 | 2047 |
| BasisReversion_8hRebal | 4192 | 0.0257 | 5.0400 | 0.6053 | 4.2100 | 7.2600 | -3.0600 | 1.6000 | -1.1600 | -0.3220 | -0.7880 | 23 |
| BasisReversion_24hRebal | 4196 | 0.0257 | 5.0400 | 0.2102 | 3.2700 | 2.5200 | 0.7500 | 1.3000 | 0.3000 | -0.2204 | -0.3806 | 1658 |
| BasisReversion_8h_Winsor80pct_Sens | 4192 | 0.0257 | 5.0400 | 0.6053 | 4.4500 | 7.2600 | -2.8100 | 1.8400 | -1.1600 | -0.3144 | -0.7592 | 23 |

![费前与费后净值对比](figures/v2_02_factor_gross_vs_net_equity.png)

## 2. 分年份稳定性与样本外表现（2023–2026）

| strategy | year | n_periods | gross_cum_ret | net_cum_ret | gross_sharpe | net_sharpe |
| --- | --- | --- | --- | --- | --- | --- |
| FundingCarry_8hRebal | 2023 | 1094 | 0.7284 | 0.1250 | 2.7900 | 0.6800 |
| FundingCarry_8hRebal | 2024 | 1098 | 0.2268 | -0.2205 | 1.1000 | -1.1200 |
| FundingCarry_8hRebal | 2025 | 1095 | 2.7922 | 1.4312 | 3.7800 | 2.5800 |
| FundingCarry_8hRebal | 2026 | 911 | -0.3558 | -0.5868 | -1.7600 | -3.6700 |
| FundingCarry_24hRebal | 2023 | 1094 | 0.2767 | 0.0687 | 1.3800 | 0.4500 |
| FundingCarry_24hRebal | 2024 | 1098 | 0.1177 | -0.0696 | 0.6400 | -0.2500 |
| FundingCarry_24hRebal | 2025 | 1095 | 1.1041 | 0.7410 | 2.4300 | 1.8500 |
| FundingCarry_24hRebal | 2026 | 911 | -0.4381 | -0.5297 | -2.3300 | -3.0800 |
| BasisReversion_8hRebal | 2023 | 1091 | 0.3341 | -0.4272 | 1.3600 | -2.2900 |
| BasisReversion_8hRebal | 2024 | 1098 | 0.3099 | -0.4333 | 1.3200 | -2.4200 |
| BasisReversion_8hRebal | 2025 | 1095 | 1.3385 | 0.1049 | 2.4200 | 0.4500 |
| BasisReversion_8hRebal | 2026 | 908 | 0.2181 | -0.3396 | 0.9600 | -1.5800 |
| BasisReversion_24hRebal | 2023 | 1093 | 0.0516 | -0.2141 | 0.3400 | -0.9600 |
| BasisReversion_24hRebal | 2024 | 1098 | 0.4175 | 0.0595 | 1.6900 | 0.3700 |
| BasisReversion_24hRebal | 2025 | 1095 | 0.9200 | 0.4783 | 1.9900 | 1.2700 |
| BasisReversion_24hRebal | 2026 | 910 | 0.1919 | -0.0379 | 0.9000 | -0.0300 |

## 3. 极端收益数据核验与敏感性分析（独立于主回测）

| n_extreme_bars | n_symbols | min_ret | max_ret |
| --- | --- | --- | --- |
| 34.00 | 24.00 | -0.9564 | 4.5118 |

## 4. 业务结论与诚实声明
- 费前看，`Funding Carry` 与 `Basis Reversion` 确实存在显著正向 Rank IC 与费前毛收益，说明永续合约拥挤度反转与资金费套利具有真实经济学基础。
- **但计入 6 bps 单边（手续费 + 滑点）与 8h 高频换手后，简单等权 Taker 调仓策略的费后净 Sharpe 显著下降甚至转负**；降低调仓频率至 24h 可大幅压低换手与交易成本，但要实现实盘正净收益，仍需 Maker 挂单执行、换手惩罚优化与更精细的流动性过滤——本报告**绝不宣称未经验证的策略实盘盈利**。
