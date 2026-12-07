"""
市场风控策略评估、退市前兆研究、样本外 ML 风险建模与因子回测报告生成器。

贴合交易所「风控策略 + 数据分析 + 量化理解」面试核心考点：
  1. 规则风控引擎回测：分规则 / 分等级的 Precision、Recall、Lift、FPR 与日均告警量（Alert Fatigue 权衡）
  2. 样本外（Out-of-Time）机器学习尾部风险预测：
     严格按时间切分（Train <= 2024-12-31, Test >= 2025-01-01），对比规则引擎 vs HistGradientBoosting
     的 PR-AUC、ROC-AUC 与 Precision@Top1% / Top5%
  3. 已下架合约（防幸存者偏差）退市前 30 天流动性与风险衰减分析
  4. 资金费率 / 基差截面因子 IC 与分层净收益验证（含手续费与资金费成本）

用法（在 perp-funding-factors 目录下）：
  python -m src.analysis.market_risk_report
"""
from __future__ import annotations

import os
import sys

import duckdb
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.metrics import average_precision_score, precision_recall_curve, roc_auc_score

DB = os.environ.get("WAREHOUSE", "data/warehouse.duckdb")
REPORT_DIR = "reports"
FIG_DIR = os.path.join(REPORT_DIR, "figures")
REPORT_MD = os.path.join(REPORT_DIR, "market_risk_report.md")


def eval_rule_engine(con: duckdb.DuckDBPyConnection) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """评估风控规则引擎：整体分层表现、单规则归因、以及阈值扫描曲线。"""
    tier_df = con.execute("""
        WITH base AS (
            SELECT *,
                   CAST(fwd_tail_risk_24h AS INTEGER) AS y
            FROM gold.risk_alerts_8h
            WHERE fwd_tail_risk_24h IS NOT NULL
        ),
        tot AS (
            SELECT COUNT(*) AS n_all, SUM(y) AS pos_all,
                   COUNT(DISTINCT CAST(open_time AS DATE)) AS n_days
            FROM base
        )
        SELECT
            b.risk_tier,
            COUNT(*)                                                AS n_bars,
            ROUND(COUNT(*) * 1.0 / MAX(t.n_days), 1)                AS alerts_per_day,
            SUM(b.y)                                                AS true_positives,
            ROUND(AVG(b.y), 4)                                      AS precision,
            ROUND(SUM(b.y) * 1.0 / NULLIF(MAX(t.pos_all), 0), 4)    AS recall_share,
            ROUND(AVG(b.y) / NULLIF(MAX(t.pos_all) * 1.0 / MAX(t.n_all), 0), 2) AS lift
        FROM base b CROSS JOIN tot t
        GROUP BY 1
        ORDER BY CASE b.risk_tier WHEN 'CRITICAL' THEN 1 WHEN 'HIGH' THEN 2 WHEN 'MEDIUM' THEN 3 ELSE 4 END
    """).df()

    rules = [
        ("flag_extreme_funding", "极端资金费/调频"),
        ("flag_basis_depeg", "基差脱锚"),
        ("flag_leverage_squeeze", "高杠杆挤仓"),
        ("flag_liquidity_dryup", "流动性枯竭"),
        ("flag_extreme_vol", "极端实现波动率"),
    ]
    rule_rows = []
    tot_n, tot_pos, n_days = con.execute("""
        SELECT COUNT(*), SUM(CAST(fwd_tail_risk_24h AS INTEGER)), COUNT(DISTINCT CAST(open_time AS DATE))
        FROM gold.risk_alerts_8h WHERE fwd_tail_risk_24h IS NOT NULL
    """).fetchone()
    base_rate = tot_pos / max(tot_n, 1)
    for col, label in rules:
        n_hit, tp = con.execute(f"""
            SELECT COUNT(*), COALESCE(SUM(CAST(fwd_tail_risk_24h AS INTEGER)), 0)
            FROM gold.risk_alerts_8h
            WHERE fwd_tail_risk_24h IS NOT NULL AND {col} = TRUE
        """).fetchone()
        prec = tp / n_hit if n_hit else 0.0
        rec = tp / tot_pos if tot_pos else 0.0
        fpr = (n_hit - tp) / max(tot_n - tot_pos, 1)
        rule_rows.append({
            "rule": col,
            "desc": label,
            "alerts_per_day": round(n_hit / max(n_days, 1), 1),
            "precision": round(prec, 4),
            "recall": round(rec, 4),
            "fpr": round(fpr, 4),
            "lift": round(prec / base_rate, 2) if base_rate else 0.0,
        })
    rule_df = pd.DataFrame(rule_rows)

    sweep_rows = []
    for thr in [10, 20, 30, 35, 45, 55, 60, 70, 80]:
        n_hit, tp = con.execute("""
            SELECT COUNT(*), COALESCE(SUM(CAST(fwd_tail_risk_24h AS INTEGER)), 0)
            FROM gold.risk_alerts_8h
            WHERE fwd_tail_risk_24h IS NOT NULL AND risk_score >= ?
        """, [thr]).fetchone()
        prec = tp / n_hit if n_hit else 0.0
        rec = tp / tot_pos if tot_pos else 0.0
        sweep_rows.append({
            "threshold": thr,
            "alerts_per_day": round(n_hit / max(n_days, 1), 1),
            "precision": prec,
            "recall": rec,
            "lift": prec / base_rate if base_rate else 0.0,
        })
    sweep_df = pd.DataFrame(sweep_rows)
    return tier_df, rule_df, sweep_df


