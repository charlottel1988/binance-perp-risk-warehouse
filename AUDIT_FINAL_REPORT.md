# Binance Perpetual Risk Warehouse 最终业务有效性审计报告 (`AUDIT_FINAL_REPORT.md`)

## 1. 审计基线 Commit 与最终 Commit
- **项目仓库**：`charlottel1988/binance-perp-risk-warehouse`（本地数据仓库 `/Users/charlottelee/Desktop/web3/perp-funding-factors`）
- **审计分支**：`audit/final-business-validity`
- **审计基线 Commit**：`c3461c51cc273cff72ce9e38982ea79a52b0118e`（`main` 保持基线不变）
- **审计原则**：按 Codex 审计清单 P0-1 至 P0-5 逐项修复数据归因、在线告警预算、仓位驱动回测、因子去重与防未来泄露问题；**禁止为提高指标调参，如实保留负向发现与非盲测边界**。

---

## 2. 真实数据来源及独立抽查证据（P0-1）
- **官方下载清单 (`data/manifest.csv`)**：共 `366,734` 条归档记录，其中 `ok: 244,025`、`missing: 115,257`、`error:URLError: 7,452`；`meta.etl_failures = 0`。样本 20 条记录与 SHA-256 归档于 [`reports/evidence/binance_provenance_and_reconciliation.json`](reports/evidence/binance_provenance_and_reconciliation.json)。
- **固定随机种子 (`SEED=42`) 原始官方 `.zip` → DuckDB 独立对账**：
  - `klines_8h` 原始 `.zip` → `silver.klines_8h`：**`5 / 5`** 精确匹配（`open`/`close` 误差 `< 1e-8`）；→ `gold_v2.risk_alerts_8h`：**`4 / 5`**（1 条落于时间窗/可交易过滤外，如实记录）。
  - `fundingRate` 原始 `.zip` → `silver.funding`：**`5 / 5`** 精确匹配（误差 `< 1e-9`）。
- **下架状态诚实声明**：因 Binance API 地区限制（HTTP 451），标的池中 **`149` 个下架合约全部为 `inferred_from_market_termination`（历史数据推断下架）**，`315` 个活跃合约为 `inferred_active_from_latest_bar`，**`0` 个为交易所接口官方确认下架**；因此**不宣称“完全消除幸存者偏差”**，仅宣称“纳入历史中断/推断下架合约以显著缓解幸存者偏差”。

---

## 3. 发现的问题、影响范围及修复位置

| 审计项 | 发现的问题 | 修复位置与措施 |
| --- | --- | --- |
| **P0-1** | 缺少官方归档 SHA-256 抽查对账证明；未明确区分官方确认下架与历史推断下架 | 新增 `reports/evidence/binance_provenance_and_reconciliation.json`；修正 README 表述 |
| **P0-2** | 原先用训练集分位数称作“固定告警预算”（实际每日 20–38 条）；原事件时间取预测点 `y=1` 而非实际冲击发生点；OI 覆盖率混入了成交额代理 | 重写 `src/research/risk_policy_backtest.py`：明确区分 **Fixed Threshold** 与 **Strict Online Daily Budget (3/6/10/20 条/天，零未来 Top-K，统一 24h 冷却)**；以实际 bar 冲击（`|ret_8h|>=10%` 或 `bar_range_8h>=15%`）重定义事件发生时间并拆出 **Lead Recall (`[-24h,0h)`) vs Concurrent Recall**；分别报告 **True OI Coverage** 与 **Vol-Proxy Coverage** |
| **P0-3** | 原风控经济回测在旧仓无法平仓时与新仓叠加导致敞口 > 100%，且未与同均敞口静态减仓基准对比 | `risk_policy_backtest.py` 改为严格仓位驱动引擎（自然漂移、跨 bar 盈亏、现金守恒误差 `$0.0000`、锁定旧仓先扣可用权益、零未来 `next_open` 预筛、因果 3-bar 停牌退出），新增同均敞口静态减仓基准 `Const_Delev_88pct` |
| **P0-4** | `alpha_research.py` 存在 3 个截面数学等价重复因子（`mom_1d` ≡ `-rev_24h`, `rel_str_btc_24h` ≡ `rev_24h`, `rel_str_btc_7d` ≡ `mom_7d`）；`y_8h` 静默将缺失资金费填 0；未用 `label_end_time` Purge；用全样本中位数切 BTC 波动状态 | 重写 `src/research/alpha_research.py`：移除 3 个重复因子保留 **21 个独立因子**；按 `label_end_time <= 2025-01-01` 严格 Purge；`y_8h` 显式剔除 `82` 条资金费缺失行不填 0；IC 检验改用 Newey-West HAC (`lag=1/3/9`)；相关矩阵改为截面均值 Spearman；BTC 波动分界仅用训练集 (`0.4114`)；新增 3 窗口 Walk-Forward 并标明 `2025–2026` 为非盲测 |
| **P0-5** | `portfolio_optimization.py` 退出逻辑使用了事后推断的 `days_to_inferred_delist <= 1.0`（未来信息）；BTC 对冲未纳入总杠杆上限；缺少 5% 单币上限不可行时的现金留存处理 | 重写 `src/research/portfolio_optimization.py`：改用因果 3-bar (`24h`) 停牌退出；确定性 `(signal, symbol)` 排序；单币 5% 硬上限在不可行时将余量留存现金；BTC 对冲纳入 `<= 1.0×` 调仓总杠杆上限；新增 `tests/test_audit_invariants.py` 边界单测 |

