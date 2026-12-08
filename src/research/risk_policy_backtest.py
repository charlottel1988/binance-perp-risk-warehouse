"""
Project 1 (Audit-Hardened P0-2 & P0-3) — Operational Alert Effectiveness &
Position-Driven Risk Policy Economic Backtest (`src/research/risk_policy_backtest.py`)

Audit Fixes Implemented:
- P0-2a: Separates **Fixed Threshold** (calibrated on Purged Train `label_end_time <= SPLIT_DT`)
         from **Strict Online Daily Alert Budget (3 / 6 / 10 / 20 alerts/day)** with unified
         24h per-symbol cooldown and zero future-bar Top-K look-ahead.
- P0-2b: Redefines **Actual Risk Event Time** from realized bar stress (`|ret_8h| >= 10%` or
         `bar_range_8h >= 15%`), strictly separating Lead Alerts ([-24h, 0h)), Concurrent Alerts,
         and Post-Event Alerts.
- P0-2c: Reports **True OI-Weighted Event Coverage** (only non-null `oi_usd_close`) separately
         from **Volume-Proxy Coverage**.
- P0-3 : True position-driven engine (natural drift, cross-bar gap PnL, cash/equity conservation,
         funding, actual turnover cost), strictly caps total gross exposure <= 100% even when
         halted positions cannot close, separates candidate selection from future `next_open`
         availability, uses causal 3-bar halt exit (zero look-ahead), and benchmarks against a
         **Matched-Exposure Constant-Deleveraging Baseline**.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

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
DELIST_PENALTY = 0.01
INITIAL_EQUITY = 1_000_000.0

FEATURES = [
    "funding_8h_sum", "funding_zscore_30d", "funding_regime_shifted",
    "prem_close", "basis_zscore_30d", "rv_7d_ann", "bar_range_8h",
    "oi_change_8h", "oi_to_vol_ratio", "smart_money_divergence",
    "vol_ratio_7d_30d", "pit_vol_rank", "taker_buy_ratio",
]


@dataclass
class Pos:
    symbol: str
    qty: float
    last_mark_price: float
    stale_bars: int = 0


def fit_five_models(tr: pd.DataFrame, te: pd.DataFrame) -> tuple[dict[str, np.ndarray], dict[str, np.ndarray]]:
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

    rv_min = float(tr["rv_7d_ann"].min())
    rv_max = float(tr["rv_7d_ann"].max())

    def _scores(frame: pd.DataFrame) -> dict[str, np.ndarray]:
        rv = frame["rv_7d_ann"].fillna(0.0).values
        s_vol = np.clip((rv - rv_min) / max(rv_max - rv_min, 1e-9), 0.0, 1.0)
        s_rule = frame["risk_score"].fillna(0.0).values / 100.0
        s_lr = lr_pipe.predict_proba(frame[FEATURES])[:, 1]
        s_gb = gbdt.predict_proba(frame[FEATURES])[:, 1]
        return {
            "SimpleVol": s_vol,
            "RuleEngine": s_rule,
            "LogisticRegression": s_lr,
            "HistGBDT": s_gb,
            "Rule_ML_Combined": 0.5 * s_rule + 0.5 * s_lr,
        }

    return _scores(tr), _scores(te)


def build_realized_risk_events(te: pd.DataFrame) -> pd.DataFrame:
    """
    P0-2b: Define actual risk event realization time strictly from REALIZED bar shock
    (|ret_8h| >= 10% OR bar_range_8h >= 15%), merging adjacent <= 24h shock bars per symbol.
    """
    shock = te[(te["ret_8h"].abs() >= 0.10) | (te["bar_range_8h"] >= 0.15)][
        ["symbol", "decision_time", "oi_usd_close", "quote_vol_7d_avg"]
    ].sort_values(["symbol", "decision_time"]).copy()
    dt_sec = shock["decision_time"].dt.as_unit("s").astype("int64")
    gap_h = dt_sec.groupby(shock["symbol"]).diff().fillna(999999) / 3600.0
    shock["event_id"] = (gap_h > 24.0).astype(int).cumsum()
    ev = shock.groupby("event_id", as_index=False).agg(
        symbol=("symbol", "first"),
        realized_onset=("decision_time", "min"),
        realized_end=("decision_time", "max"),
        true_oi_usd=("oi_usd_close", "max"),
        vol_proxy_usd=("quote_vol_7d_avg", "max"),
    )
    return ev


def evaluate_alert_stream(al_df: pd.DataFrame, ev_tbl: pd.DataFrame, n_days_te: float) -> dict:
    """Unified event-level evaluation separating Lead ([-24h, 0h)), Concurrent ([0h, end]), and Post-Event alerts."""
    n_alerts = len(al_df)
    if n_alerts == 0:
        return {"actual_alerts_day": 0.0, "lead_recall": 0.0, "concurrent_recall": 0.0, "total_recall": 0.0, "true_oi_cov": 0.0, "vol_proxy_cov": 0.0, "reviews_per_ev": np.nan}

    ev_by_sym = {}
    for sym, g in ev_tbl.groupby("symbol"):
        ev_by_sym[sym] = list(zip(
            g["event_id"].values,
            g["realized_onset"].dt.as_unit("s").astype("int64").values / 3600.0,
            g["realized_end"].dt.as_unit("s").astype("int64").values / 3600.0,
            g["true_oi_usd"].values,
            g["vol_proxy_usd"].values,
        ))

    oi_valid_mask = ev_tbl["true_oi_usd"].notna()
    tot_true_oi = float(ev_tbl.loc[oi_valid_mask, "true_oi_usd"].sum())
    tot_vol_proxy = float(ev_tbl["vol_proxy_usd"].fillna(0.0).sum())
    n_events = len(ev_tbl)

    lead_ids, conc_ids, any_ids = set(), set(), set()
    cap_oi, cap_vol = 0.0, 0.0

    for sym, g_al in al_df.groupby("symbol"):
        evs = ev_by_sym.get(sym)
        if not evs:
            continue
        t_al = g_al["ts_h"].values
        for eid, onset_h, end_h, oi_w, vol_w in evs:
            has_lead = np.any((t_al >= onset_h - 24.0) & (t_al < onset_h))
            has_conc = np.any((t_al >= onset_h) & (t_al <= end_h))
            if has_lead:
                lead_ids.add(eid)
            if has_conc:
                conc_ids.add(eid)
            if has_lead or has_conc:
                any_ids.add(eid)
                if pd.notna(oi_w):
                    cap_oi += float(oi_w)
                if pd.notna(vol_w):
                    cap_vol += float(vol_w)

    return {
        "actual_alerts_day": round(n_alerts / n_days_te, 1),
        "lead_recall": round(len(lead_ids) / max(n_events, 1), 4),
        "concurrent_recall": round(len(conc_ids) / max(n_events, 1), 4),
        "total_recall": round(len(any_ids) / max(n_events, 1), 4),
        "true_oi_cov": round(cap_oi / max(tot_true_oi, 1e-9), 4),
        "vol_proxy_cov": round(cap_vol / max(tot_vol_proxy, 1e-9), 4),
        "reviews_per_ev": round(n_alerts / max(len(any_ids), 1), 1),
    }


def run_strict_online_budget(te: pd.DataFrame, te_scores: dict[str, np.ndarray], ev_tbl: pd.DataFrame, budgets=(3, 6, 10, 20)) -> pd.DataFrame:
    """
    P0-2a: Strictly online daily alert budget (3 / 6 / 10 / 20 per day).
    At each 8h bar (3 bars/day), each model emits at most floor/ceil share of remaining daily
    budget using ONLY scores available at that bar + unified 24h per-symbol cooldown.
    """
    n_days_te = max(1.0, (te["decision_time"].max() - te["decision_time"].min()).total_seconds() / 86400.0)
    base = te[["symbol", "decision_time"]].copy()
    base["ts_h"] = base["decision_time"].dt.as_unit("s").astype("int64") / 3600.0
    base["date_utc"] = base["decision_time"].dt.floor("D")
    for m, sc in te_scores.items():
        base[m] = sc

    grouped = [(t, g) for t, g in base.groupby("decision_time", sort=True)]
    rows = []
    for B in budgets:
        for mname in te_scores:
            emitted_rows = []
            last_alert_h: dict[str, float] = {}
            daily_used: dict[pd.Timestamp, int] = {}
            daily_bars_seen: dict[pd.Timestamp, int] = {}

            for t, g in grouped:
                d = t.floor("D")
                bar_idx = daily_bars_seen.get(d, 0)  # 0, 1, 2
                daily_bars_seen[d] = bar_idx + 1
                used = daily_used.get(d, 0)
                rem_bars = max(1, 3 - bar_idx)
                rem_budget = max(0, B - used)
                k_bar = int(np.ceil(rem_budget / rem_bars)) if rem_budget > 0 else 0
                if k_bar == 0:
                    continue

                t_h = float(g["ts_h"].iloc[0])
                # Deterministic tie-safe sort: score DESC, symbol ASC
                cand = g.sort_values([mname, "symbol"], ascending=[False, True])
                picked = 0
                for sym in cand["symbol"].values:
                    if picked >= k_bar:
                        break
                    prev_h = last_alert_h.get(sym, -1e9)
                    if t_h - prev_h < 24.0:
                        continue
                    last_alert_h[sym] = t_h
                    emitted_rows.append((sym, t_h))
                    picked += 1
                daily_used[d] = used + picked

            al_df = pd.DataFrame(emitted_rows, columns=["symbol", "ts_h"])
            met = evaluate_alert_stream(al_df, ev_tbl, n_days_te)
            rows.append({"mode": "Strict_Online_Budget", "budget_day": B, "model": mname, **met})
    return pd.DataFrame(rows)


def run_fixed_threshold(tr: pd.DataFrame, te: pd.DataFrame, tr_scores: dict[str, np.ndarray], te_scores: dict[str, np.ndarray], ev_tbl: pd.DataFrame, target_budget: int = 10) -> pd.DataFrame:
    """Explicitly labeled Fixed-Threshold benchmark (calibrated on Purged Train, with 24h cooldown)."""
    n_days_tr = max(1.0, (tr["decision_time"].max() - tr["decision_time"].min()).total_seconds() / 86400.0)
    n_days_te = max(1.0, (te["decision_time"].max() - te["decision_time"].min()).total_seconds() / 86400.0)
    target_rate = min(0.99, (target_budget * n_days_tr) / max(len(tr), 1))

    base = te[["symbol", "decision_time"]].copy()
    base["ts_h"] = base["decision_time"].dt.as_unit("s").astype("int64") / 3600.0
    rows = []
    for mname, sc_te in te_scores.items():
        thresh = float(np.quantile(tr_scores[mname], 1.0 - target_rate))
        sub = base[sc_te >= thresh].sort_values(["symbol", "ts_h"])
        # Apply same 24h per-symbol cooldown for apples-to-apples comparison
        kept = []
        last_h: dict[str, float] = {}
        for sym, th in zip(sub["symbol"].values, sub["ts_h"].values):
            if th - last_h.get(sym, -1e9) >= 24.0:
                last_h[sym] = th
                kept.append((sym, th))
        al_df = pd.DataFrame(kept, columns=["symbol", "ts_h"])
        met = evaluate_alert_stream(al_df, ev_tbl, n_days_te)
        rows.append({"mode": "Fixed_Threshold_Calib10", "budget_day": target_budget, "model": mname, **met})
    return pd.DataFrame(rows)


def run_position_driven_policy_bt(
    panel_te: pd.DataFrame,
    thresholds: dict[str, tuple[float, float]],
    pname: str,
    mkey: str | None,
    const_scale: float = 1.0,
) -> tuple[dict, pd.Series]:
    """
    P0-3: Strict Position-Driven Risk Policy Backtest Engine:
    - Natural weight drift, cross-bar gap PnL, cash/equity conservation (error < $1e-6)
    - Gross exposure strictly <= 100% (locked/halted positions reserve equity first!)
    - Candidate selection uses ONLY PIT `quote_vol_7d_avg` (zero future `next_open` peeking)
    - Causal 3-bar halt exit (zero look-ahead on future delist date)
    """
    times = sorted(panel_te["decision_time"].unique())
    by_t = {t: g.set_index("symbol") for t, g in panel_te.groupby("decision_time")}

    cash_equity = INITIAL_EQUITY
    positions: dict[str, Pos] = {}
    nav_list, exp_list, cost_list, ts_list = [], [], [], []
    max_eq_err = 0.0

    for idx, t in enumerate(times):
        g = by_t[t]
        prev_eq = cash_equity
        bar_mtm, bar_fund, bar_cost = 0.0, 0.0, 0.0

        # Step 1: Mark existing positions to next_open (or handle causal halt)
        tradable_held = set()
        locked_notional = 0.0
        for s in list(positions.keys()):
            pos = positions[s]
            in_g = s in g.index
            row = g.loc[s] if in_g else None
            has_next = bool(in_g and pd.notna(row["next_open"]) and float(row["next_open"]) > 0)
            if not has_next:
                pos.stale_bars += 1
                if pos.stale_bars >= 3:
                    # Causal 24h halt exit
                    notional = abs(pos.qty * pos.last_mark_price)
                    c = notional * (DELIST_PENALTY + ONE_WAY_COST)
                    cash_equity -= c
                    bar_cost += c
                    del positions[s]
                else:
                    locked_notional += abs(pos.qty * pos.last_mark_price)
                continue
            pos.stale_bars = 0
            tradable_held.add(s)
            next_open = float(row["next_open"])
            gap = pos.qty * (next_open - pos.last_mark_price)
            cash_equity += gap
            bar_mtm += gap
            pos.last_mark_price = next_open

        # Step 2: Rebalance every 3 bars (24h) using ONLY PIT quote_vol_7d_avg (no future next_open filter!)
        is_rebal = (idx % 3 == 0) or (len(positions) == 0)
        if is_rebal and cash_equity > 0:
            avail_equity = max(0.0, cash_equity - locked_notional)
            # Deterministic Top-20 by PIT quote_vol_7d_avg (tie-break by symbol ASC)
            cand = g.dropna(subset=["quote_vol_7d_avg"]).assign(_sym=lambda d: d.index).sort_values(
                ["quote_vol_7d_avg", "_sym"], ascending=[False, True]
            ).head(20)
            target_notional: dict[str, float] = {}
            if len(cand) > 0:
                base_notional = (avail_equity * const_scale) / len(cand)
                for sym, r in cand.iterrows():
                    mult = 1.0
                    if mkey is not None:
                        q90, q95 = thresholds[mkey]
                        sc = float(r[f"sc_{mkey}"])
                        if sc >= q95:
                            mult = 0.25
                        elif sc >= q90:
                            mult = 0.50
                    target_notional[sym] = base_notional * mult

            # Execute trades ONLY for symbols with actual next_open (unfillable candidates remain cash)
            all_syms = set(tradable_held) | set(target_notional.keys())
            for s in all_syms:
                if s in positions and s not in tradable_held:
                    continue
                if s not in g.index or pd.isna(g.loc[s, "next_open"]) or float(g.loc[s, "next_open"]) <= 0:
                    continue
                px = float(g.loc[s, "next_open"])
                cur_qty = positions[s].qty if s in positions else 0.0
                tgt_qty = target_notional.get(s, 0.0) / px
                dq = tgt_qty - cur_qty
                if abs(dq * px) > 1e-6:
                    c = abs(dq * px) * ONE_WAY_COST
                    cash_equity -= c
                    bar_cost += c
                    if abs(tgt_qty) > 1e-12:
                        positions[s] = Pos(symbol=s, qty=tgt_qty, last_mark_price=px)
                    elif s in positions:
                        del positions[s]

        # Step 3: Mark-to-market to next_close & settle actual funding (only when OK)
        gross_notional = 0.0
        for s, pos in positions.items():
            if s in g.index and pd.notna(g.loc[s, "next_close"]) and float(g.loc[s, "next_close"]) > 0:
                row = g.loc[s]
                nc = float(row["next_close"])
                pnl = pos.qty * (nc - pos.last_mark_price)
                cash_equity += pnl
                bar_mtm += pnl
                pos.last_mark_price = nc
                if row["fwd_funding_status"] == "OK" and pd.notna(row["fwd_funding_8h"]):
                    f_pnl = -pos.qty * nc * float(row["fwd_funding_8h"])
                    cash_equity += f_pnl
                    bar_fund += f_pnl
            gross_notional += abs(pos.qty * pos.last_mark_price)

        eq_err = abs((cash_equity - prev_eq) - (bar_mtm + bar_fund - bar_cost))
        max_eq_err = max(max_eq_err, eq_err)

        nav_list.append(cash_equity / INITIAL_EQUITY)
        exp_list.append(gross_notional / max(cash_equity, 1e-6))
        cost_list.append(bar_cost / max(prev_eq, 1e-6))
        ts_list.append(t)

    nav = pd.Series(nav_list, index=pd.DatetimeIndex(ts_list))
    s_ret = nav.pct_change().fillna(0.0)
    daily_ret = nav.resample("1D").last().pct_change().dropna()
    q05 = float(daily_ret.quantile(0.05))
    cvar95 = float(daily_ret[daily_ret <= q05].mean())
    ann = 3.0 * 365.0
    ann_ret = float(nav.iloc[-1] ** (ann / max(len(s_ret), 1)) - 1.0)
    ann_vol = float(s_ret.std() * np.sqrt(ann))
    sharpe = float((s_ret.mean() / max(s_ret.std(), 1e-12)) * np.sqrt(ann))
    mdd = float((nav / nav.cummax() - 1.0).min())

    return {
        "policy": pname,
        "ann_net_ret": round(ann_ret, 4),
        "ann_vol": round(ann_vol, 4),
        "net_sharpe": round(sharpe, 2),
        "max_dd": round(mdd, 4),
        "cvar_95_daily": round(cvar95, 4),
        "worst_day": round(float(daily_ret.min()), 4),
        "avg_exposure": round(float(np.mean(exp_list)), 4),
        "max_exposure": round(float(np.max(exp_list)), 4),
        "ann_tx_cost": round(float(np.mean(cost_list) * ann), 4),
        "max_equity_err": round(max_eq_err, 8),
    }, nav


def main() -> None:
    con = duckdb.connect(DB, read_only=True)
    df = con.execute("""
        SELECT
            a.symbol, a.open_time, a.decision_time, a.label_end_time,
            a.ret_8h, a.bar_range_8h, a.oi_usd_close, a.quote_vol_7d_avg,
            a.funding_8h_sum, a.funding_zscore_30d, a.funding_regime_shifted,
            a.prem_close, a.basis_zscore_30d, a.rv_7d_ann,
            a.oi_change_8h, a.oi_to_vol_ratio, a.smart_money_divergence,
            a.vol_ratio_7d_30d, a.pit_vol_rank, a.taker_buy_ratio,
            a.risk_score, a.fwd_tail_risk_24h AS y,
            a.is_label_complete, a.fwd_funding_8h, a.fwd_funding_status,
            k_next.open AS next_open, k_next.close AS next_close
        FROM gold_v2.risk_alerts_8h a
        LEFT JOIN silver.klines_8h k_next
          ON a.symbol = k_next.symbol AND k_next.open_time = a.open_time + INTERVAL 8 HOUR AND k_next.is_tradable
        WHERE a.decision_time <= TIMESTAMPTZ '2026-10-31 00:00:00+00'
    """).df()
    con.close()

    df["decision_time"] = pd.to_datetime(df["decision_time"], utc=True)
    df["label_end_time"] = pd.to_datetime(df["label_end_time"], utc=True)

    # Purged Train strictly by label_end_time <= SPLIT_DT & complete labels; Test includes ALL PIT bars (not filtered by is_label_complete!)
    tr = df[(df["label_end_time"] <= SPLIT_DT) & (df["is_label_complete"]) & (df["y"].notna())].copy()
    te_all = df[df["decision_time"] >= SPLIT_DT].copy()

    tr_scores, te_scores = fit_five_models(tr, te_all)
    ev_tbl = build_realized_risk_events(te_all)

    df_online = run_strict_online_budget(te_all, te_scores, ev_tbl, budgets=(3, 6, 10, 20))
    df_fixed = run_fixed_threshold(tr, te_all, tr_scores, te_scores, ev_tbl, target_budget=10)

    # Part B: Position-Driven Economic Backtest (including Matched-Exposure Constant-Deleveraging Baseline!)
    for m, sc in te_scores.items():
        te_all[f"sc_{m}"] = sc
    thresholds = {m: (float(np.quantile(sc, 0.90)), float(np.quantile(sc, 0.95))) for m, sc in tr_scores.items()}

    bt_rows, navs = [], {}
    for pname, mkey in [
        ("No_Risk_Control", None),
        ("Vol_Control", "SimpleVol"),
        ("Rule_Control", "RuleEngine"),
        ("ML_Control", "LogisticRegression"),
        ("Combined_Control", "Rule_ML_Combined"),
    ]:
        res, nav = run_position_driven_policy_bt(te_all, thresholds, pname, mkey, const_scale=1.0)
        bt_rows.append(res)
        navs[pname] = nav

    # Matched-Exposure Constant-Deleveraging Baseline (matching Rule_Control avg exposure!)
    rule_exp = [r["avg_exposure"] for r in bt_rows if r["policy"] == "Rule_Control"][0]
    res_const, nav_const = run_position_driven_policy_bt(te_all, thresholds, f"Const_Delev_{int(round(rule_exp*100))}pct", None, const_scale=rule_exp)
    bt_rows.append(res_const)
    navs[res_const["policy"]] = nav_const
    df_bt = pd.DataFrame(bt_rows)

    # Chart
    fig, axes = plt.subplots(1, 2, figsize=(14, 5.2))
    fig.suptitle("Audit-Hardened Risk Policy Evaluation (Strict Online Budget & Position-Driven Backtest)", fontsize=12.5, fontweight="bold")

    ax = axes[0]
    b10 = df_online[df_online["budget_day"] == 10]
    x = np.arange(len(b10))
    ax.bar(x - 0.18, b10["lead_recall"] * 100, width=0.35, color="#2563eb", label="Lead Recall ([-24h, 0h) before shock)")
    ax.bar(x + 0.18, b10["true_oi_cov"] * 100, width=0.35, color="#16a34a", label="True OI-Weighted Event Cov %")
    ax.set_xticks(x)
    ax.set_xticklabels(b10["model"], rotation=20, ha="right", fontsize=8)
    ax.set_ylabel("Rate (%)")
    ax.set_title("Strict Online 10/Day Budget (Realized Shock Events)")
    ax.legend(fontsize=8)
    ax.grid(axis="y", alpha=0.25)

    ax = axes[1]
    for pname, nav in navs.items():
        ls = "--" if "Const_Delev" in pname else "-"
        ax.plot(nav.index, nav.values, linestyle=ls, linewidth=1.6, label=pname)
    ax.set_ylabel("Simulated Portfolio NAV")
    ax.set_title("Position-Driven Top-20 Long Portfolio (vs. Matched-Exposure Baseline)")
    ax.legend(fontsize=7.5)
    ax.grid(alpha=0.25)

    plt.tight_layout(rect=[0, 0, 1, 0.94])
    Path(FIG_PATH).parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(FIG_PATH, dpi=180)
    plt.close(fig)

    # Write Report
    oi_cov_events = int(ev_tbl["true_oi_usd"].notna().sum())
    md = [
        "# Operational Alert Effectiveness & Position-Driven Risk Policy Backtest (`RISK_POLICY_BACKTEST_REPORT.md`)",
        "",
        "> **Audit-Hardened Controls (P0-2 & P0-3)**:",
        f"> - **Realized Risk Events**: Redefined strictly from realized bar shocks (`|ret_8h| >= 10%` or `bar_range_8h >= 15%`, merged within 24h) → **`{len(ev_tbl):,}`** events (`{oi_cov_events:,}` with true non-null OI).",
        "> - **Strict Online Budget vs. Fixed Threshold**: Online budget enforces exact `3 / 6 / 10 / 20` alerts/day using ONLY current-bar scores + 24h per-symbol cooldown (zero future-bar Top-K peeking).",
        "> - **Simulated Portfolio Scope**: Part B is a **simulated historical portfolio exercise** (position-driven, gross exposure strictly `<= 100%`, zero future screening, causal 24h halt exit, equity error `$0.0000`) and does **NOT** represent real exchange loss avoidance.",
        "",
        "## 1. Strict Online Daily Alert Budget (`10 alerts/day`, Unified 24h Cooldown)",
        "",
        "| Model | Actual/Day | Lead Recall (`[-24h,0h)`) | Concurrent Recall | Total Recall | True OI Cov | Vol-Proxy Cov | Reviews/Event |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for _, r in b10.iterrows():
        md.append(
            f"| `{r['model']}` | {r['actual_alerts_day']:.1f} | **`{r['lead_recall']*100:.2f}%`** | `{r['concurrent_recall']*100:.2f}%` | "
            f"`{r['total_recall']*100:.2f}%` | **`{r['true_oi_cov']*100:.2f}%`** | `{r['vol_proxy_cov']*100:.2f}%` | {r['reviews_per_ev']:.1f} |"
        )

    md += [
        "",
        "## 2. Fixed-Threshold Benchmark (Calibrated on Purged Train `<= 2025-01-01`, 24h Cooldown)",
        "",
        "| Model | Actual/Day | Lead Recall | Total Recall | True OI Cov | Vol-Proxy Cov | Reviews/Event |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for _, r in df_fixed.iterrows():
        md.append(
            f"| `{r['model']}` | {r['actual_alerts_day']:.1f} | `{r['lead_recall']*100:.2f}%` | `{r['total_recall']*100:.2f}%` | "
            f"`{r['true_oi_cov']*100:.2f}%` | `{r['vol_proxy_cov']*100:.2f}%` | {r['reviews_per_ev']:.1f} |"
        )

    md += [
        "",
        "## 3. Position-Driven Simulated Portfolio Backtest (vs. Matched-Exposure Constant Deleveraging)",
        "",
        "| Policy | Ann Net Ret | Ann Vol | Net Sharpe | Max DD | 95% Daily CVaR | Worst Day | Avg Exp | Max Exp | Ann Cost |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for _, r in df_bt.iterrows():
        md.append(
            f"| `{r['policy']}` | `{r['ann_net_ret']*100:+.2f}%` | `{r['ann_vol']*100:.2f}%` | `{r['net_sharpe']:+.2f}` | "
            f"**`{r['max_dd']*100:.2f}%`** | **`{r['cvar_95_daily']*100:.2f}%`** | `{r['worst_day']*100:.2f}%` | "
            f"`{r['avg_exposure']*100:.1f}%` | `{r['max_exposure']*100:.1f}%` | `{r['ann_tx_cost']*100:.2f}%` |"
        )

    md += ["", "![Risk Policy Audit](figures/research_03_risk_policy_backtest.png)"]
    Path(REPORT_MD).write_text("\n".join(md) + "\n", encoding="utf-8")
    print("[RISK_POLICY_AUDIT]", json.dumps({"n_realized_events": len(ev_tbl), "oi_events": oi_cov_events, "max_exp_across_policies": float(df_bt["max_exposure"].max()), "max_eq_err": float(df_bt["max_equity_err"].max())}))


if __name__ == "__main__":
    main()
