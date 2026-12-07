# 量化仓位驱动回测最终报告 (`QUANT_BACKTEST_FINAL.md` — V3 Final Patch)

- 对应源代码：`src/analysis/quant_backtest_v3.py`
- **执行与近似假设声明**：
  1. 所有价格与资金费来自真实 Binance 历史数据，但订单、成交与仓位属于回测模拟执行。
  2. **零未来信息信号生成**：候选池筛选仅使用 `decision_time` 已可得的 `pit_vol_rank >= 0.5` 与信号值，彻底移除 `next_open.notna()` 与 `fwd_funding_status` 事前过滤；无法成交的订单显式记录为 `UNFILLED_NO_NEXT_OPEN`。
  3. **资金费用近似说明**：由于缺少每次 1h/4h 结算瞬间的精确标记价格，资金费现金流采用「8h 收盘名义价值 × 8h 聚合资金费」近似估算，并单独记录 `missing_funding_bars`（未将缺失静默混同为已验证零现金流）。
  4. **完整审计流水与权益对账**：全部 4 个策略已解除截断全量落盘至 `backtest_v3.*`，且全部通过 `期末权益 = 期初权益 + 盯市盈亏 + 资金费 - 手续费 - 滑点` 严格对账（误差 `< $0.01`）。

## 1. 完整回测审计事实表行数（无截断）
- `backtest_v3.fact_backtest_orders`：**531,174** 行（4 策略全量，无截断）
- `backtest_v3.fact_backtest_fills`：**531,088** 行（4 策略全量，无截断）
- `backtest_v3.fact_position_snapshots`：**612,868** 行（4 策略全量，无截断）
- `backtest_v3.fact_funding_cashflows`：**612,629** 行（4 策略全量，无截断）
- `backtest_v3.fact_portfolio_nav`：**16,788** 行（4 策略全量，无截断）
- `backtest_v3.fact_exit_events`：**123,545** 行（4 策略全量，无截断）

## 2. 四策略全成本仓位回测总览（费前 vs 费后 + 对账误差）

| strategy | n_periods | avg_turnover_8h | gross_8h_bps | cost_8h_bps | net_8h_bps | gross_sharpe | net_sharpe | max_dd_net | delist_exits | dropped_pool_exits | unfilled_orders | missing_funding_bars | equity_recon_diff_usd |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| FundingCarry_8h_NextOpen | 4197 | 0.3565 | 4.3900 | 4.3200 | 0.0700 | 1.7700 | 0.0300 | -0.6526 | 74 | 1954 | 24 | 50 | 0.0000 |
| FundingCarry_24h_NextOpen | 4197 | 0.1469 | 2.7500 | 1.8000 | 0.9500 | 1.1400 | 0.3900 | -0.5552 | 73 | 1515 | 1 | 50 | 0.0000 |
| BasisReversion_8h_NextOpen | 4197 | 0.6078 | 4.4100 | 7.3400 | -2.9300 | 1.7000 | -1.1300 | -0.7752 | 72 | 1543 | 60 | 71 | 0.0000 |
| BasisReversion_24h_NextOpen | 4197 | 0.2119 | 4.3300 | 2.5900 | 1.7500 | 1.6400 | 0.6600 | -0.2775 | 71 | 1229 | 1 | 68 | 0.0000 |

![仓位驱动回测净值曲线](figures/v3_01_position_backtest.png)

## 3. 分年份净收益与 Sharpe（2023–2026）

| strategy | year | n_periods | gross_cum_ret | net_cum_ret | net_sharpe |
| --- | --- | --- | --- | --- | --- |
| FundingCarry_8h_NextOpen | 2023 | 1094 | 0.7414 | 0.1268 | 0.6900 |
| FundingCarry_8h_NextOpen | 2024 | 1098 | 0.2370 | -0.2201 | -1.1200 |
| FundingCarry_8h_NextOpen | 2025 | 1095 | 2.8164 | 1.4120 | 2.5800 |
| FundingCarry_8h_NextOpen | 2026 | 910 | -0.3335 | -0.5773 | -3.5800 |
| FundingCarry_24h_NextOpen | 2023 | 1094 | 0.4331 | 0.1965 | 1.0300 |
| FundingCarry_24h_NextOpen | 2024 | 1098 | 0.2029 | -0.0037 | 0.0900 |
| FundingCarry_24h_NextOpen | 2025 | 1095 | 1.3407 | 0.9166 | 2.1000 |
| FundingCarry_24h_NextOpen | 2026 | 910 | -0.3129 | -0.4300 | -2.1300 |
| BasisReversion_8h_NextOpen | 2023 | 1094 | 0.3539 | -0.4219 | -2.2400 |
| BasisReversion_8h_NextOpen | 2024 | 1098 | 0.3151 | -0.4354 | -2.4300 |
| BasisReversion_8h_NextOpen | 2025 | 1095 | 1.5278 | 0.1814 | 0.6300 |
| BasisReversion_8h_NextOpen | 2026 | 910 | 0.2121 | -0.3495 | -1.6300 |
| BasisReversion_24h_NextOpen | 2023 | 1094 | 0.2175 | -0.0930 | -0.3100 |
| BasisReversion_24h_NextOpen | 2024 | 1098 | 0.5481 | 0.1506 | 0.7400 |
| BasisReversion_24h_NextOpen | 2025 | 1095 | 1.0329 | 0.5495 | 1.3200 |
| BasisReversion_24h_NextOpen | 2026 | 910 | 0.3684 | 0.0956 | 0.5300 |