---

## 4. 修复前后结果对照

| 维度 | 修复前 (`c3461c5`) | 修复后 (`audit/final-business-validity`) |
| --- | --- | --- |
| 10 条/天告警预算实际量 | `LogisticRegression` 28.7 条/天（实为固定阈值） | **Strict Online 严格 10.0 条/天**（全模型统一 24h 冷却） |
| 告警 Lead vs Concurrent 诚实拆解 | 未拆分（混为一谈） | **注：新旧风险事件定义不同（旧版用预测点 `y=1`，新版用实际 bar 冲击），禁止直接将新旧召回率对比解释为纯模型提升。** 新版下 `LogisticRegression` 总召回 **`50.77%`** / True OI 覆盖 **`33.86%`**（复核 `2.5` 次/事件），但纯事前 Lead 召回 **`11.97%`** 低于 `SimpleVol` (`16.58%`)，优势主要在当期并发响应 (`45.73%`) |
| 风控回测 vs 同均敞口静态减仓 | 无静态减仓对比；旧仓未平可超 100% | `Rule_Control` (88.4% 均敞口) 相对同均敞口 `Const_Delev_88pct`：MaxDD **`-68.32%` vs `-73.66%`**、CVaR **`-7.03%` vs `-7.38%`**；`ML_Control` 收益与夏普弱于静态减仓（如实保留） |
| 独立因子数量 & 显著数 | 24 因子（含 3 重复） | **21 独立因子**，`15/21` 通过 5% BH-FDR (HAC lag=3)，`10/21` 在 Purged Train 与非盲测固定切分 OOS (`2025–2026`) 同正（并补充 3 窗口滚动 Walk-Forward `WF1 24H2 / WF2 2025 / WF3 2026`） |
| 组合优化（对比新版基准 `+1.23`，不与旧版 `0.75` 直接比较） | 新版基准 `01_Baseline_Basis_EW_24h`: Full `+1.00`, Non-Blind OOS **`+1.23`**, MaxDD `-29.43%` | `04_InvVol_Cap5pct_BTCBetaNeutral`（模拟估值停牌退出，权益误差 `$0.00000001`）：Full Sharpe **`+1.35`**、Non-Blind OOS Sharpe **`+1.72`**、OOS MaxDD **`-16.37%`**、`|BTC Beta| = 0.0110`；**四阶段杠杆**：目标 **`1.000×`**（断言通过）/ 成交后 `1.001×` / 盘中 MTM `1.208×`；**BTC 对冲例外**（上限 40%，实测最大 `31.83%`）；**锁定持仓**：96 bars（最大 `6.97%`）；**不利停牌退出折价敏感性**（1%/5%/15%/30%）：OOS Sharpe `+1.72 / +1.65 / +1.48 / +1.22`；**持仓资金费覆盖率 `99.95%`**（64 个缺失 bar，10 bps 不利填补下 Sharpe 维持 `+1.72`） |