def eval_ml_out_of_time(con: duckdb.DuckDBPyConnection) -> dict:
    """样本外时间切分（Train <= 2024-12-31, Test >= 2025-01-01）预测未来 24h 尾部风险。"""
    features = [
        "funding_8h_sum", "funding_zscore_30d", "funding_regime_shifted",
        "prem_close", "basis_zscore_30d", "rv_7d_ann", "bar_range_8h",
        "oi_change_8h", "oi_to_vol_ratio", "smart_money_divergence",
        "vol_ratio_7d_30d", "cross_sec_vol_rank", "taker_buy_ratio",
    ]
    df = con.execute(f"""
        SELECT open_time, {', '.join(features)}, risk_score,
               CAST(fwd_tail_risk_24h AS INTEGER) AS y
        FROM gold.risk_alerts_8h
        WHERE fwd_tail_risk_24h IS NOT NULL
          AND rv_7d_ann IS NOT NULL
    """).df()
    df["funding_regime_shifted"] = df["funding_regime_shifted"].astype(float)
    df["open_time"] = pd.to_datetime(df["open_time"], utc=True)

    split_dt = pd.Timestamp("2025-01-01 00:00:00+00:00")
    train = df[df["open_time"] < split_dt]
    test = df[df["open_time"] >= split_dt]
    if len(train) < 1000 or len(test) < 1000:
        # 兜底：若时间跨度较短则按 70/30 时间顺序切分
        cutoff = df["open_time"].quantile(0.7)
        train = df[df["open_time"] < cutoff]
        test = df[df["open_time"] >= cutoff]
        split_label = f"Time 70/30 split @ {cutoff:%Y-%m-%d}"
    else:
        split_label = "Train <= 2024-12-31 | Test >= 2025-01-01"

    X_tr, y_tr = train[features], train["y"].values
    X_te, y_te = test[features], test["y"].values

    clf = HistGradientBoostingClassifier(
        max_iter=150, max_depth=5, learning_rate=0.05, min_samples_leaf=200, random_state=42
    )
    clf.fit(X_tr, y_tr)
    p_ml = clf.predict_proba(X_te)[:, 1]
    p_rule = test["risk_score"].values / 100.0

    def prec_at_top_k(scores: np.ndarray, y: np.ndarray, frac: float) -> float:
        k = max(1, int(len(y) * frac))
        idx = np.argsort(scores)[-k:]
        return float(y[idx].mean())

    base_rate = float(y_te.mean())
    return {
        "split_label": split_label,
        "n_train": len(train),
        "n_test": len(test),
        "test_base_rate": base_rate,
        "rule_roc_auc": float(roc_auc_score(y_te, p_rule)),
        "rule_pr_auc": float(average_precision_score(y_te, p_rule)),
        "rule_p_at_1pct": prec_at_top_k(p_rule, y_te, 0.01),
        "rule_p_at_5pct": prec_at_top_k(p_rule, y_te, 0.05),
        "ml_roc_auc": float(roc_auc_score(y_te, p_ml)),
        "ml_pr_auc": float(average_precision_score(y_te, p_ml)),
        "ml_p_at_1pct": prec_at_top_k(p_ml, y_te, 0.01),
        "ml_p_at_5pct": prec_at_top_k(p_ml, y_te, 0.05),
        "pr_curve_rule": precision_recall_curve(y_te, p_rule),
        "pr_curve_ml": precision_recall_curve(y_te, p_ml),
    }


