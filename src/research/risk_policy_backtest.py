"""
Project 1 — 市场风险运营有效性评估与风控策略经济回测 (`src/research/risk_policy_backtest.py`)

从「交易所风控运营 + 风险策略经济价值」双视角回答核心业务问题：
  Part A — 决策时点风控告警运营对比（5 模型 × 4 固定每日告警预算：3 / 6 / 10 / 20 条/天）：
    - 5 模型：Simple Volatility, Rule Engine, Logistic Regression (Champion),
              HistGBDT (Challenger), Rule + ML Combined
    - 指标：实际每日告警量、Bar Precision / Recall、去重事件级 Recall（同一合约连续 24h 风险归并）、
            中位提前告警小时数（Alert Lead Time）、重复告警率（24h 内同币复警）、
            每捕获 1 个事件需人工复核次数（Review Workload）、OI/流动性加权风险覆盖率。

  Part B — 标准化模拟组合风控策略经济回测（历史模拟研究，绝不宣称避免真实交易所损失）：
    - 基准组合：流动性前 20 大 USDT 永续合约等权多头组合（日度 Next-Open 调仓，单边 6 bps 成本）
    - 风险控制策略：单币种风控评分超过 Train/Val 校准的 90% 分位时将目标敞口降至 50%，
                    超过 95% 分位时降至 25%（完全决策时点执行，零未来信息）
    - 对比 5 方案：No Control / Vol Control / Rule Control / ML Control / Combined Control
    - 指标：年化收益、年化波动、净 Sharpe、最大回撤、95% Expected Shortfall (CVaR)、
            最差单日亏损、平均敞口、机会成本（收益牺牲）、交易成本。

输出：
  - reports/RISK_POLICY_BACKTEST_REPORT.md
  - reports/figures/research_03_risk_policy_backtest.png

用法（在 perp-funding-factors 目录下）：
  python -m src.research.risk_policy_backtest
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
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

DB = os.environ.get("WAREHOUSE", "data/warehouse.duckdb")
REPORT_MD = "reports/RISK_POLICY_BACKTEST_REPORT.md"
FIG_PATH = "reports/figures/research_03_risk_policy_backtest.png"

SPLIT_DT = pd.Timestamp("2025-01-01 00:00:00+00:00")
ONE_WAY_COST = 6.0 / 10000.0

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
            elif isinstance(v, (float, np.floating)):
                vals.append(f"{v:.4f}" if abs(v) < 10 else f"{v:,.2f}")
            else:
                vals.append(str(v))
        lines.append("| " + " | ".join(vals) + " |")
    return "\n".join(lines)


def fit_five_models(tr: pd.DataFrame, te: pd.DataFrame) -> tuple[dict[str, np.ndarray], dict[str, np.ndarray]]:
    """严格在 Purged Train 上拟合 5 个模型，返回 (train_scores, test_scores) 以便阈值仅在 Train 上校准。"""
    val_cut = tr["decision_time"].quantile(0.85)
    tr_i = tr[tr["label_end_time"] <= val_cut]
    va_i = tr[tr["decision_time"] >= val_cut]

    best_c, best_ap = 0.1, -1.0
    for c_val in (0.1, 0.5, 2.0):
        pipe = Pipeline([
            ("imp", SimpleImputer(strategy="median")),
            ("sc", StandardScaler()),
            ("clf", LogisticRegression(C=c_val, max_iter=300, random_state=42)),
        ])
        pipe.fit(tr_i[FEATURES], tr_i["y"].values)
        ap = average_precision_score(va_i["y"].values, pipe.predict_proba(va_i[FEATURES])[:, 1])
        if ap > best_ap:
            best_ap, best_c = ap, c_val

    lr_pipe = Pipeline([
        ("imp", SimpleImputer(strategy="median")),
        ("sc", StandardScaler()),
        ("clf", LogisticRegression(C=best_c, max_iter=300, random_state=42)),
    ])
    lr_pipe.fit(tr[FEATURES], tr["y"].values)

    gbdt = HistGradientBoostingClassifier(
        max_iter=150, max_depth=3, learning_rate=0.05,
        min_samples_leaf=200, early_stopping=False, random_state=42,
    )
    gbdt.fit(tr[FEATURES], tr["y"].values)

    def _scores(frame: pd.DataFrame, rv_min: float, rv_max: float) -> dict[str, np.ndarray]:
        rv = frame["rv_7d_ann"].fillna(0.0).values
        s_vol = np.clip((rv - rv_min) / max(rv_max - rv_min, 1e-9), 0.0, 1.0)
        s_rule = frame["risk_score"].fillna(0.0).values / 100.0
        s_lr = lr_pipe.predict_proba(frame[FEATURES])[:, 1]
        s_gb = gbdt.predict_proba(frame[FEATURES])[:, 1]
        # Rule + ML Combined：将规则分与 Champion LogReg 概率按秩标准化后等权融合
        s_comb = 0.5 * s_rule + 0.5 * s_lr
        return {
            "SimpleVol": s_vol,
            "RuleEngine": s_rule,
            "LogisticRegression": s_lr,
            "HistGBDT": s_gb,
            "Rule_ML_Combined": s_comb,
        }

    rv_min = float(tr["rv_7d_ann"].min())
    rv_max = float(tr["rv_7d_ann"].max())
    return _scores(tr, rv_min, rv_max), _scores(te, rv_min, rv_max)


def assign_dedup_events(te: pd.DataFrame) -> pd.DataFrame:
    """将同一合约相邻 <= 24h 的连续正样本 bar 归并为同一个独立风险事件。"""
    pos = te[te["y"] == 1][["symbol", "decision_time", "risk_weight_usd"]].sort_values(["symbol", "decision_time"]).copy()
    dt_sec = pos["decision_time"].dt.as_unit("s").astype("int64")
    gap_h = dt_sec.groupby(pos["symbol"]).diff().fillna(999999) / 3600.0
    pos["new_ev"] = (gap_h > 24.0).astype(int)
    pos["event_id"] = pos["new_ev"].cumsum()
    ev_tbl = pos.groupby("event_id", as_index=False).agg(
        symbol=("symbol", "first"),
        onset_time=("decision_time", "min"),
        end_time=("decision_time", "max"),
        event_weight_usd=("risk_weight_usd", "max"),
    )
    return ev_tbl


def eval_operational_budgets(
    tr: pd.DataFrame,
    te: pd.DataFrame,
    tr_scores: dict[str, np.ndarray],
    te_scores: dict[str, np.ndarray],
    ev_tbl: pd.DataFrame,
    budgets: tuple[int, ...] = (3, 6, 10, 20),
) -> pd.DataFrame:
    """在 4 档固定每日告警预算（阈值严格由训练集或当期截面 Top-K 确定，零未来泄露）下评估 5 模型。"""
    n_days_te = max(1.0, (te["decision_time"].max() - te["decision_time"].min()).total_seconds() / 86400.0)
    n_days_tr = max(1.0, (tr["decision_time"].max() - tr["decision_time"].min()).total_seconds() / 86400.0)
    total_ev_weight = float(ev_tbl["event_weight_usd"].sum())
    n_events = len(ev_tbl)
    y_te = te["y"].values
    n_pos_bars = int(y_te.sum())

    te_base = te[["symbol", "decision_time", "y"]].copy()
    te_base["ts_h"] = te_base["decision_time"].dt.as_unit("s").astype("int64") / 3600.0

    # 按 symbol 建立事件索引加速事件级匹配
    ev_by_sym = {}
    for sym, g in ev_tbl.groupby("symbol"):
        ev_by_sym[sym] = list(zip(
            g["event_id"].values,
            g["onset_time"].dt.as_unit("s").astype("int64").values / 3600.0,
            g["end_time"].dt.as_unit("s").astype("int64").values / 3600.0,
            g["event_weight_usd"].values,
        ))

    rows = []
    for budget in budgets:
        # 严格在训练集上校准对应每日告警预算的分数阈值（零未来信息）
        target_rate = min(0.99, (budget * n_days_tr) / max(len(tr), 1))
        for mname, sc_te in te_scores.items():
            sc_tr = tr_scores[mname]
            thresh = float(np.quantile(sc_tr, 1.0 - target_rate))
            alerted = sc_te >= thresh
            n_alerts = int(alerted.sum())
            if n_alerts == 0:
                continue

            tp_bars = int((alerted & (y_te == 1)).sum())
            bar_prec = tp_bars / n_alerts
            bar_rec = tp_bars / max(n_pos_bars, 1)

            al_df = te_base.loc[alerted, ["symbol", "ts_h"]].sort_values(["symbol", "ts_h"])
            # 重复告警率：同一合约 24h 内再次告警
            al_gap = al_df.groupby("symbol")["ts_h"].diff()
            dup_rate = float((al_gap <= 24.0).mean()) if len(al_df) > 1 else 0.0

            # 事件级 Recall、Lead Time、OI/流动性加权覆盖率
            captured_ids = set()
            captured_weight = 0.0
            lead_hours = []
            for sym, g_al in al_df.groupby("symbol"):
                evs = ev_by_sym.get(sym)
                if not evs:
                    continue
                al_times = g_al["ts_h"].values
                for eid, onset_h, end_h, ew in evs:
                    # 在事件发生前 48h 至事件结束期间有过告警即视为捕获
                    hits = al_times[(al_times >= onset_h - 48.0) & (al_times <= end_h)]
                    if len(hits) > 0:
                        captured_ids.add(eid)
                        captured_weight += ew
                        # Lead time: onset_h - earliest hit（>=0 表示提前或当期预警）
                        lead_hours.append(max(0.0, float(onset_h - hits[0])))

            ev_recall = len(captured_ids) / max(n_events, 1)
            oi_cov = captured_weight / max(total_ev_weight, 1e-9)
            med_lead = float(np.median(lead_hours)) if lead_hours else 0.0
            reviews_per_ev = n_alerts / max(len(captured_ids), 1)

            rows.append({
                "budget_per_day": budget,
                "model": mname,
                "actual_alerts_day": round(n_alerts / n_days_te, 1),
                "bar_precision": round(bar_prec, 4),
                "bar_recall": round(bar_rec, 4),
                "event_recall": round(ev_recall, 4),
                "median_lead_h": round(med_lead, 1),
                "dup_alert_rate": round(dup_rate, 4),
                "reviews_per_event": round(reviews_per_ev, 1),
                "oi_weighted_cov": round(oi_cov, 4),
            })
    return pd.DataFrame(rows)


def run_risk_policy_economic_backtest(
    tr: pd.DataFrame,
    te: pd.DataFrame,
    tr_scores: dict[str, np.ndarray],
    te_scores: dict[str, np.ndarray],
) -> tuple[pd.DataFrame, dict[str, pd.Series]]:
    """
    标准化模拟组合风控经济回测（历史模拟）：
      - 标的池：每日决策时点 7d 成交额前 20 大 USDT 永续合约等权多头
      - 风控叠加：单币种得分 >= Train 95% 分位 → 该币敞口降至 25%；>= 90% 分位 → 降至 50%
      - 执行价格：严格 next_open 调仓，扣单边 6 bps 成本，按 next_close 盯市
    """
    te_work = te[["symbol", "decision_time", "quote_vol_7d_avg", "next_open", "next_close", "fwd_funding_8h", "fwd_funding_status"]].copy()
    for mname, sc in te_scores.items():
        te_work[f"sc_{mname}"] = sc

    # 仅在训练集上校准 90% 与 95% 阈值
    thresholds = {}
    for mname, sc_tr in tr_scores.items():
        thresholds[mname] = (float(np.quantile(sc_tr, 0.90)), float(np.quantile(sc_tr, 0.95)))

    times = sorted(te_work["decision_time"].unique())
    by_t = {t: g.set_index("symbol") for t, g in te_work.groupby("decision_time")}

    policies = [
        ("No_Risk_Control", None),
        ("Vol_Control", "SimpleVol"),
        ("Rule_Control", "RuleEngine"),
        ("ML_Control", "LogisticRegression"),
        ("Combined_Control", "Rule_ML_Combined"),
    ]

    results = []
    nav_curves = {}
    base_ann_ret = None

    for pname, mkey in policies:
        weights: dict[str, float] = {}
        bar_rets, bar_exp, bar_cost = [], [], []
        ts_list = []

        for idx, t in enumerate(times):
            g = by_t[t]
            is_rebal = (idx % 3 == 0) or (len(weights) == 0)
            target_w = dict(weights)

            if is_rebal:
                top20 = g.dropna(subset=["quote_vol_7d_avg"]).nlargest(20, "quote_vol_7d_avg")
                target_w = {}
                if len(top20) > 0:
                    base_w = 1.0 / len(top20)
                    for sym, r in top20.iterrows():
                        mult = 1.0
                        if mkey is not None:
                            q90, q95 = thresholds[mkey]
                            val = float(r[f"sc_{mkey}"])
                            if val >= q95:
                                mult = 0.25
                            elif val >= q90:
                                mult = 0.50
                        target_w[sym] = base_w * mult

            # 计算调仓换手与成本（严格在 next_open 执行）
            all_syms = set(weights.keys()) | set(target_w.keys())
            turn = 0.0
            new_weights = {}
            for s in all_syms:
                old_w = weights.get(s, 0.0)
                tgt_w = target_w.get(s, 0.0)
                if s in g.index and pd.notna(g.loc[s, "next_open"]) and float(g.loc[s, "next_open"]) > 0:
                    turn += abs(tgt_w - old_w)
                    if tgt_w > 1e-9:
                        new_weights[s] = tgt_w
                elif old_w > 1e-9:
                    new_weights[s] = old_w
            cost = turn * ONE_WAY_COST
            weights = new_weights

            # 计算当期 8h 盯市收益与资金费
            gross_r = 0.0
            for s, w in weights.items():
                if s not in g.index:
                    continue
                row = g.loc[s]
                if pd.notna(row["next_open"]) and pd.notna(row["next_close"]) and float(row["next_open"]) > 0:
                    pr = float(row["next_close"]) / float(row["next_open"]) - 1.0
                    fr = float(row["fwd_funding_8h"]) if (row["fwd_funding_status"] == "OK" and pd.notna(row["fwd_funding_8h"])) else 0.0
                    gross_r += w * (pr - fr)
            net_r = gross_r - cost
            bar_rets.append(net_r)
            bar_exp.append(sum(weights.values()))
            bar_cost.append(cost)
            ts_list.append(t)

        s_ret = pd.Series(bar_rets, index=pd.DatetimeIndex(ts_list))
        eq = (1.0 + s_ret).cumprod()
        nav_curves[pname] = eq

        # 聚合成自然日收益率计算日级 95% Expected Shortfall (CVaR) 与最差单日亏损
        daily_ret = (1.0 + s_ret).resample("1D").prod() - 1.0
        q05 = float(daily_ret.quantile(0.05))
        cvar_95 = float(daily_ret[daily_ret <= q05].mean())
        worst_day = float(daily_ret.min())

        ann = 3.0 * 365.0
        ann_ret = float(eq.iloc[-1] ** (ann / max(len(s_ret), 1)) - 1.0)
        ann_vol = float(s_ret.std() * np.sqrt(ann))
        sharpe = float((s_ret.mean() / max(s_ret.std(), 1e-12)) * np.sqrt(ann))
        mdd = float((eq / eq.cummax() - 1.0).min())
        avg_exp = float(np.mean(bar_exp))
        ann_tx_cost = float(np.mean(bar_cost) * ann)

        if base_ann_ret is None:
            base_ann_ret = ann_ret

        results.append({
            "policy": pname,
            "ann_net_ret": round(ann_ret, 4),
            "ann_vol": round(ann_vol, 4),
            "net_sharpe": round(sharpe, 2),
            "max_dd": round(mdd, 4),
            "cvar_95_daily": round(cvar_95, 4),
            "worst_day_loss": round(worst_day, 4),
            "avg_exposure": round(avg_exp, 4),
            "opp_cost_vs_base": round(base_ann_ret - ann_ret, 4),
            "ann_tx_cost": round(ann_tx_cost, 4),
        })

    return pd.DataFrame(results), nav_curves


def main() -> int:
    os.makedirs("reports/figures", exist_ok=True)
    con = duckdb.connect(DB, read_only=True)
    try:
        df = con.execute(f"""
            SELECT
                r.symbol, r.decision_time, r.label_end_time,
                {', '.join('r.' + c for c in FEATURES)},
                r.risk_score, r.oi_usd_close, r.quote_vol_7d_avg,
                r.fwd_funding_8h, r.fwd_funding_status,
                CAST(r.fwd_tail_risk_24h AS INTEGER) AS y,
                k_next.open  AS next_open,
                k_next.close AS next_close
            FROM gold_v2.risk_alerts_8h r
            LEFT JOIN silver.klines_8h k_next
              ON r.symbol = k_next.symbol
             AND k_next.open_time = r.open_time + INTERVAL 8 HOUR
             AND k_next.is_tradable = TRUE
            WHERE r.is_label_complete = TRUE
              AND r.funding_data_status <> 'DATA_STALE_BEYOND_HORIZON'
              AND r.rv_7d_ann IS NOT NULL
        """).df()
    finally:
        con.close()

    df["funding_regime_shifted"] = df["funding_regime_shifted"].astype(float)
    df["decision_time"] = pd.to_datetime(df["decision_time"], utc=True)
    df["label_end_time"] = pd.to_datetime(df["label_end_time"], utc=True)
    # OI 加权覆盖率权重：优先使用真实 oi_usd_close，若缺失则用 quote_vol_7d_avg 代理并披露比例
    oi_avail_pct = round(100.0 * df["oi_usd_close"].notna().mean(), 1)
    df["risk_weight_usd"] = df["oi_usd_close"].fillna(df["quote_vol_7d_avg"]).fillna(0.0)

    tr = df[df["label_end_time"] <= SPLIT_DT].copy()
    te = df[df["decision_time"] >= SPLIT_DT].copy()

    tr_scores, te_scores = fit_five_models(tr, te)
    ev_tbl = assign_dedup_events(te)

    ops_df = eval_operational_budgets(tr, te, tr_scores, te_scores, ev_tbl, budgets=(3, 6, 10, 20))
    econ_df, nav_curves = run_risk_policy_economic_backtest(tr, te, tr_scores, te_scores)

    # 绘图：左图 10条/天预算下 5 模型事件召回率 vs 精准率；右图风控策略组合净值曲线
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(12.2, 4.6), dpi=150)
    b10 = ops_df[ops_df["budget_per_day"] == 10]
    x = np.arange(len(b10))
    w = 0.25
    ax1.bar(x - w, b10["bar_precision"], width=w, label="Bar Precision")
    ax1.bar(x, b10["event_recall"], width=w, label="Event Recall (Dedup)")
    ax1.bar(x + w, b10["oi_weighted_cov"], width=w, label="OI-Weighted Cov")
    ax1.set_xticks(x)
    ax1.set_xticklabels(b10["model"], rotation=20, fontsize=8)
    ax1.set_title("Operational Risk Metrics @ 10 Alerts/Day Budget (OOS)")
    ax1.legend(fontsize=8)
    ax1.grid(True, axis="y", alpha=0.25)

    for pname, eq in nav_curves.items():
        ax2.plot(eq.index, eq.values, label=pname, lw=1.4)
    ax2.set_title("Risk Policy Overlay on Top-20 Liquid Perp Portfolio (OOS Sim)")
    ax2.set_ylabel("Simulated NAV")
    ax2.legend(fontsize=8)
    ax2.grid(True, alpha=0.25)
    fig.tight_layout()
    fig.savefig(FIG_PATH)
    plt.close(fig)

    md = [
        "# 市场风险运营有效性 & 风控策略经济回测报告 (`RISK_POLICY_BACKTEST_REPORT.md`)",
        "",
        "- 对应源代码：`src/research/risk_policy_backtest.py`",
        f"- **Purged OOT 切分**：训练集 `{len(tr):,}` 行（`<= 2025-01-01`），测试集 `{len(te):,}` 行（`>= 2025-01-01`），去重独立风险事件共 **{len(ev_tbl):,} 个**。",
        f"- **OI 加权口径披露**：样本中真实 `oi_usd_close` 可得率为 **{oi_avail_pct}%**，缺失部分使用 `quote_vol_7d_avg` 代理权重。",
        "- **重要免责边界**：Part B 为「标准化流动性前 20 大永续合约多头模拟组合」上的历史回测模拟，用于衡量风控信号对尾部亏损与敞口调节的相对经济效果，**绝不宣称避免了真实交易所穿仓或保险基金损失**。",
        "",
        "## 1. Part A — 固定每日告警预算下的运营有效性对比（5 模型 × 3 / 6 / 10 / 20 条/天）",
        "",
        _df_to_md(ops_df),
        "",
        "![运营告警对比与风控策略净值](figures/research_03_risk_policy_backtest.png)",
        "",
        "## 2. Part B — 标准化模拟组合风控策略经济回测（OOS 2025–2026，单边 6 bps 成本）",
        "",
        _df_to_md(econ_df),
        "",
    ]
    with open(REPORT_MD, "w", encoding="utf-8") as f:
        f.write("\n".join(md) + "\n")
    print(f"已生成：{REPORT_MD}")
    print("\n--- 10 Alerts/Day Operational Summary ---")
    print(b10.to_string(index=False))
    print("\n--- Economic Policy Backtest Summary ---")
    print(econ_df.to_string(index=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