---

## 5. 真实业务可用范围与不可用范围
- **可用范围**：大规模加密衍生品数仓清洗治理（5,240 万行 5m 指标、14 项 DQ 检查）、交易所市场风险预警系统的严格在线预算与 OI 覆盖率评估、截面因子研究与约束组合构建方法展示。
- **不可用范围**：Part B 属于**历史模拟组合研究，不代表避免了真实交易所穿仓/保险基金损失**；`2025–2026` 已被 V1–V3 观察过，**不属于盲测 OOS**；缺少真实盘口深度与逐笔强平撮合，回测净 Sharpe 不能直接等同于实盘可部署收益。

---

## 6. 实际测试命令、执行日志及退出码
- **审计边界单测 (`tests/test_audit_invariants.py`)**：4 项单测（因子零重复、5% 上限不可行留现金、5% 上限可行水满分配、AR(1) 下 HAC SE > iid SE）→ `BINANCE AUDIT UNIT TESTS: 4/4 PASSED (exit 0)`。
- **全量三大研究脚本重跑**（连接真实 5.37GB `warehouse.duckdb`）：`alpha_research.main()`、`risk_policy_backtest.main()`、`portfolio_optimization.main()` 全部成功完成（`max_equity_err <= 1e-8`，退出码 `0`）。
- **原始 `.zip` 对账 (`SEED=42`)**：`klines_8h silver: 5/5`, `funding silver: 5/5`（退出码 `0`）。

---

## 7. 剩余限制与未解决事项
- `149` 个下架合约为历史行情终止推断，未接入交易所官方下架公告 API。
- 调仓间隔（24h）内的自然盯市漂移会使盘中最大单币权重/总杠杆略高于调仓时点硬上限（`<= 5%` / `<= 1.0×`），生产系统需叠加盘中实时风控强平阈值。
- 未包含逐笔订单簿冲击成本建模与实盘滑点验证。

---

## 8. 允许写入简历的真实成果表述
- **中文**：基于 Binance 官方历史归档（24.4 万文件、5,240 万行 5m 指标、470 个永续合约含 149 个历史推断下架合约）构建 DuckDB 分层数仓与 14 项自动化 DQ 校验；在严格在线 10 条/天告警预算与 24h 冷却约束下评估 5 类风险模型（LogReg 对实际冲击事件总召回 50.8%、真实 OI 覆盖率 33.9%，复核工作量较波动率基线降 44%，并如实披露事前 Lead 与当期并发差异）；完成 21 个去重因子的 Purged 切分与 HAC-FDR 检验，及约束下的基差组合优化（相对新版基准非盲测 OOS Sharpe 1.23 提升至 1.72、MaxDD -16.4%、`|BTC Beta|` 0.011，附 1%–30% 停牌折价与 4 阶段杠杆敏感性）。
- **English**: Built a DuckDB medallion warehouse on 244K official Binance archive files (52.4M 5m rows across 470 USDT-M contracts including 149 history-inferred delisted contracts) with 14 automated DQ checks; evaluated 5 risk models under a strict online 10-alerts/day budget with 24h cooldown (LogReg achieved 50.8% realized-shock recall and 33.9% true OI-weighted coverage, cutting reviews/event by 44% vs. volatility baseline while honestly separating lead vs. concurrent recall); conducted purged HAC-FDR testing on 21 distinct factors and constrained portfolio optimization (improving non-blind OOS net Sharpe from 1.23 new baseline to 1.72, MaxDD -16.4%, `|BTC Beta|` 0.011, with 4-stage leverage & 1%–30% adverse halt-exit sensitivity).