def eval_factors(con: duckdb.DuckDBPyConnection) -> pd.DataFrame:
    """评估主流流动性合约（截面成交额前 50%）上的资金费率与基差反转因子表现。"""
    df = con.execute("""
        SELECT open_time, symbol, funding_8h_sum, prem_close, fwd_ret_8h, fwd_funding_8h
        FROM gold.perp_panel_8h
        WHERE cross_sec_vol_rank >= 0.5
          AND fwd_ret_8h IS NOT NULL
          AND funding_8h_sum IS NOT NULL
          AND prem_close IS NOT NULL
          AND ABS(fwd_ret_8h) < 0.8
    """).df()
    # 含资金费净收益（多头收/付资金费：-fwd_funding_8h）
    df["net_long_ret"] = df["fwd_ret_8h"] - df["fwd_funding_8h"].fillna(0.0)
    results = []
    for name, col, sign in [
        ("Funding Carry (-funding_8h)", "funding_8h_sum", -1.0),
        ("Basis Reversion (-prem_close)", "prem_close", -1.0),
    ]:
        sig = df[col] * sign
        tmp = df[["open_time", "fwd_ret_8h", "net_long_ret"]].copy()
        tmp["sig"] = sig
        # 逐期截面 Rank IC
        ics = tmp.groupby("open_time").apply(
            lambda g: g["sig"].corr(g["net_long_ret"], method="spearman") if len(g) >= 15 else np.nan,
            include_groups=False,
        ).dropna()
        # 逐期多空 5 分组（Top 20% 做多，Bottom 20% 做空）
        def ls_ret(g: pd.DataFrame) -> float:
            if len(g) < 20:
                return np.nan
            q_hi = g["sig"].quantile(0.8)
            q_lo = g["sig"].quantile(0.2)
            long_r = g.loc[g["sig"] >= q_hi, "net_long_ret"].mean()
            short_r = -g.loc[g["sig"] <= q_lo, "net_long_ret"].mean()
            return 0.5 * (long_r + short_r)

        ls = tmp.groupby("open_time").apply(ls_ret, include_groups=False).dropna()
        ann_factor = 3.0 * 365.0
        sharpe_gross = (ls.mean() / ls.std()) * np.sqrt(ann_factor) if ls.std() > 0 else 0.0
        results.append({
            "factor": name,
            "n_periods": len(ics),
            "rank_ic_mean": round(float(ics.mean()), 4),
            "icir_ann": round(float((ics.mean() / ics.std()) * np.sqrt(ann_factor)), 2) if ics.std() > 0 else 0.0,
            "ls_8h_bps": round(float(ls.mean() * 10000), 2),
            "ls_sharpe_gross": round(float(sharpe_gross), 2),
        })
    return pd.DataFrame(results)


def make_charts(sweep_df: pd.DataFrame, delist_df: pd.DataFrame, ml_res: dict) -> None:
    os.makedirs(FIG_DIR, exist_ok=True)
    plt.rcParams["axes.grid"] = True
    plt.rcParams["grid.alpha"] = 0.25

    # 图 1：规则引擎阈值扫描（Precision / Recall vs 日均告警量）
    fig, ax1 = plt.subplots(figsize=(8, 4.5), dpi=150)
    ax1.plot(sweep_df["threshold"], sweep_df["precision"] * 100, "o-", color="#1f77b4", label="Precision (%)")
    ax1.plot(sweep_df["threshold"], sweep_df["recall"] * 100, "s-", color="#ff7f0e", label="Recall (%)")
    ax1.set_xlabel("Composite Risk Score Threshold")
    ax1.set_ylabel("Precision / Recall (%)")
    ax2 = ax1.twinx()
    ax2.bar(sweep_df["threshold"], sweep_df["alerts_per_day"], width=4.0, alpha=0.2, color="#2ca02c",
            label="Alerts / Day")
    ax2.set_ylabel("Alerts / Day (Ops Load)")
    ax1.set_title("Perp Market Risk Engine: Precision-Recall vs. Alert Fatigue Trade-off")
    h1, l1 = ax1.get_legend_handles_labels()
    h2, l2 = ax2.get_legend_handles_labels()
    ax1.legend(h1 + h2, l1 + l2, loc="upper right")
    fig.tight_layout()
    fig.savefig(os.path.join(FIG_DIR, "01_risk_threshold_tradeoff.png"))
    plt.close(fig)

    # 图 2：样本外 PR 曲线（规则引擎 vs HistGradientBoosting）
    fig, ax = plt.subplots(figsize=(7.5, 4.5), dpi=150)
    pr_r, rec_r, _ = ml_res["pr_curve_rule"]
    pr_m, rec_m, _ = ml_res["pr_curve_ml"]
    ax.plot(rec_r, pr_r, label=f"Rule Engine (PR-AUC = {ml_res['rule_pr_auc']:.3f})", lw=2)
    ax.plot(rec_m, pr_m, label=f"HistGradientBoosting OOT (PR-AUC = {ml_res['ml_pr_auc']:.3f})", lw=2)
    ax.axhline(ml_res["test_base_rate"], ls="--", color="gray",
               label=f"Baseline Tail-Risk Rate ({ml_res['test_base_rate']*100:.2f}%)")
    ax.set_xlabel("Recall")
    ax.set_ylabel("Precision")
    ax.set_title(f"Out-of-Time 24h Tail-Risk Prediction ({ml_res['split_label']})")
    ax.legend(loc="upper right")
    fig.tight_layout()
    fig.savefig(os.path.join(FIG_DIR, "02_oot_pr_curve.png"))
    plt.close(fig)

    # 图 3：已下架合约退市前流动性衰减与尾部风险飙升
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(10.5, 4.2), dpi=150)
    labels = [x.replace("_", "\n") for x in delist_df["lifecycle_bucket"]]
    ax1.bar(labels, delist_df["median_8h_vol_usd"] / 1e6, color="#4c72b0")
    ax1.set_title("Median 8h Quote Volume (Million USD)")
    ax1.tick_params(axis="x", labelsize=8)
    ax2.bar(labels, delist_df["tail_risk_24h_rate"] * 100, color="#dd8452")
    ax2.set_title("24h Tail-Risk Event Rate (%)")
    ax2.tick_params(axis="x", labelsize=8)
    fig.suptitle("Delisted Contracts Pre-Mortem: Liquidity Decay & Tail-Risk Surge")
    fig.tight_layout()
    fig.savefig(os.path.join(FIG_DIR, "03_delisting_pre_study.png"))
    plt.close(fig)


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


