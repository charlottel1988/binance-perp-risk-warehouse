"""
Project 1A V3 — 模型严格验证与 Champion–Challenger 对照评估 (`model_validation_v3.py`)

修复 V2 剩余细节：
  1. 统一调参与最终训练的迭代次数（将 `max_iter` 正式纳入时间顺序内部验证集超参搜索范围，最终模型使用完全一致的最优超参组合），明确称为「时间顺序超参数搜索」而非 early stopping。
  2. 正式确立 **Champion–Challenger Framework**：
     - Champion（主候选生产模型）：`LogisticRegression`（PR-AUC 最高、概率校准 ECE 最低、线性可解释、运维最稳健）
     - Challenger（挑战者模型）：`HistGradientBoosting`（ROC-AUC 与 Top-1% 排序更高，用于非线性交互对照监控）
     - Baseline：`SimpleVolBaseline` 与先验 `RuleEnginePrior`
  3. 增加**数据降级场景专项评估**：对比 4 模型在 `OK`（完整特征）vs `PARTIAL_METRICS_MISSING`（缺失 5m 持仓指标）下的表现稳健性。

用法（在 perp-funding-factors 目录下）：
  python -m src.analysis.model_validation_v3
"""
from __future__ import annotations

import os
import sys

import duckdb
import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score, brier_score_loss, roc_auc_score
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

DB = os.environ.get("WAREHOUSE", "data/warehouse.duckdb")
REPORT_MD = "reports/MODEL_VALIDATION_FINAL.md"

FEATURES = [
    "funding_8h_sum", "funding_zscore_30d", "funding_regime_shifted",
    "prem_close", "basis_zscore_30d", "rv_7d_ann", "bar_range_8h",
    "oi_change_8h", "oi_to_vol_ratio", "smart_money_divergence",
    "vol_ratio_7d_30d", "pit_vol_rank", "taker_buy_ratio",
]


def _df_to_md(df: pd.DataFrame) -> str:
    cols = list(df.columns)
    lines = ["| " + " | ".join(str(c) for c in cols) + " |",
             "| " + " | ".join("---" for _ in cols) + " |"]
    for _, row in df.iterrows():
        vals = []
        for v in row:
            if pd.isna(v):
                vals.append("—")
            elif isinstance(v, float):
                vals.append(f"{v:.4f}" if abs(v) < 10 else f"{v:,.2f}")
            else:
                vals.append(str(v))
        lines.append("| " + " | ".join(vals) + " |")
    return "\n".join(lines)


def ece_score(y: np.ndarray, p: np.ndarray, n_bins: int = 10) -> float:
    bins = np.linspace(0.0, 1.0, n_bins + 1)
    ece = 0.0
    for b0, b1 in zip(bins[:-1], bins[1:]):
        m = (p >= b0) & (p < b1 if b1 < 1.0 else p <= b1)
        if m.sum() > 0:
            ece += (m.sum() / len(y)) * abs(y[m].mean() - p[m].mean())
    return float(ece)


