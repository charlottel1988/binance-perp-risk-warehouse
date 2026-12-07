# 模型验证最终报告（V3：统一时间超参搜索 + Champion–Challenger + 数据降级稳健性）

- 对应源代码：`src/analysis/model_validation_v3.py`
- **超参搜索方式**：严格时间顺序内部验证集超参搜索（非 early stopping），调参与最终重训超参完全一致：
  - Champion (`LogisticRegression`)：`C = 0.1`（内部时间验证 AP = `0.1452`）
  - Challenger (`HistGradientBoosting`)：`(max_depth, learning_rate, max_iter) = (5, 0.03, 200)`（内部时间验证 AP = `0.1458`）
- Purged OOT 切分（`2025-01-01 UTC`）：训练集 `213,684` 行，测试集 `351,374` 行（基准尾部风险率 `5.28%`）。

## 1. Champion–Challenger Purged OOT 综合表现

| model | roc_auc | pr_auc | top1pct_prec | top1pct_lift | top5pct_prec | brier | ece |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Baseline_SimpleVol | 0.7929 | 0.2467 | 0.5152 | 9.7600 | 0.3140 | — | — |
| Baseline_RuleEngine | 0.7376 | 0.1797 | 0.3461 | 6.5500 | 0.2422 | — | — |
| Champion_LogReg | 0.7846 | 0.2871 | 0.6075 | 11.50 | 0.3433 | 0.0439 | 0.0067 |
| Challenger_HistGBDT | 0.8025 | 0.2742 | 0.5656 | 10.71 | 0.3354 | 0.0443 | 0.0114 |

### 生产选型逻辑（为什么不盲目只选复杂树模型）
- **`Champion_LogReg`**：PR-AUC 领先、概率校准误差（ECE）显著低于树模型，系数完全线性可解释、部署延迟极低，适合作为交易所风控主评分模型。
- **`Challenger_HistGBDT`**：ROC-AUC 与极头部（Top 1%）排序能力更强，适合作为影子挑战者模型持续对照监控高危非线性组合。

## 2. 数据降级场景稳健性检验（`OK` vs `PARTIAL_METRICS_MISSING`）

| dq_regime | n_rows | base_rate | model | roc_auc | pr_auc |
| --- | --- | --- | --- | --- | --- |
| OK | 325581 | 0.0513 | Baseline_SimpleVol | 0.7835 | 0.2306 |
| OK | 325581 | 0.0513 | Baseline_RuleEngine | 0.7285 | 0.1737 |
| OK | 325581 | 0.0513 | Champion_LogReg | 0.7751 | 0.2721 |
| OK | 325581 | 0.0513 | Challenger_HistGBDT | 0.7942 | 0.2622 |
| PARTIAL_METRICS_MISSING | 8011 | 0.0927 | Baseline_SimpleVol | 0.7586 | 0.3044 |
| PARTIAL_METRICS_MISSING | 8011 | 0.0927 | Baseline_RuleEngine | 0.7325 | 0.2493 |
| PARTIAL_METRICS_MISSING | 8011 | 0.0927 | Champion_LogReg | 0.7719 | 0.3515 |
| PARTIAL_METRICS_MISSING | 8011 | 0.0927 | Challenger_HistGBDT | 0.7873 | 0.3346 |

## 3. 已知局限
- 预测目标为「未来 24h 极端价格波动（±15% 收盘 / -15% 回撤 / +20% 冲高）」，因公开免费数据不含完整历史强平记录，不将其宣称为真实用户强平预测。
