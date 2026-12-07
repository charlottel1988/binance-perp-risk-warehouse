# Project 1 业务有效性研究与数据更新复现日志 (`REPRODUCIBILITY_LOG.md`)

- **记录时间**：2026-12-03（UTC）
- **开发分支**：`research/project1-business-effectiveness`（基于冻结提交 `d0bf8c0`，未修改 `main` 与 V1/V2/V3 历史报告）
- **运行环境**：macOS / Python 3.11.8 (`/Users/charlottelee/Desktop/web3/.venv`) / DuckDB / pytest 9.2.0

---

## 1. 真实数据增量入库对比（DuckDB `warehouse.duckdb`）

本次从本地已下载的 Binance Vision 归档（`manifest.csv` 共 `244,025` 个 `ok` 文件）增量入库 **114,795 个新文件**（耗时 `10.5` 分钟），随后全量重建 `gold_v2`（`3.2` 秒）与 `meta.data_coverage_daily`（`43.0` 秒）。

| 指标 / 表 | V3 Final 冻结前 | 本次增量入库后 | 变化 |
|---|---:|---:|---:|
| 已入库文件数 (`meta.etl_file_log`) | 129,230 | **244,025** | **+114,795** |
| `silver.klines_8h` 行数 | 751,984 | **754,331** | +2,347（覆盖至 `2026-11-30 16:00 UTC`） |
| `silver.premium_8h` 行数 | 610,723 | **612,749** | +2,026（覆盖至 `2026-11-30 16:00 UTC`） |
| `silver.funding` 行数 | 812,681 | **851,508** | +38,827（覆盖至 `2026-11-30 23:00 UTC`） |
| `silver.metrics_5m` 行数 | 24,009,063 | **52,401,734** | **+28,392,671（翻倍+）** |
| `metrics_5m` 平均日覆盖率 | 43.31% | **93.91%** | **+50.60 pct** |
| `funding` 平均日覆盖率 | 94.32% | **98.95%** | **+4.63 pct** |
| `gold_v2.perp_panel_8h` 行数 | 569,140 | **571,408** | +2,268（连续 24h 完整标签 `569,998` 行） |
| 合约数（活跃 / 推断下架 / 无成交） | 469 (314/149/6) | **470 (315/149/6)** | +1 活跃合约 |

---

## 2. 一键复现命令清单

所有命令均在本地无外网依赖下实测通过（退出码 `0`）：

```bash
# 1) 增量入库 + Gold V2 + 覆盖率矩阵
cd /Users/charlottelee/Desktop/web3/perp-funding-factors
/Users/charlottelee/Desktop/web3/.venv/bin/python -m src.etl.build_silver load
/Users/charlottelee/Desktop/web3/.venv/bin/python -m src.mart.build_gold_v2
/Users/charlottelee/Desktop/web3/.venv/bin/python -m src.mart.build_coverage_v3

# 2) 业务有效性三大研究模块
/Users/charlottelee/Desktop/web3/.venv/bin/python -m src.research.alpha_research
/Users/charlottelee/Desktop/web3/.venv/bin/python -m src.research.portfolio_optimization
/Users/charlottelee/Desktop/web3/.venv/bin/python -m src.research.risk_policy_backtest

# 3) 在最新数仓上重算 V3 模型验证与仓位驱动回测
/Users/charlottelee/Desktop/web3/.venv/bin/python -m src.analysis.model_validation_v3
/Users/charlottelee/Desktop/web3/.venv/bin/python -m src.analysis.quant_backtest_v3
```

---

## 3. 全仓库自动化测试验收结果（30 / 30 PASSED）

| 测试套件 | Passed | Failed | Skipped | 说明 |
|---|---:|---:|---:|---|
| `perp-funding-factors/tests/`（含新增 `test_research_pipeline.py` 3 项） | **14** | 0 | 0 | 涵盖解析器、原子回滚、时间一致性、无截断回测对账、BH-FDR、事件去重与破产终止 |
| `exchange-kyt-aml/tests/` | **9** | 0 | 0 | 涵盖事件解码、防未来泄露、代币守恒、跨资产隔离、FIFO 与 ASOF 定价 |
| `workbench/test_workbench_smoke.py` | **7** | 0 | 0 | 真实 DuckDB 7 个工作台页面数据查询全通过 |
| **合计** | **30** | **0** | **0** | **100% 通过，零跳过** |

---

## 4. 新增研究代码与输出产物清单

- **研究源代码**：
  - `perp-funding-factors/src/research/alpha_research.py`
  - `perp-funding-factors/src/research/portfolio_optimization.py`
  - `perp-funding-factors/src/research/risk_policy_backtest.py`
  - `perp-funding-factors/tests/test_research_pipeline.py`
- **研究报告与图表**：
  - `perp-funding-factors/reports/FACTOR_DICTIONARY.md`
  - `perp-funding-factors/reports/ALPHA_RESEARCH_REPORT.md` + `figures/research_01_factor_ic_decay.png`
  - `perp-funding-factors/reports/PORTFOLIO_OPTIMIZATION_REPORT.md` + `figures/research_02_portfolio_optimization.png`
  - `perp-funding-factors/reports/RISK_POLICY_BACKTEST_REPORT.md` + `figures/research_03_risk_policy_backtest.png`
  - `perp-funding-factors/reports/BUSINESS_EFFECTIVENESS_REPORT.md`
  - `perp-funding-factors/reports/REPRODUCIBILITY_LOG.md`
- **随新数据同步刷新的 V3 报告**：
  - `perp-funding-factors/reports/DATA_COVERAGE_REPORT.md`
  - `perp-funding-factors/reports/MODEL_VALIDATION_FINAL.md`
  - `perp-funding-factors/reports/QUANT_BACKTEST_FINAL.md`
