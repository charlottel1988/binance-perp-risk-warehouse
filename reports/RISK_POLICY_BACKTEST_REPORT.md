# Operational Alert Effectiveness & Position-Driven Risk Policy Backtest (`RISK_POLICY_BACKTEST_REPORT.md`)

> **Audit-Hardened Controls (P0-2 & P0-3)**:
> - **Realized Risk Events**: Redefined strictly from realized bar shocks (`|ret_8h| >= 10%` or `bar_range_8h >= 15%`, merged within 24h) → **`5,198`** events (`5,008` with true non-null OI).
> - **Strict Online Budget vs. Fixed Threshold**: Online budget enforces exact `3 / 6 / 10 / 20` alerts/day using ONLY current-bar scores + 24h per-symbol cooldown (zero future-bar Top-K peeking).
> - **Simulated Portfolio Scope**: Part B is a **simulated historical portfolio exercise** (position-driven, gross exposure strictly `<= 100%`, zero future screening, causal 24h halt exit, equity error `$0.0000`) and does **NOT** represent real exchange loss avoidance.

## 1. Strict Online Daily Alert Budget (`10 alerts/day`, Unified 24h Cooldown)

| Model | Actual/Day | Lead Recall (`[-24h,0h)`) | Concurrent Recall | Total Recall | True OI Cov | Vol-Proxy Cov | Reviews/Event |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `SimpleVol` | 10.0 | **`16.58%`** | `21.43%` | `28.36%` | **`19.74%`** | `33.61%` | 4.5 |
| `RuleEngine` | 10.0 | **`14.04%`** | `27.36%` | `36.46%` | **`24.78%`** | `32.57%` | 3.5 |
| `LogisticRegression` | 10.0 | **`11.97%`** | `45.73%` | `50.77%` | **`33.86%`** | `45.95%` | 2.5 |
| `HistGBDT` | 10.0 | **`12.81%`** | `36.49%` | `42.13%` | **`25.68%`** | `41.05%` | 3.1 |
| `Rule_ML_Combined` | 10.0 | **`13.52%`** | `37.55%` | `43.84%` | **`28.80%`** | `41.57%` | 2.9 |

## 2. Fixed-Threshold Benchmark (Calibrated on Purged Train `<= 2025-01-01`, 24h Cooldown)

| Model | Actual/Day | Lead Recall | Total Recall | True OI Cov | Vol-Proxy Cov | Reviews/Event |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `SimpleVol` | 10.0 | `17.03%` | `30.63%` | `20.16%` | `37.23%` | 4.2 |
| `RuleEngine` | 16.4 | `24.11%` | `49.00%` | `31.48%` | `40.84%` | 4.3 |
| `LogisticRegression` | 14.3 | `17.89%` | `80.36%` | `73.76%` | `80.97%` | 2.3 |
| `HistGBDT` | 10.3 | `12.37%` | `48.29%` | `30.64%` | `50.07%` | 2.7 |
| `Rule_ML_Combined` | 17.2 | `25.57%` | `61.62%` | `41.35%` | `53.29%` | 3.6 |

## 3. Position-Driven Simulated Portfolio Backtest (vs. Matched-Exposure Constant Deleveraging)

| Policy | Ann Net Ret | Ann Vol | Net Sharpe | Max DD | 95% Daily CVaR | Worst Day | Avg Exp | Max Exp | Ann Cost |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `No_Risk_Control` | `-42.60%` | `71.65%` | `-0.42` | **`-78.44%`** | **`-8.34%`** | `-18.89%` | `99.9%` | `103.8%` | `2.40%` |
| `Vol_Control` | `-30.02%` | `58.69%` | `-0.32` | **`-69.97%`** | **`-7.08%`** | `-17.89%` | `89.8%` | `100.0%` | `2.11%` |
| `Rule_Control` | `-32.37%` | `59.10%` | `-0.37` | **`-68.32%`** | **`-7.03%`** | `-14.99%` | `88.4%` | `100.0%` | `2.76%` |
| `ML_Control` | `-38.70%` | `56.67%` | `-0.58` | **`-70.32%`** | **`-6.98%`** | `-17.90%` | `89.3%` | `100.0%` | `2.65%` |
| `Combined_Control` | `-36.41%` | `57.14%` | `-0.51` | **`-68.07%`** | **`-7.01%`** | `-16.08%` | `88.8%` | `100.0%` | `2.44%` |
| `Const_Delev_88pct` | `-37.01%` | `63.33%` | `-0.42` | **`-73.66%`** | **`-7.38%`** | `-16.70%` | `88.4%` | `93.5%` | `2.12%` |

![Risk Policy Audit](figures/research_03_risk_policy_backtest.png)