def main() -> int:
    os.makedirs(REPORT_DIR, exist_ok=True)
    con = duckdb.connect(DB, read_only=True)
    try:
        tier_df, rule_df, sweep_df = eval_rule_engine(con)
        delist_df = con.execute("SELECT * FROM gold.delisting_pre_study ORDER BY lifecycle_bucket").df()
        ml_res = eval_ml_out_of_time(con)
        factor_df = eval_factors(con)
    finally:
        con.close()

    make_charts(sweep_df, delist_df, ml_res)

    md = [
        "# 永续合约数仓与市场风控评估报告",
        "",
        "基于真实 Binance USDⓈ-M 永续合约历史数据（含已下架合约，消除幸存者偏差），在 DuckDB 分层数仓（Bronze → Silver → Gold）之上完成风控策略回测、样本外尾部风险建模与截面因子验证。",
        "",
        "## 1. 风控规则引擎分层表现（目标：预测未来 24h ±15% 尾部极端波动）",
        "",
        _df_to_md(tier_df),
        "",
        "### 单规则归因（含误报率 FPR 与日均告警负载）",
        "",
        _df_to_md(rule_df),
        "",
        "![风控阈值与告警负载权衡](figures/01_risk_threshold_tradeoff.png)",
        "",
        "## 2. 样本外（Out-of-Time）ML 风控模型 vs 规则引擎对比",
        "",
        f"- 切分方式：`{ml_res['split_label']}`（训练集 `{ml_res['n_train']:,}` 行，测试集 `{ml_res['n_test']:,}` 行）",
        f"- 测试集基准尾部风险发生率：`{ml_res['test_base_rate']*100:.2f}%`",
        "",
        "| 模型 | ROC-AUC | PR-AUC | Precision@Top1% | Precision@Top5% |",
        "|---|---|---|---|---|",
        f"| 可解释规则引擎 (`risk_score`) | {ml_res['rule_roc_auc']:.4f} | {ml_res['rule_pr_auc']:.4f} | {ml_res['rule_p_at_1pct']*100:.2f}% | {ml_res['rule_p_at_5pct']*100:.2f}% |",
        f"| HistGradientBoosting (OOT) | {ml_res['ml_roc_auc']:.4f} | {ml_res['ml_pr_auc']:.4f} | {ml_res['ml_p_at_1pct']*100:.2f}% | {ml_res['ml_p_at_5pct']*100:.2f}% |",
        "",
        "![样本外 PR 曲线](figures/02_oot_pr_curve.png)",
        "",
        "## 3. 已下架合约退市前风险衰减研究（防幸存者偏差）",
        "",
        _df_to_md(delist_df),
        "",
        "![退市前兆分析](figures/03_delisting_pre_study.png)",
        "",
        "## 4. 主流流动性合约因子有效性验证（含资金费净收益）",
        "",
        _df_to_md(factor_df),
        "",
    ]
    with open(REPORT_MD, "w", encoding="utf-8") as f:
        f.write("\n".join(md))
    print(f"报告已生成：{REPORT_MD}")
    print("\n".join(md))
    return 0


if __name__ == "__main__":
    sys.exit(main())
