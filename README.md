# Binance Perpetual Futures Data Warehouse & Market Risk Analytics

> **Large-Scale Crypto Derivatives Data Warehouse, Market Risk Modeling & Factor Research** | Built on **52.4M real 5-minute rows** across **470 Binance USDⓈ-M perpetual contracts** (including `149` history-inferred delisted contracts to mitigate survivorship bias; `0` officially confirmed via API due to HTTP 451 fallback, `2023-01` to `2026-11`).
>
> **Tech Stack**: `Python` · `SQL` · `DuckDB` (Bronze → Silver → Gold V2) · `pandas` · `PyArrow` · `scikit-learn` · `matplotlib` · `pytest`

[English Summary](#english-summary) · [数据规模与质量治理](#数据规模与质量治理) · [核心风控与研究发现](#核心风控与研究发现) · [可视化图表](#可视化图表) · [完整复现步骤](#完整复现步骤) · [最终审计报告](AUDIT_FINAL_REPORT.md)

---

## English Summary

An audit-hardened **Crypto Derivatives Data Analytics, Market Risk & Factor Research** repository built on 100% real public Binance historical archives (`data.binance.vision`, `244,025` verified `.zip` files, `SEED=42` raw `.zip` → Silver reconciliation `5/5` klines & `5/5` funding):

- **Medallion Data Warehouse (`DuckDB`)**: `52.4M` 5m OI / long-short ratio rows (**93.91%** daily coverage), `851K` funding rows (**98.95%** coverage, `341` dynamic `8h↔4h↔1h` switches), `754K` 8h klines (**98.70%**), and `613K` premium index rows across `470` contracts (`315` inferred active + `149` history-inferred delisted + `6` filtered).
- **Strict Online Operational Alert Budget (`10 alerts/day`, 24h cooldown, zero future Top-K)** on `5,198` realized bar-shock events (`|ret_8h| >= 10%` or `bar_range_8h >= 15%`, `5,008` with true non-null OI):
  - `LogisticRegression` achieved **`50.77%`** total recall and **`33.86%`** true OI-weighted coverage (`2.5` reviews/event vs. `SimpleVol` `28.36%` recall, `19.74%` true OI coverage, `4.5` reviews/event — cutting reviews/event by `44%`).
  - *Honest Negative Finding*: Separating pre-shock **Lead Recall (`[-24h, 0h)`)** from **Concurrent Recall** shows `SimpleVol` leads on pure pre-shock recall (`16.58%` vs. `LogisticRegression` `11.97%`), whereas ML models excel on concurrent shock detection (`45.73%`). *(Do NOT compare new realized-shock recall against legacy label-based recall as pure model improvement.)*
- **Position-Driven Simulated Portfolio Risk Backtest (vs. Matched-Exposure Constant Deleveraging)**:
  - `Rule_Control` (`88.4%` avg exposure) outperformed the matched-exposure `Const_Delev_88pct` baseline (`88.4%` avg exposure) on Max DD (**`-68.32%` vs `-73.66%`**) and 95% daily CVaR (**`-7.03%` vs `-7.38%`**), whereas `ML_Control` underperformed on return/Sharpe (`-0.58` vs `-0.42`). *Simulated portfolio exercise only — does NOT represent real exchange loss avoidance.*
- **21 Distinct Factors (3 Mathematical Duplicates Removed) & Purged HAC-FDR Testing**:
  - `15 / 21` pass 5% BH-FDR (Newey-West HAC `lag=3`), `10 / 21` positive in both Purged Train (`label_end_time <= 2025-01-01`) and **Non-Blind Fixed OOS (`2025–2026`)**, plus 3-window rolling Walk-Forward (`WF1 2024H2`, `WF2 2025`, `WF3 2026`).
- **Constrained Portfolio Construction (4-Stage Leverage & Sensitivity Audited)**:
  - Comparing strictly against the **new baseline** (`01_Baseline_Basis_EW_24h`: Full Sharpe `+1.00`, Non-Blind OOS Sharpe `+1.23`, OOS Max DD `-29.43%`), `04_InvVol_Cap5pct_BTCBetaNeutral` achieved Full Sharpe **`+1.35`**, Non-Blind OOS Sharpe **`+1.72`**, OOS Max DD **`-16.37%`**, `|BTC Beta| = 0.0110` (equity error `$0.00000001`).
  - **Explicit Risk & Execution Disclosures**: 4-stage leverage (`Target <= 1.000×` asserted, `Post-Exec 1.001×`, `Intra-Period MTM 1.208×`), `BTCUSDT` hedge is an explicit exception to the `5%` cap (capped `<= 40%`, actual max `31.83%`), `96` locked bars (max `6.97%` exposure), `99.95%` held funding coverage (10 bps adverse imputation leaves Sharpe unchanged), and simulated 24h halt-exit haircut sensitivity (`1%→30%` haircut: OOS Sharpe `+1.72 → +1.22`).

---

## 数据规模与质量治理

| 数据表 | 日覆盖率 | 真实行数 | 数据治理要点 |
| --- | ---: | ---: | --- |
| `silver.metrics_5m`（OI / 多空比） | **93.91%** | `52,401,734` | 乱序去重、非正脏值检出、OI 样本可得率 `97.4%` |
| `silver.funding`（资金费率） | **98.95%** | `851,508` | 结算毫秒抖动取整、记录 `151` 个合约共 `341` 次 `8h↔4h↔1h` 动态调频 |
| `silver.klines_8h`（8h K线） | **98.70%** | `754,331` | 覆盖 `470` 个合约（含 `149` 个历史推断下架合约），标记零成交「僵尸 K 线」 |
| `silver.premium_8h`（溢价指数） | **97.62%** | `612,749` | 精确自然时间窗口对齐，杜绝未来函数泄露 |

---

## 核心风控与研究发现

### 1. 严格在线 10 条/天告警预算评估（[RISK_POLICY_BACKTEST_REPORT.md](reports/RISK_POLICY_BACKTEST_REPORT.md)）
基于 `5,198` 个真实 bar 冲击事件（`|ret_8h|>=10%` 或 `bar_range_8h>=15%`，其中 `5,008` 个具备真实非空 OI），全模型统一 24h 冷却与严格在线每日 10 条预算：
- `LogisticRegression` 总召回 **`50.77%`**、真实 OI 风险覆盖 **`33.86%`**、每事件复核 **`2.5` 次**（较 `SimpleVol` `4.5` 次降 `44%`）；但纯事前 Lead 召回（`11.97%`）低于 `SimpleVol`（`16.58%`），优势主要体现在当期并发响应（`45.73%`）。
- 仓位驱动模拟组合对比同均敞口静态减仓基准（`Const_Delev_88pct`）：`Rule_Control` 将 MaxDD 从 `-73.66%` 压至 **`-68.32%`**、95% 日级 CVaR 从 `-7.38%` 压至 **`-7.03%`**；`ML_Control` 在净收益与夏普上弱于静态减仓（如实保留）。

### 2. 21 个去重因子检验与约束组合优化（[ALPHA_RESEARCH_REPORT.md](reports/ALPHA_RESEARCH_REPORT.md) · [PORTFOLIO_OPTIMIZATION_REPORT.md](reports/PORTFOLIO_OPTIMIZATION_REPORT.md)）
- 移除 3 个截面数学等价重复因子后，**`15 / 21`** 个因子通过 5% BH-FDR（Newey-West HAC `lag=3`），**`10 / 21`** 个在 Purged Train（`label_end_time <= 2025-01-01`）与非盲测固定切分 OOS（`2025–2026`）同正，并同步提供 3 窗口滚动 Walk-Forward 检验。
- 严格对比**新版基准** `01_Baseline_Basis_EW_24h`（Full Sharpe `+1.00`, Non-Blind OOS Sharpe `+1.23`, MaxDD `-29.43%`），`04_InvVol_Cap5pct_BTCBetaNeutral` 在因果 24h 停牌模拟估值退出与 `<= 1.0×` 调仓目标杠杆约束下实现 Full Sharpe **`+1.35`**、Non-Blind OOS Sharpe **`+1.72`**、MaxDD **`-16.37%`**；在 `1% / 5% / 15% / 30%` 不利停牌退出折价敏感性下 OOS Sharpe 为 `+1.72 / +1.65 / +1.48 / +1.22`。

---

## 可视化图表

### 1. 严格在线告警预算与仓位驱动风控回测
![Risk Policy Backtest](reports/figures/research_03_risk_policy_backtest.png)

### 2. 21 个独立因子 Purged 切分与截面相关矩阵
![Factor Research](reports/figures/research_01_factor_ic_decay.png)

### 3. 约束组合优化（Non-Blind OOS 2025–2026）
![Portfolio Optimization](reports/figures/research_02_portfolio_optimization.png)

---

## 完整复现步骤（从空环境开始）

```bash
# 1. 创建环境并安装依赖
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# 2. 从 Binance 官方历史归档下载数据（支持断点续传与 SHA-256 校验）
python -m src.ingest.binance_vision download --start 2023-01 --workers 16

# 3. 构建 Silver 清洗层（含 14 项自动 DQ 检查）与 Gold V2 特征/风控层
python -m src.etl.build_silver load
python -m src.mart.build_gold_v2
python -m src.mart.build_coverage_v3

# 4. 运行全部审计后研究脚本（因子研究 / 在线告警预算与风控回测 / 组合优化与敏感性）
MPLBACKEND=Agg python -m src.research.alpha_research
MPLBACKEND=Agg python -m src.research.risk_policy_backtest
MPLBACKEND=Agg python -m src.research.portfolio_optimization

# 5. 运行工程与审计边界单测
pytest -v tests/
```

> 原始 `.zip` 归档 SHA-256 摘要、`SEED=42` 独立抽查对账与完整审计记录见 [`reports/evidence/binance_provenance_and_reconciliation.json`](reports/evidence/binance_provenance_and_reconciliation.json) 与 [`AUDIT_FINAL_REPORT.md`](AUDIT_FINAL_REPORT.md)。
