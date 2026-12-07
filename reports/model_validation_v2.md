# 模型严格验证报告（V2：Purged OOT + Walk-Forward + 校准与预算评估）

- 对应源代码：`src/mart/build_gold_v2.py`、`src/analysis/model_validation_v2.py`
- 统一尾部风险标签口径：`is_label_complete = TRUE`（未来 3 根连续 8h 均可交易）且满足 `|fwd_ret_24h| >= 15% OR fwd_max_drawdown_24h <= -15% OR fwd_max_runup_24h >= 20%`。
- Purged OOT 切分（`2025-01-01 UTC`）：训练集 `213,591` 行（`label_end_time <= 2025-01-01`），测试集 `323,753` 行（剔除了 2026-11 资金费过期区间），**共清除 `240` 条跨切分点标签重叠样本**。
- 测试集真实尾部风险基准率：`5.22%`。

## 1. Purged OOT 主验证对比（4 模型同台）

| model | roc_auc | pr_auc | p_at_top1pct | lift_top1pct | p_at_top5pct | brier | ece |
| --- | --- | --- | --- | --- | --- | --- | --- |
| SimpleVolBaseline | 0.7875 | 0.2386 | 0.5063 | 9.7000 | 0.3044 | — | — |
| RuleEnginePrior | 0.7380 | 0.1777 | 0.3500 | 6.7000 | 0.2398 | — | — |
| LogisticRegression | 0.7894 | 0.2823 | 0.5975 | 11.44 | 0.3355 | 0.0437 | 0.0052 |
| HistGBDT_Purged | 0.7995 | 0.2796 | 0.6012 | 11.51 | 0.3256 | 0.0437 | 0.0102 |

### V1 vs V2 诚实对比
| 版本 | 验证口径 | 规则引擎 ROC/PR-AUC | GBDT ROC/PR-AUC | GBDT Top1% Precision | 主要差异原因 |
|---|---|---|---|---|---|
| V1 (`market_risk_report.md`) | 未 Purge、含 `LEAD(3)` 跨缺口、含 2026-11 过期资金费 | 0.7257 / 0.1775 | 0.8014 / 0.2934 | 61.94% | 含标签重叠与过期区间 |
| **V2 (Purged OOT)** | 32h Purge、精确连续 24h、剔除资金费过期期 | 0.7380 / 0.1777 | 0.7995 / 0.2796 | 60.12% | 严格无泄露、真实可落地口径 |

## 2. 按实际决策时间截面与每日告警预算评估（Risk Ops 真实容量）

全局 Top-K 会把大量告警集中在极端行情的同一天；下表按每个 8h 决策点固定输出 Top-1/2/5 告警（对应日均 3/6/15 条运营工单预算）：

| model | budget_per_8h | alerts_per_day | precision | recall | fpr | lift |
| --- | --- | --- | --- | --- | --- | --- |
| SimpleVolBaseline | 1 | 3.0000 | 0.4833 | 0.0574 | 0.0034 | 9.2600 |
| SimpleVolBaseline | 2 | 6.0000 | 0.4295 | 0.1020 | 0.0075 | 8.2300 |
| SimpleVolBaseline | 5 | 15.00 | 0.3490 | 0.2072 | 0.0213 | 6.6800 |
| RuleEnginePrior | 1 | 3.0000 | 0.3503 | 0.0416 | 0.0042 | 6.7100 |
| RuleEnginePrior | 2 | 6.0000 | 0.3169 | 0.0752 | 0.0089 | 6.0700 |
| RuleEnginePrior | 5 | 15.00 | 0.2633 | 0.1563 | 0.0241 | 5.0400 |
| LogisticRegression | 1 | 3.0000 | 0.5556 | 0.0660 | 0.0029 | 10.64 |
| LogisticRegression | 2 | 6.0000 | 0.4983 | 0.1183 | 0.0066 | 9.5400 |
| LogisticRegression | 5 | 15.00 | 0.3799 | 0.2255 | 0.0203 | 7.2800 |
| HistGBDT_Purged | 1 | 3.0000 | 0.5720 | 0.0679 | 0.0028 | 10.95 |
| HistGBDT_Purged | 2 | 6.0000 | 0.5005 | 0.1188 | 0.0065 | 9.5900 |
| HistGBDT_Purged | 5 | 15.00 | 0.3746 | 0.2224 | 0.0205 | 7.1700 |

