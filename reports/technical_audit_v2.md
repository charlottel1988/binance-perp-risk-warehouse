# Phase 1 技术审计报告（V1 vs V2 全面复盘）

- 分支：`feature/project1-business-v2`（基准提交：`5e3500b`，V1 原始代码与 `gold.*` 表/`reports/market_risk_report.md` 均完整保留）
- 对应源代码：
  - `src/ingest/binance_vision.py`
  - `src/etl/build_silver.py`
  - `src/mart/build_gold_v2.py`
  - `src/analysis/model_validation_v2.py`
  - `src/analysis/quant_backtest_v2.py`
  - `tests/test_pipeline.py`

## Phase 1 六大核心修复对照表

| 审计项 | V1 缺陷（基准 `5e3500b`） | V2 修复实现 | 实证影响与验证结果 |
|---|---|---|---|
| **1. 时间序列正确性** | 先 `WHERE is_tradable` 再用 `LEAD(close, 3)` 和 `ROWS BETWEEN 89 PRECEDING`，遇停牌/缺口会跨越大段自然时间 | `gold_v2.perp_panel_8h` 改用精确时间戳自连接（`+8h/+16h/+24h`）与 `RANGE BETWEEN INTERVAL 7 DAY / 30 DAY PRECEDING`；新增 `window_start/end`、`decision_time`、`label_end_time`、`is_label_complete` | 精准拦截 **1,428** 条不连续/跨缺口标签；`pytest` 断言时间一致性错误为 0 |
| **2. 模型严格验证** | 切分点未 Purge 导致 24h 前向标签跨边界重叠；缺少简单波动率/逻辑回归基线、校准与日告警预算评估 | `model_validation_v2.py` 实现 32h Purged OOT + 3-Fold Expanding Walk-Forward + 4 模型对比 + Brier/ECE 校准 + Per-8h 预算评估 + Permutation Importance | 清除 **240** 条跨切分重叠样本；GBDT Purged OOT PR-AUC 为 `0.2796`（V1 为 `0.2934`），Top-1/8h 预算（3 条/天）Precision 达 **57.20%**（Lift 10.95x）；LogisticRegression 校准极佳（ECE `0.0052`） |
| **3. 合约生命周期与退市研究** | 简单用落后 3 天判退市且无验证状态；退市研究将 `NULL` 标签算作 `0`；对照组混入 BTC/ETH | 新增 `silver.dim_instrument_status_history` 明确标注 `inferred_from_market_termination` 与 `delisting_announcement_time = NULL`；修复 `NULL` 偏差并增加低流动性匹配对照组 | 0–7d 退市前真实尾部风险率由 V1 的 `30.48%` 修正为 **35.53%**（为同等低流动性活跃币 `2.76%` 的 **12.9 倍**） |
| **4. 因子严谨回测** | 主回测含 `ABS(fwd_ret_8h) < 0.8` 未来信息过滤；未扣手续费/滑点/换手率与退市退出成本 | `quant_backtest_v2.py` 彻底移除未来收益筛选，极端收益（34 条）改为独立审计；完整核算换手率、4 bps 手续费 + 2 bps 滑点、退市 1% 强平惩罚与分年份表现 | **诚实暴露实盘摩擦**：`FundingCarry_8h` 费前 Sharpe `1.70` → 费后降至 `0.01`；`BasisReversion_8h` 费前 `1.60` → 费后 `-1.16`；降频至 24h 换仓后 `BasisReversion_24h` 费后 Sharpe 为 `+0.30` |
| **5. 数据质量与风险降级** | 关键特征缺失或资金费过期时直接落入 `NORMAL` | `gold_v2.risk_alerts_8h` 为每条评分提供 `feature_coverage_ratio` 与 `data_quality_status`，缺失/过期/新币强制降级为 `DATA_DEGRADED` 或 `UNKNOWN` | 检出 **42,713** 条 `DATA_DEGRADED`（真实尾部风险 `6.31%`，为 `NORMAL` `2.40%` 的 2.6 倍），其中新币 `INSUFFICIENT_HISTORY` 尾部风险高达 **11.19%** |
| **6. 工程可靠性** | 未区分 429 限流与 404/451；无 `checksum_status`；ETL 入库未包显式事务；解析失败仅打印未持久化 | `binance_vision.py` 新增 `RateLimitError`/`GeoBlockedError`、`checksum_status` 与 `verify_local_file`；`build_silver.py` 新增 `flush_batch_atomic` 显式事务与 `meta.etl_failures` 表 | `pytest` 全部 **8 项**测试通过（含事务失败自动回滚与失败日志持久化验证） |

## 已知限制（诚实披露）
1. **Point-in-Time Universe 覆盖边界**：虽已在 `gold_v2` 中基于历史 7d 成交额计算截面分位，但底层采集清单 `universe.json` 仍受限于「当前活跃 Top 80 + 历史已下架合约」，未覆盖历史上活跃但当前跌出 Top 80 的中尾在交易合约。
2. **数据补采待完成**：`warehouse.duckdb` 当前包含首批 `129,230` 文件（`metrics_5m` 有 `50.2%` 区间待补采，`2026-11` 资金费待通过非受限代理节点执行 `backfill-funding`）。
3. **官方退市公告时间**：公开 S3 历史行情仓库不含公告时间戳，需后续接入交易所公告 API 才能精确区分公告前/后窗口。
