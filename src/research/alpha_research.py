"""
Project 1 (Audit-Hardened P0-4) — Alpha Research & Factor Evaluation Pipeline
(`src/research/alpha_research.py`)

Audit Fixes Implemented:
1. Removed 3 mathematically duplicate cross-sectional factors (`mom_1d` == -`rev_24h`,
   `rel_str_btc_24h` == `rev_24h` cross-sectionally, `rel_str_btc_7d` == `mom_7d`) -> 21 distinct factors.
2. Purged Train/Test split strictly by `label_end_time <= SPLIT_DT` (zero label overlap).
3. Funding-missing transparency: `y_8h` only subtracts funding when `fwd_funding_status = 'OK'`
   (missing funding is NOT silently zero-filled; missing count explicitly disclosed).
4. Newey-West HAC standard errors on overlapping IC time series (lag=1 for 8h, lag=3 for 24h, lag=9 for 72h).
5. Mean cross-sectional Spearman rank correlation matrix (not pooled panel correlation).
6. BTC High/Low volatility regime split strictly calibrated on Train-period median (zero future leakage).
7. Added 3-window Walk-Forward validation (2024 H2, 2025, 2026) and explicitly labeled 2025–2026
   as non-blind (previously observed in V1–V3).
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path

import duckdb
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

DB = os.environ.get("WAREHOUSE", "data/warehouse.duckdb")
DICT_MD = "reports/FACTOR_DICTIONARY.md"
REPORT_MD = "reports/ALPHA_RESEARCH_REPORT.md"
FIG_PATH = "reports/figures/research_01_factor_ic_decay.png"

SPLIT_DT = pd.Timestamp("2025-01-01 00:00:00+00:00")

# 21 distinct cross-sectional factors (removed mom_1d, rel_str_btc_24h, rel_str_btc_7d)
FACTOR_SPECS = [
    ("mom_3d", "Momentum", 1.0, "close / close(t-9) - 1", "3-day medium momentum", "klines_8h"),
    ("mom_7d", "Momentum", 1.0, "close / close(t-21) - 1", "7-day trend continuation", "klines_8h"),
    ("mom_30d", "Momentum", 1.0, "close / close(t-90) - 1", "30-day trend continuation", "klines_8h"),
    ("rev_8h", "Reversal", -1.0, "-(close / close(t-1) - 1)", "8h short-term overreaction reversal", "klines_8h"),
    ("rev_24h", "Reversal", -1.0, "-(close / close(t-3) - 1)", "24h short-term reversal", "klines_8h"),
    ("funding_level", "Funding", -1.0, "-funding_8h_sum", "Carry + crowding reversal", "funding"),
    ("funding_z30", "Funding", -1.0, "-funding_zscore_30d", "30d funding z-score reversal", "funding"),
    ("funding_delta", "Funding", -1.0, "-(funding_8h_sum - lag_funding_8h)", "Marginal funding spike reversal", "funding"),
    ("prem_level", "Premium", -1.0, "-prem_close", "Perp-spot basis mean reversion", "premium_8h"),
    ("prem_z30", "Premium", -1.0, "-basis_zscore_30d", "30d basis z-score reversion", "premium_8h"),
    ("prem_delta", "Premium", -1.0, "-(prem_close - lag_prem_close)", "Marginal basis expansion reversal", "premium_8h"),
    ("oi_chg_8h", "Open Interest", -1.0, "-oi_change_8h", "Deleveraging reversal after OI surge", "metrics_5m"),
    ("oi_price_interact", "Open Interest", 1.0, "oi_change_8h * sign(ret_8h)", "OI-confirmed price move", "metrics_5m+klines_8h"),
    ("oi_z30", "Open Interest", -1.0, "-oi_change_zscore_30d", "Extreme OI growth crowding reversal", "metrics_5m"),
    ("vol_shock_7d_30d", "Volume", 1.0, "vol_ratio_7d_30d", "Volume surge attention premium", "klines_8h"),
    ("taker_imbalance", "Volume", 1.0, "taker_buy_ratio - 0.5", "Net taker buy orderflow", "klines_8h"),
    ("low_vol_7d", "Volatility", -1.0, "-rv_7d_ann", "Low-volatility defensive anomaly", "klines_8h"),
    ("bar_range_rev", "Volatility", -1.0, "-bar_range_8h", "Low intraday range stability", "klines_8h"),
    ("smart_money_div", "Crowding", 1.0, "smart_money_divergence", "Top-trader vs retail L/S divergence", "metrics_5m"),
    ("crowding_oi_vol", "Crowding", -1.0, "-oi_to_vol_ratio", "High OI-to-volume crowding", "metrics_5m+klines_8h"),
    ("liq_rank", "Liquidity", 1.0, "pit_vol_rank", "Large-cap liquidity defensive premium", "klines_8h"),
]


def hac_mean_test(series: np.ndarray, maxlags: int) -> tuple[float, float, float, float]:
    """Mean, Newey-West HAC SE, t-stat, and two-sided normal p-value for an IC time series."""
    x = series[np.isfinite(series)]
    n = len(x)
    if n < 10:
        return np.nan, np.nan, np.nan, 1.0
    mu = float(np.mean(x))
    e = x - mu
    var0 = float(np.dot(e, e) / n)
    lrv = var0
    for lag in range(1, min(maxlags, n - 1) + 1):
        w = 1.0 - lag / (maxlags + 1.0)
        cov_l = float(np.dot(e[lag:], e[:-lag]) / n)
        lrv += 2.0 * w * cov_l
    se = math.sqrt(max(lrv, 1e-18) / n)
    t_stat = mu / se
    pval = math.erfc(abs(t_stat) / math.sqrt(2.0))
    return mu, se, t_stat, pval


def bh_fdr(pvals: np.ndarray) -> np.ndarray:
    n = len(pvals)
    order = np.argsort(pvals)
    ranked_p = pvals[order]
    q = np.empty(n, dtype=float)
    prev = 1.0
    for i in range(n - 1, -1, -1):
        val = min(prev, ranked_p[i] * n / (i + 1))
        q[order[i]] = val
        prev = val
    return q


def build_factor_panel(con: duckdb.DuckDBPyConnection) -> tuple[pd.DataFrame, dict]:
    miss_stats = con.execute("""
        SELECT
            COUNT(*) AS total_rows,
            SUM(CASE WHEN is_fwd_8h_complete AND fwd_funding_status != 'OK' THEN 1 ELSE 0 END) AS missing_fwd_funding_8h
        FROM gold_v2.perp_panel_8h
        WHERE decision_time <= TIMESTAMPTZ '2026-10-31 00:00:00+00' AND pit_vol_rank >= 0.5
    """).fetchone()

    df = con.execute("""
    WITH base AS (
        SELECT
            p.symbol,
            p.open_time,
            p.decision_time,
            p.label_end_time,
            p.close,
            p.ret_8h,
            p.bar_range_8h,
            p.taker_buy_ratio,
            p.funding_8h_sum,
            p.funding_zscore_30d,
            p.prem_close,
            p.basis_zscore_30d,
            p.oi_change_8h,
            p.oi_change_zscore_30d,
            p.oi_to_vol_ratio,
            p.smart_money_divergence,
            p.rv_7d_ann,
            p.vol_ratio_7d_30d,
            p.pit_vol_rank,
            p.fwd_ret_8h,
            p.fwd_ret_24h,
            p.fwd_funding_8h,
            p.fwd_funding_status,
            p.is_fwd_8h_complete,
            p.is_label_complete,
            k_m3.close  AS close_m3,
            k_m9.close  AS close_m9,
            k_m21.close AS close_m21,
            k_m90.close AS close_m90,
            k_p9.close  AS close_p9,
            LAG(p.funding_8h_sum, 1) OVER (PARTITION BY p.symbol ORDER BY p.open_time) AS lag_funding,
            LAG(p.prem_close, 1)     OVER (PARTITION BY p.symbol ORDER BY p.open_time) AS lag_prem
        FROM gold_v2.perp_panel_8h p
        LEFT JOIN silver.klines_8h k_m3  ON p.symbol = k_m3.symbol  AND k_m3.open_time  = p.open_time - INTERVAL 24 HOUR  AND k_m3.is_tradable
        LEFT JOIN silver.klines_8h k_m9  ON p.symbol = k_m9.symbol  AND k_m9.open_time  = p.open_time - INTERVAL 72 HOUR  AND k_m9.is_tradable
        LEFT JOIN silver.klines_8h k_m21 ON p.symbol = k_m21.symbol AND k_m21.open_time = p.open_time - INTERVAL 168 HOUR AND k_m21.is_tradable
        LEFT JOIN silver.klines_8h k_m90 ON p.symbol = k_m90.symbol AND k_m90.open_time = p.open_time - INTERVAL 720 HOUR AND k_m90.is_tradable
        LEFT JOIN silver.klines_8h k_p9  ON p.symbol = k_p9.symbol  AND k_p9.open_time  = p.open_time + INTERVAL 72 HOUR  AND k_p9.is_tradable
        WHERE p.decision_time <= TIMESTAMPTZ '2026-10-31 00:00:00+00'
          AND p.pit_vol_rank >= 0.5
    ),
    btc AS (
        SELECT open_time, rv_7d_ann AS btc_rv_7d
        FROM base WHERE symbol = 'BTCUSDT'
    )
    SELECT
        b.symbol,
        b.decision_time,
        b.label_end_time,
        bt.btc_rv_7d,
        -- Strict: only compute net-of-funding 8h return when fwd_funding_status = 'OK' (no silent zero-fill)
        CASE WHEN b.is_fwd_8h_complete AND b.fwd_funding_status = 'OK' AND b.fwd_funding_8h IS NOT NULL
             THEN b.fwd_ret_8h - b.fwd_funding_8h ELSE NULL END AS y_8h,
        CASE WHEN b.is_label_complete THEN b.fwd_ret_24h ELSE NULL END AS y_24h,
        CASE WHEN b.close_p9 IS NOT NULL AND b.close > 0 THEN b.close_p9 / b.close - 1.0 ELSE NULL END AS y_72h,
        -- 21 distinct factors (all oriented so higher value = expected long)
        (b.close / NULLIF(b.close_m9, 0) - 1.0)             AS mom_3d,
        (b.close / NULLIF(b.close_m21, 0) - 1.0)            AS mom_7d,
        (b.close / NULLIF(b.close_m90, 0) - 1.0)            AS mom_30d,
        -b.ret_8h                                           AS rev_8h,
        -(b.close / NULLIF(b.close_m3, 0) - 1.0)            AS rev_24h,
        -b.funding_8h_sum                                   AS funding_level,
        -b.funding_zscore_30d                               AS funding_z30,
        -(b.funding_8h_sum - b.lag_funding)                 AS funding_delta,
        -b.prem_close                                       AS prem_level,
        -b.basis_zscore_30d                                 AS prem_z30,
        -(b.prem_close - b.lag_prem)                        AS prem_delta,
        -b.oi_change_8h                                     AS oi_chg_8h,
        b.oi_change_8h * SIGN(b.ret_8h)                     AS oi_price_interact,
        -b.oi_change_zscore_30d                             AS oi_z30,
        b.vol_ratio_7d_30d                                  AS vol_shock_7d_30d,
        b.taker_buy_ratio - 0.5                             AS taker_imbalance,
        -b.rv_7d_ann                                        AS low_vol_7d,
        -b.bar_range_8h                                     AS bar_range_rev,
        b.smart_money_divergence                            AS smart_money_div,
        -b.oi_to_vol_ratio                                  AS crowding_oi_vol,
        b.pit_vol_rank                                      AS liq_rank
    FROM base b
    LEFT JOIN btc bt USING (open_time)
    """).df()
    df["decision_time"] = pd.to_datetime(df["decision_time"], utc=True)
    df["label_end_time"] = pd.to_datetime(df["label_end_time"], utc=True)
    return df, {"total_rows": int(miss_stats[0]), "missing_fwd_funding_8h_rows": int(miss_stats[1])}


def cross_sectional_rank_ic(df: pd.DataFrame, factor: str, target: str) -> pd.Series:
    sub = df[["decision_time", factor, target]].dropna()
    if len(sub) < 500:
        return pd.Series(dtype=float)
    rx = sub.groupby("decision_time")[factor].rank()
    ry = sub.groupby("decision_time")[target].rank()
    tmp = pd.DataFrame({"t": sub["decision_time"].values, "rx": rx.values, "ry": ry.values})
    cnt = tmp.groupby("t")["rx"].transform("count")
    tmp = tmp[cnt >= 15]
    if tmp.empty:
        return pd.Series(dtype=float)
    dx = tmp["rx"] - tmp.groupby("t")["rx"].transform("mean")
    dy = tmp["ry"] - tmp.groupby("t")["ry"].transform("mean")
    cov = (dx * dy).groupby(tmp["t"]).sum()
    den = np.sqrt((dx * dx).groupby(tmp["t"]).sum() * (dy * dy).groupby(tmp["t"]).sum())
    return (cov / den.replace(0, np.nan)).dropna().sort_index()


def mean_cross_sectional_corr(df: pd.DataFrame, factors: list[str]) -> pd.DataFrame:
    """True mean cross-sectional Spearman rank correlation matrix (sampled every 3rd bar for speed)."""
    times = sorted(df["decision_time"].unique())[::3]
    sub = df[df["decision_time"].isin(times)]
    mat_sum = np.zeros((len(factors), len(factors)))
    mat_cnt = np.zeros((len(factors), len(factors)))
    for _, g in sub.groupby("decision_time"):
        if len(g) < 20:
            continue
        c = g[factors].corr(method="spearman").to_numpy()
        valid = np.isfinite(c)
        mat_sum[valid] += c[valid]
        mat_cnt[valid] += 1.0
    avg = np.where(mat_cnt > 0, mat_sum / np.maximum(mat_cnt, 1.0), np.nan)
    return pd.DataFrame(avg, index=factors, columns=factors)


def main() -> None:
    con = duckdb.connect(DB, read_only=True)
    panel, miss_info = build_factor_panel(con)
    con.close()

    # Purged Train/Test Split strictly by label_end_time <= SPLIT_DT
    tr_mask = panel["label_end_time"] <= SPLIT_DT
    te_mask = panel["decision_time"] >= SPLIT_DT
    tr_df = panel[tr_mask]
    te_df = panel[te_mask]

    # BTC High/Low Vol split strictly calibrated on Train-period median (zero future leakage)
    train_btc_rv_med = float(tr_df["btc_rv_7d"].dropna().median())
    hi_vol_te = te_df[te_df["btc_rv_7d"] >= train_btc_rv_med]
    lo_vol_te = te_df[te_df["btc_rv_7d"] < train_btc_rv_med]

    # 3-Window Walk-Forward OOS periods
    wf_windows = [
        ("WF1_2024H2", pd.Timestamp("2024-07-01", tz="UTC"), pd.Timestamp("2025-01-01", tz="UTC")),
        ("WF2_2025", pd.Timestamp("2025-01-01", tz="UTC"), pd.Timestamp("2026-01-01", tz="UTC")),
        ("WF3_2026", pd.Timestamp("2026-01-01", tz="UTC"), pd.Timestamp("2026-11-01", tz="UTC")),
    ]

    rows = []
    for fname, cat, sign, formula, logic, src in FACTOR_SPECS:
        ic8 = cross_sectional_rank_ic(panel, fname, "y_8h")
        ic24 = cross_sectional_rank_ic(panel, fname, "y_24h")
        ic72 = cross_sectional_rank_ic(panel, fname, "y_72h")

        ic24_tr = cross_sectional_rank_ic(tr_df, fname, "y_24h")
        ic24_te = cross_sectional_rank_ic(te_df, fname, "y_24h")
        ic24_hi = cross_sectional_rank_ic(hi_vol_te, fname, "y_24h")
        ic24_lo = cross_sectional_rank_ic(lo_vol_te, fname, "y_24h")

        mu8, _, _, _ = hac_mean_test(ic8.to_numpy(), maxlags=1)
        mu24, se24, t24, p24 = hac_mean_test(ic24.to_numpy(), maxlags=3)
        mu72, _, _, _ = hac_mean_test(ic72.to_numpy(), maxlags=9)
        mu_tr, _, _, _ = hac_mean_test(ic24_tr.to_numpy(), maxlags=3)
        mu_te, se_te, t_te, p_te = hac_mean_test(ic24_te.to_numpy(), maxlags=3)

        wf_ics = {}
        for wname, ws, we in wf_windows:
            wsub = panel[(panel["decision_time"] >= ws) & (panel["decision_time"] < we)]
            wic = cross_sectional_rank_ic(wsub, fname, "y_24h")
            wf_ics[wname] = round(float(wic.mean()), 4) if len(wic) >= 10 else np.nan

        rows.append({
            "factor": fname,
            "category": cat,
            "ic_8h": round(mu8, 4),
            "ic_24h_full": round(mu24, 4),
            "hac_t_24h": round(t24, 2),
            "hac_p_24h": p24,
            "ic_72h": round(mu72, 4),
            "ic_24h_train": round(mu_tr, 4),
            "ic_24h_oos": round(mu_te, 4),
            "hac_p_oos": round(p_te, 4),
            "oos_hi_vol": round(float(ic24_hi.mean()), 4) if len(ic24_hi) else np.nan,
            "oos_lo_vol": round(float(ic24_lo.mean()), 4) if len(ic24_lo) else np.nan,
            **wf_ics,
        })

    res = pd.DataFrame(rows)
    res["fdr_q_24h"] = np.round(bh_fdr(res["hac_p_24h"].to_numpy()), 4)
    res["hac_p_24h"] = np.round(res["hac_p_24h"], 4)
    res = res.sort_values("ic_24h_oos", ascending=False).reset_index(drop=True)

    # Mean cross-sectional rank correlation on top 8 factors by |OOS IC|
    top8 = res.assign(abs_oos=res["ic_24h_oos"].abs()).nlargest(8, "abs_oos")["factor"].tolist()
    cs_corr = mean_cross_sectional_corr(tr_df, top8)

    # Chart
    fig, axes = plt.subplots(1, 2, figsize=(14, 5.8))
    fig.suptitle("Audit-Hardened Factor Evaluation (21 Distinct Factors, Purged Split, Newey-West HAC)", fontsize=12.5, fontweight="bold")

    ax = axes[0]
    plot_r = res.sort_values("ic_24h_oos", ascending=True)
    y = np.arange(len(plot_r))
    ax.barh(y - 0.18, plot_r["ic_24h_train"], height=0.35, color="#94a3b8", label="Purged Train (<=2024-12-31)")
    ax.barh(y + 0.18, plot_r["ic_24h_oos"], height=0.35, color="#2563eb", label="Non-Blind OOS (2025–2026)")
    ax.axvline(0, color="black", linewidth=0.8)
    ax.set_yticks(y)
    ax.set_yticklabels(plot_r["factor"], fontsize=8)
    ax.set_xlabel("24h Cross-Sectional Rank IC")
    ax.set_title("21 Distinct Factors: Purged Train vs. OOS IC")
    ax.legend(fontsize=8)
    ax.grid(axis="x", alpha=0.25)

    ax = axes[1]
    im = ax.imshow(cs_corr.to_numpy(), cmap="coolwarm", vmin=-1, vmax=1)
    ax.set_xticks(range(len(top8)))
    ax.set_yticks(range(len(top8)))
    ax.set_xticklabels(top8, rotation=35, ha="right", fontsize=8)
    ax.set_yticklabels(top8, fontsize=8)
    ax.set_title("Mean Cross-Sectional Spearman Corr (Train Top-8)")
    for i in range(len(top8)):
        for j in range(len(top8)):
            ax.text(j, i, f"{cs_corr.iloc[i, j]:.2f}", ha="center", va="center", fontsize=7.5)
    fig.colorbar(im, ax=ax, fraction=0.046, pad=0.04)

    plt.tight_layout(rect=[0, 0, 1, 0.94])
    Path(FIG_PATH).parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(FIG_PATH, dpi=180)
    plt.close(fig)

    # Markdown Report
    n_sig = int((res["fdr_q_24h"] < 0.05).sum())
    n_pos_both = int(((res["ic_24h_train"] > 0) & (res["ic_24h_oos"] > 0)).sum())
    md = [
        "# Alpha Research & Factor Evaluation Report — Audit-Hardened (`ALPHA_RESEARCH_REPORT.md`)",
        "",
        "> **P0-4 Audit Controls Applied**:",
        "> - **Removed 3 duplicate cross-sectional factors** (`mom_1d` ≡ `-rev_24h`, `rel_str_btc_24h` ≡ `rev_24h`, `rel_str_btc_7d` ≡ `mom_7d`) → **21 distinct factors**.",
        f"> - **Purged Split**: Train restricted strictly to `label_end_time <= 2025-01-01`; OOS (`2025–2026`) is explicitly marked **Non-Blind** (previously observed in V1–V3).",
        f"> - **No Silent Funding Zero-Fill**: `y_8h` requires `fwd_funding_status = 'OK'` (explicitly excluding `{miss_info['missing_fwd_funding_8h_rows']:,}` / `{miss_info['total_rows']:,}` rows with missing forward funding).",
        f"> - **HAC Inference & Train-Only Regime Split**: Overlapping 24h IC tested with Newey-West HAC (`lag=3`); BTC High/Low vol median (`{train_btc_rv_med:.4f}`) calibrated strictly on Train.",
        "",
        f"## 1. Summary: `{n_sig} / 21` Pass 5% BH-FDR (HAC lag=3); `{n_pos_both} / 21` Positive in Both Purged Train & OOS",
        "",
        "| Factor | Cat | IC 8h | IC 24h (HAC t, FDR q) | IC 72h | Train 24h | OOS 24h (p) | OOS Hi/Lo Vol | WF1 24H2 | WF2 2025 | WF3 2026 |",
        "| --- | --- | ---: | --- | ---: | ---: | --- | --- | ---: | ---: | ---: |",
    ]
    for _, r in res.iterrows():
        md.append(
            f"| `{r['factor']}` | {r['category']} | `{r['ic_8h']:+.4f}` | `{r['ic_24h_full']:+.4f}` (`t={r['hac_t_24h']:+.1f}, q={r['fdr_q_24h']:.4f}`) | "
            f"`{r['ic_72h']:+.4f}` | `{r['ic_24h_train']:+.4f}` | **`{r['ic_24h_oos']:+.4f}`** (`p={r['hac_p_oos']:.3f}`) | "
            f"`{r['oos_hi_vol']:+.4f}` / `{r['oos_lo_vol']:+.4f}` | `{r['WF1_2024H2']:+.4f}` | `{r['WF2_2025']:+.4f}` | `{r['WF3_2026']:+.4f}` |"
        )
    md += ["", "![Factor Evaluation](figures/research_01_factor_ic_decay.png)"]
    Path(REPORT_MD).write_text("\n".join(md) + "\n", encoding="utf-8")
    print("[ALPHA_AUDIT]", json.dumps({"n_factors": len(res), "n_fdr_sig": n_sig, "n_pos_both": n_pos_both, "missing_funding_8h": miss_info["missing_fwd_funding_8h_rows"], "train_btc_rv_med": round(train_btc_rv_med, 4)}))


if __name__ == "__main__":
    main()