## 3. 3-Fold Expanding Walk-Forward 时间稳定性

| fold | n_train | n_test | base_rate | model | roc_auc | pr_auc |
| --- | --- | --- | --- | --- | --- | --- |
| Fold1_2024H2 | 152466 | 61161 | 0.0473 | SimpleVolBaseline | 0.6401 | 0.0945 |
| Fold1_2024H2 | 152466 | 61161 | 0.0473 | RuleEnginePrior | 0.6012 | 0.0849 |
| Fold1_2024H2 | 152466 | 61161 | 0.0473 | LogisticRegression | 0.6924 | 0.1265 |
| Fold1_2024H2 | 152466 | 61161 | 0.0473 | HistGBDT_Purged | 0.7309 | 0.1348 |
| Fold2_2025H1 | 213591 | 68396 | 0.0632 | SimpleVolBaseline | 0.7275 | 0.1949 |
| Fold2_2025H1 | 213591 | 68396 | 0.0632 | RuleEnginePrior | 0.6823 | 0.1537 |
| Fold2_2025H1 | 213591 | 68396 | 0.0632 | LogisticRegression | 0.7386 | 0.2310 |
| Fold2_2025H1 | 213591 | 68396 | 0.0632 | HistGBDT_Purged | 0.7423 | 0.2333 |
| Fold3_2025H2_2026Q3 | 281951 | 255357 | 0.0493 | SimpleVolBaseline | 0.8021 | 0.2524 |
| Fold3_2025H2_2026Q3 | 281951 | 255357 | 0.0493 | RuleEnginePrior | 0.7534 | 0.1859 |
| Fold3_2025H2_2026Q3 | 281951 | 255357 | 0.0493 | LogisticRegression | 0.8135 | 0.3056 |
| Fold3_2025H2_2026Q3 | 281951 | 255357 | 0.0493 | HistGBDT_Purged | 0.8178 | 0.3025 |

![模型校准与Walk-Forward稳定性](figures/v2_01_calibration_and_walkforward.png)

## 4. Permutation Feature Importance（基于 OOT 测试集 PR-AUC 下降量）

| feature | perm_ap_drop_mean | perm_ap_drop_std |
| --- | --- | --- |
| bar_range_8h | 0.1926 | 0.0012 |
| rv_7d_ann | 0.0721 | 0.0021 |
| pit_vol_rank | 0.0252 | 0.0043 |
| funding_8h_sum | 0.0187 | 0.0034 |
| basis_zscore_30d | 0.0084 | 0.0024 |
| prem_close | 0.0053 | 0.0017 |
| oi_to_vol_ratio | 0.0052 | 0.0029 |
| funding_zscore_30d | 0.0042 | 0.0027 |
| vol_ratio_7d_30d | 0.0040 | 0.0017 |
| taker_buy_ratio | 0.0026 | 0.0012 |
| funding_regime_shifted | 0.0011 | 0.0007 |
| smart_money_divergence | 0.0006 | 0.0007 |
| oi_change_8h | 0.0002 | 0.0005 |

## 5. 已知限制与规则泄露核查
- 规则引擎（`RuleEnginePrior`）的 5 项阈值全部基于先验业务常识设定（如单期资金费 >= 10 bps、基差 >= 50 bps、年化波动 >= 150%），未利用测试集做网格调参。
- 本验证排除了 `2026-11` 资金费数据过期窗口；若在线上运行，当资金费源延迟时应自动降级至 `DATA_DEGRADED` 或切换为不含资金费的纯价格/波动率备用模型。