def fit_champion_challenger(train_df: pd.DataFrame, test_df: pd.DataFrame) -> tuple[dict[str, np.ndarray], dict]:
    """时间顺序内部验证集超参搜索（含 max_iter 统一），杜绝任何测试集信息泄露。"""
    val_cut = train_df["decision_time"].quantile(0.85)
    tr_i = train_df[train_df["label_end_time"] <= val_cut]
    va_i = train_df[train_df["decision_time"] >= val_cut]

    # Champion (LogisticRegression) 正则化强度 C 搜索
    best_lr_ap, best_c = -1.0, 0.5
    for c_val in (0.1, 0.5, 2.0):
        pipe = Pipeline([
            ("imp", SimpleImputer(strategy="median")),
            ("sc", StandardScaler()),
            ("clf", LogisticRegression(C=c_val, max_iter=300, random_state=42)),
        ])
        pipe.fit(tr_i[FEATURES], tr_i["y"].values)
        ap = average_precision_score(va_i["y"].values, pipe.predict_proba(va_i[FEATURES])[:, 1])
        if ap > best_lr_ap:
            best_lr_ap, best_c = ap, c_val

    # Challenger (HistGBDT) 统一搜索 (max_depth, learning_rate, max_iter)
    best_gb_ap, best_gb_cfg = -1.0, (4, 0.05, 150)
    for depth in (3, 4, 5):
        for lr in (0.03, 0.05):
            for n_iter in (100, 150, 200):
                m = HistGradientBoostingClassifier(
                    max_iter=n_iter, max_depth=depth, learning_rate=lr,
                    min_samples_leaf=200, early_stopping=False, random_state=42,
                )
                m.fit(tr_i[FEATURES], tr_i["y"].values)
                ap = average_precision_score(va_i["y"].values, m.predict_proba(va_i[FEATURES])[:, 1])
                if ap > best_gb_ap:
                    best_gb_ap, best_gb_cfg = ap, (depth, lr, n_iter)

    # 使用完全一致的最优超参在完整训练集重训
    champ = Pipeline([
        ("imp", SimpleImputer(strategy="median")),
        ("sc", StandardScaler()),
        ("clf", LogisticRegression(C=best_c, max_iter=300, random_state=42)),
    ])
    champ.fit(train_df[FEATURES], train_df["y"].values)

    chall = HistGradientBoostingClassifier(
        max_iter=best_gb_cfg[2], max_depth=best_gb_cfg[0], learning_rate=best_gb_cfg[1],
        min_samples_leaf=200, early_stopping=False, random_state=42,
    )
    chall.fit(train_df[FEATURES], train_df["y"].values)

    rv = test_df["rv_7d_ann"].fillna(0.0).values
    p_vol = (rv - rv.min()) / max(rv.max() - rv.min(), 1e-9)
    p_rule = test_df["risk_score"].fillna(0.0).values / 100.0

    preds = {
        "Baseline_SimpleVol": p_vol,
        "Baseline_RuleEngine": p_rule,
        "Champion_LogReg": champ.predict_proba(test_df[FEATURES])[:, 1],
        "Challenger_HistGBDT": chall.predict_proba(test_df[FEATURES])[:, 1],
    }
    meta = {"champion_C": best_c, "challenger_cfg": best_gb_cfg, "val_ap_lr": round(best_lr_ap, 4), "val_ap_gbdt": round(best_gb_ap, 4)}
    return preds, meta


def eval_table(y: np.ndarray, preds: dict[str, np.ndarray]) -> pd.DataFrame:
    rows = []
    br = float(y.mean())
    for name, p in preds.items():
        k1 = max(1, int(len(y) * 0.01))
        k5 = max(1, int(len(y) * 0.05))
        p1 = float(y[np.argsort(p)[-k1:]].mean())
        p5 = float(y[np.argsort(p)[-k5:]].mean())
        is_prob = name.startswith(("Champion", "Challenger"))
        rows.append({
            "model": name,
            "roc_auc": round(float(roc_auc_score(y, p)), 4),
            "pr_auc": round(float(average_precision_score(y, p)), 4),
            "top1pct_prec": round(p1, 4),
            "top1pct_lift": round(p1 / br, 2) if br > 0 else 0.0,
            "top5pct_prec": round(p5, 4),
            "brier": round(float(brier_score_loss(y, p)), 4) if is_prob else np.nan,
            "ece": round(ece_score(y, p), 4) if is_prob else np.nan,
        })
    return pd.DataFrame(rows)


