# Binance Perpetual Futures Data Warehouse & Market Risk Analytics

> **Large-Scale Crypto Derivatives Data Warehouse, Market Risk Modeling & Factor Research** | Built on **52.4M real 5-minute rows** across **470 Binance USDⓈ-M perpetual contracts** (including 149 history-inferred delisted contracts to mitigate survivorship bias, `2023-01` to `2026-11`).
>
> **Audit Branch Note**: See [`AUDIT_FINAL_REPORT.md`](AUDIT_FINAL_REPORT.md) for the complete P0-1..P0-5 audit fixes (strict online 10/day alert budget, realized-shock event timing, position-driven matched-exposure backtest, 21 deduplicated factors with HAC-FDR, causal halt exit, and `SEED=42` raw `.zip` reconciliation).
>
> **Tech Stack**: `Python` · `SQL` · `DuckDB` (Bronze → Silver → Gold) · `pandas` · `PyArrow` · `scikit-learn` · `matplotlib` · `pytest`

[English Summary](#english-summary) · [数据规模与质量治理](#数据规模与质量治理) · [核心风控与研究发现](#核心风控与研究发现) · [可视化图表](#可视化图表) · [目录与复现](#目录与复现)

---

## English Summary

An end-to-end **Crypto Derivatives Data Analytics & Market Risk** project built entirely on real public Binance historical archives (`data.binance.vision`):

- **Medallion Data Warehouse (`DuckDB`)**: Incrementally ingested **244K+ official archive files** with SHA-256 verification and atomic writes into a `Bronze → Silver → Gold` warehouse: **52.4M** 5m open-interest / long-short ratio rows (**93.91%** daily coverage), **851K** funding rows (**98.95%** coverage), **754K** 8h klines (**98.70%** coverage), and **613K** premium index rows across **470 USDT-M contracts** (149 delisted included).
- **Automated Data Quality Governance**: Handled 5 real-world data anomalies (headerless legacy CSVs, 2025 microsecond timestamp migration, funding settlement jitter, out-of-order 5m ticks, and 24.25% zero-volume "zombie" bars) plus **341 dynamic funding-interval switches** (`8h ↔ 4h ↔ 1h`) and explicit `DATA_DEGRADED` flags.
- **Market Risk Prediction (Purged Out-of-Time `2025–2026`)**:
  - `LogisticRegression` (Champion): **PR-AUC 0.2871**, **Top-1% Precision 60.75%** (**11.50× Lift** over 5.28% base rate), calibration error **ECE 0.0067**.
  - `HistGradientBoosting` (Challenger): **ROC-AUC 0.8025**.
  - **Operational Impact (Fixed Alert Budget)**: Compared to a simple volatility baseline, reduced manual review workload per caught risk event by **41%** (`14.3 → 8.4` reviews) while increasing OI-weighted risk coverage by **+60%** (`14.85% → 23.72%`).
- **Delisting Pre-Indicator Study**: Analyzed 149 delisted contracts vs. 314 active contracts — median volume drops **>92%** 8–30 days pre-delisting, while 24h tail-risk rate surges to **30.48%** (vs. 4.01% normal).
- **Cross-Sectional Factor & Portfolio Research**: Tested 24 strict point-in-time factors with BH-FDR correction; applying **Rank Buffer + Inverse-Volatility Weighting + 5% Cap + Rolling BTC Beta Neutrality** improved Walk-Forward OOS net Sharpe (6 bps one-way cost) from **0.75 → 1.45** and cut Max Drawdown from **-30.46% → -17.22%** (`|BTC Beta| = 0.012`).

---

## 数据规模与质量治理

| 数据表 | 日覆盖率 | 真实行数 | 数据治理要点 |
| --- | ---: | ---: | --- |
| `silver.metrics_5m`（OI / 多空比） | **93.91%** | `52,401,734` | 乱序去重、非正脏值检出、OI 样本可得率 `97.4%` |
| `silver.funding`（资金费率） | **98.95%** | `851,508` | 结算毫秒抖动取整、记录 `151` 个合约共 `341` 次 `8h↔4h↔1h` 动态调频 |
| `silver.klines_8h`（8h K线） | **98.70%** | `754,331` | 覆盖 `470` 个合约（含 `149` 个已下架合约），标记零成交「僵尸 K 线」 |
| `silver.premium_8h`（溢价指数） | **97.62%** | `612,749` | 精确自然时间窗口对齐，杜绝未来函数泄露 |

---

## 核心风控与研究发现

### 1. 市场风控预警模型与运营效率提升（[RISK_POLICY_BACKTEST_REPORT.md](reports/RISK_POLICY_BACKTEST_REPORT.md)）
在 `2025–2026` 样本外测试集（`351,374` 条样本、`5,709` 个独立去重风险事件）中，以固定日均告警预算对比：

| 模型 | 去重事件召回率 | 24h 重复告警率 | 每捕获 1 事件需复核次数 | OI 加权风险覆盖率 |
| --- | ---: | ---: | ---: | ---: |
| `SimpleVol`（仅 7d 波动率） | 25.08% | 95.41% | 14.3 次 | 14.85% |
| `RuleEngine`（静态规则） | 39.24% | 83.05% | 11.5 次 | 19.47% |
| **`LogisticRegression`（Champion）** | **41.64%** | **77.46%** | **8.4 次（-41%）** | **23.72%（+60%）** |
| `HistGBDT`（Challenger） | 34.35% | **73.17%** | **7.2 次** | 17.92% |

- 叠加风控减仓规则后，2025–2026 模拟多头组合的日级 95% CVaR 从 `-8.64%` 压降至 **`-7.32%`**（尾部日亏降约 15%），最大回撤缩减 **8.4–10.7 个百分点**。

### 2. 已下架合约退市前兆分析（[MARKET_RISK_CASEBOOK.md](reports/MARKET_RISK_CASEBOOK.md)）
- 对比 `149` 个已下架合约与 `314` 个正常合约：退市前 8–30 天中位成交额萎缩超 **92%**（`$96 万` vs `$1,274 万`）；
- 退市前 0–7 天资金费率飙升 **12 倍**，24h 尾部极端波动率升至 **30.48%**（正常合约 `4.01%`）。

### 3. 24 因子横截面检验与组合风控优化（[BUSINESS_EFFECTIVENESS_REPORT.md](reports/BUSINESS_EFFECTIVENESS_REPORT.md)）
- 全量检验 10 大类 24 个 Point-in-Time 因子（含诚实保留的负向/无效因子归因）；
- 在单边 6 bps 交易成本下，引入 **Rank Buffer 滞回降换手 + 波动率倒数加权 + 5% 单币上限 + 滚动 BTC Beta 中性**，将 Walk-Forward OOS 费后 Sharpe 从 `0.75` 提升至 **`1.45`**，OOS 最大回撤从 `-30.46%` 压缩至 **`-17.22%`**，`|BTC Beta|` 控制在 **`0.012`**。

---

## 可视化图表

### 1. 风控策略告警效率与尾部风险压降
![Risk Policy Backtest](reports/figures/research_03_risk_policy_backtest.png)

### 2. 已下架合约退市前兆特征
![Delisting Pre-Study](reports/figures/03_delisting_pre_study.png)

### 3. 因子组合风控优化（OOS 净值与回撤对比）
![Portfolio Optimization](reports/figures/research_02_portfolio_optimization.png)

---

## 目录与复现

```text
├── src/
│   ├── ingest/          # Binance 官方仓库断点续传与 SHA-256 校验采集器
│   ├── etl/             # Silver 层脏数据清洗与 14 项自动化 DQ 审计
│   ├── mart/            # Gold 层自然时间窗口特征与市场风控规则引擎
│   ├── analysis/        # Purged OOT 模型验证与退市前兆分析
│   ├── backtest/        # 全量无截断仓位驱动回测引擎（$0.0000 对账误差）
│   └── research/        # 24 因子 BH-FDR 检验、组合优化与风控策略运营回测
├── reports/
│   ├── BUSINESS_EFFECTIVENESS_REPORT.md   # 业务有效性综合评估
│   ├── RISK_POLICY_BACKTEST_REPORT.md     # 告警预算与风控策略回测
│   ├── MODEL_VALIDATION_FINAL.md          # Champion-Challenger OOT 验证
│   ├── ALPHA_RESEARCH_REPORT.md           # 24 因子全量检验
│   ├── PORTFOLIO_OPTIMIZATION_REPORT.md   # 成本与组合风控优化
│   ├── MARKET_RISK_CASEBOOK.md            # 15 个真实历史市场风险案例手册
│   └── figures/                           # 9 张高分辨率分析图表
└── tests/               # 脏数据解析、零未来泄露与研究流水线单测
```

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
pytest -v
```