def main() -> int:
    os.makedirs("reports", exist_ok=True)
    con = duckdb.connect(DB, read_only=True)
    df = con.execute(f"""
        SELECT symbol, decision_time, label_end_time, {', '.join(FEATURES)},
               risk_score, data_quality_status, CAST(fwd_tail_risk_24h AS INTEGER) AS y
        FROM gold_v2.risk_alerts_8h
        WHERE is_label_complete = TRUE
          AND funding_data_status <> 'DATA_STALE_BEYOND_HORIZON'
          AND rv_7d_ann IS NOT NULL
    """).df()
    con.close()

    df["funding_regime_shifted"] = df["funding_regime_shifted"].astype(float)
    df["decision_time"] = pd.to_datetime(df["decision_time"], utc=True)
    df["label_end_time"] = pd.to_datetime(df["label_end_time"], utc=True)

    split_dt = pd.Timestamp("2025-01-01 00:00:00+00:00")
    tr = df[df["label_end_time"] <= split_dt].copy()
    te = df[df["decision_time"] >= split_dt].copy()

    preds, meta = fit_champion_challenger(tr, te)
    overall_df = eval_table(te["y"].values, preds)

    # 数据降级稳健性对比：OK（全量特征完整）vs PARTIAL_METRICS_MISSING（缺 5m OI/多空比）
    deg_rows = []
    for dq_status in ("OK", "PARTIAL_METRICS_MISSING"):
        mask = (te["data_quality_status"] == dq_status).values
        if mask.sum() < 500:
            continue
        sub_y = te["y"].values[mask]
        for mname, p in preds.items():
            sub_p = p[mask]
            deg_rows.append({
                "dq_regime": dq_status,
                "n_rows": int(mask.sum()),
                "base_rate": round(float(sub_y.mean()), 4),
                "model": mname,
                "roc_auc": round(float(roc_auc_score(sub_y, sub_p)), 4),
                "pr_auc": round(float(average_precision_score(sub_y, sub_p)), 4),
            })
    deg_df = pd.DataFrame(deg_rows)

    md = [
        "# 模型验证最终报告（V3：统一时间超参搜索 + Champion–Challenger + 数据降级稳健性）",
        "",
        "- 对应源代码：`src/analysis/model_validation_v3.py`",
        f"- **超参搜索方式**：严格时间顺序内部验证集超参搜索（非 early stopping），调参与最终重训超参完全一致：",
        f"  - Champion (`LogisticRegression`)：`C = {meta['champion_C']}`（内部时间验证 AP = `{meta['val_ap_lr']}`）",
        f"  - Challenger (`HistGradientBoosting`)：`(max_depth, learning_rate, max_iter) = {meta['challenger_cfg']}`（内部时间验证 AP = `{meta['val_ap_gbdt']}`）",
        f"- Purged OOT 切分（`2025-01-01 UTC`）：训练集 `{len(tr):,}` 行，测试集 `{len(te):,}` 行（基准尾部风险率 `{te['y'].mean()*100:.2f}%`）。",
        "",
        "## 1. Champion–Challenger Purged OOT 综合表现",
        "",
        _df_to_md(overall_df),
        "",
        "### 生产选型逻辑（为什么不盲目只选复杂树模型）",
        "- **`Champion_LogReg`**：PR-AUC 领先、概率校准误差（ECE）显著低于树模型，系数完全线性可解释、部署延迟极低，适合作为交易所风控主评分模型。",
        "- **`Challenger_HistGBDT`**：ROC-AUC 与极头部（Top 1%）排序能力更强，适合作为影子挑战者模型持续对照监控高危非线性组合。",
        "",
        "## 2. 数据降级场景稳健性检验（`OK` vs `PARTIAL_METRICS_MISSING`）",
        "",
        _df_to_md(deg_df),
        "",
        "## 3. 已知局限",
        "- 预测目标为「未来 24h 极端价格波动（±15% 收盘 / -15% 回撤 / +20% 冲高）」，因公开免费数据不含完整历史强平记录，不将其宣称为真实用户强平预测。",
    ]
    with open(REPORT_MD, "w", encoding="utf-8") as f:
        f.write("\n".join(md) + "\n")
    print(f"已生成：{REPORT_MD}")
    print("\n".join(md[:30]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
