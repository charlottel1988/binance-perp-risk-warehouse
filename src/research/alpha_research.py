"""
Project 1 — Alpha Research & Factor Evaluation Pipeline (`src/research/alpha_research.py`)

基于真实 Binance 永续合约历史数仓 (`gold_v2.perp_panel_8h`) 构建 24 个具有明确金融逻辑的
Point-in-Time 候选因子（覆盖全部 10 大类别），并在严格无未来信息前提下执行全维因子评估：
  - 3 个预测周期：8h / 24h / 72h（IC Decay）
  - Train/Val (2023–2024) vs Pre-Registered Walk-Forward OOS (2025–2026)
  - 指标：Mean Rank IC、年化 ICIR、IC 胜率、5 分组单调性、因子自换手率、相关系数矩阵、
    分年份与高/低波动市场状态稳定性、以及 Benjamini-Hochberg (FDR) 多重假设检验校正。
  - 严格保留全部无效与负向因子，禁止仅展示最优因子。

输出：
  - reports/FACTOR_DICTIONARY.md
  - reports/ALPHA_RESEARCH_REPORT.md
  - reports/figures/research_01_factor_ic_decay.png

用法（在 perp-funding-factors 目录下）：
  python -m src.research.alpha_research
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
from scipy import stats

DB = os.environ.get("WAREHOUSE", "data/warehouse.duckdb")
DICT_MD = "reports/FACTOR_DICTIONARY.md"
REPORT_MD = "reports/ALPHA_RESEARCH_REPORT.md"
FIG_PATH = "reports/figures/research_01_factor_ic_decay.png"

FACTOR_SPECS = [
    # (name, category, sign, formula_desc, econ_logic, source)
    ("mom_1d", "Momentum", 1.0, "close / close(t-3) - 1", "短期 24h 趋势延续", "klines_8h"),
    ("mom_3d", "Momentum", 1.0, "close / close(t-9) - 1", "中期 3 天动量延续", "klines_8h"),
    ("mom_7d", "Momentum", 1.0, "close / close(t-21) - 1", "周度趋势延续", "klines_8h"),
    ("mom_30d", "Momentum", 1.0, "close / close(t-90) - 1", "月度趋势延续", "klines_8h"),
    ("rev_8h", "Reversal", -1.0, "-(close / close(t-1) - 1)", "8h 短期过度反应反转", "klines_8h"),
    ("rev_24h", "Reversal", -1.0, "-(close / close(t-3) - 1)", "24h 短期超跌反弹/超涨回落", "klines_8h"),
    ("funding_level", "Funding", -1.0, "-funding_8h_sum", "做多低费率/做空高费率（拥挤反转+资金费收益）", "funding"),
    ("funding_z30", "Funding", -1.0, "-funding_zscore_30d", "资金费相对 30d 常态极端偏离反转", "funding"),
    ("funding_delta", "Funding", -1.0, "-(funding_8h_sum - lag_funding_8h)", "资金费边际跳升反转", "funding"),
    ("prem_level", "Premium", -1.0, "-prem_close", "永续相对现货基差均值回归", "premium_8h"),
    ("prem_z30", "Premium", -1.0, "-basis_zscore_30d", "基差 30d Z-Score 均值回归", "premium_8h"),
    ("prem_delta", "Premium", -1.0, "-(prem_close - lag_prem_close)", "基差边际扩大反转", "premium_8h"),
    ("oi_chg_8h", "Open Interest", -1.0, "-oi_change_8h", "短期持仓激增后的去杠杆反转", "metrics_5m"),
    ("oi_price_interact", "Open Interest", 1.0, "oi_change_8h * sign(ret_8h)", "量价齐升/持仓配合趋势确认", "metrics_5m+klines_8h"),
    ("oi_z30", "Open Interest", -1.0, "-oi_change_zscore_30d", "持仓增速极端拥挤反转", "metrics_5m"),
    ("vol_shock_7d_30d", "Volume", 1.0, "vol_ratio_7d_30d", "成交额放量关注度溢价", "klines_8h"),
    ("taker_imbalance", "Volume", 1.0, "taker_buy_ratio - 0.5", "主动买盘净占比订单流延续", "klines_8h"),
    ("low_vol_7d", "Volatility", -1.0, "-rv_7d_ann", "低波动率异象（规避高波爆雷币）", "klines_8h"),
    ("bar_range_rev", "Volatility", -1.0, "-bar_range_8h", "极端插针振幅后的稳定性溢价", "klines_8h"),
    ("smart_money_div", "Crowding", 1.0, "smart_money_divergence", "大户持仓多空比相对散户背离（跟随聪明钱）", "metrics_5m"),
    ("crowding_oi_vol", "Crowding", -1.0, "-oi_to_vol_ratio", "高杠杆拥挤度/低成交承接风险折价", "metrics_5m+klines_8h"),
    ("liq_rank", "Liquidity", 1.0, "pit_vol_rank", "大市值高流动性防守溢价", "klines_8h"),
    ("rel_str_btc_24h", "Relative Strength", -1.0, "-(ret_24h - btc_ret_24h)", "相对 BTC 短期超额涨幅反转", "klines_8h"),
    ("rel_str_btc_7d", "Relative Strength", 1.0, "ret_7d - btc_ret_7d", "相对 BTC 周度相对强弱延续", "klines_8h"),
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


def bh_fdr(pvals: np.ndarray) -> np.ndarray:
    """Benjamini-Hochberg FDR 多重假设检验校正 q-value。"""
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


def build_factor_panel(con: duckdb.DuckDBPyConnection) -> pd.DataFrame:
    """在 DuckDB 中严格按 Point-in-Time 构造全部 24 个候选因子及 8h/24h/72h 前向含资金费净收益。"""
    return con.execute("""
    WITH base AS (
        SELECT
            p.symbol,
            p.open_time,
            p.decision_time,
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
            p.is_fwd_8h_complete,
            p.is_label_complete,
            -- 严格向后历史收盘价（精确时间戳自连接防跨缺口）
            k_m3.close  AS close_m3,
            k_m9.close  AS close_m9,
            k_m21.close AS close_m21,
            k_m90.close AS close_m90,
            -- 严格前向 72h (+9 bars) 收盘价（仅用于评估衰减）
            k_p9.close  AS close_p9,
            -- 前一期资金费与基差（用于边际变化因子）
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
        SELECT
            open_time,
            close / NULLIF(close_m3, 0) - 1.0  AS btc_ret_24h,
            close / NULLIF(close_m21, 0) - 1.0 AS btc_ret_7d,
            rv_7d_ann AS btc_rv_7d
        FROM base
        WHERE symbol = 'BTCUSDT'
    )
    SELECT
        b.symbol,
        b.decision_time,
        EXTRACT(YEAR FROM b.decision_time) AS year,
        bt.btc_rv_7d,
        -- 3 个预测周期目标收益（8h 扣除下期资金费；24h 与 72h 为价格总收益）
        CASE WHEN b.is_fwd_8h_complete THEN b.fwd_ret_8h - COALESCE(b.fwd_funding_8h, 0.0) ELSE NULL END AS y_8h,
        CASE WHEN b.is_label_complete  THEN b.fwd_ret_24h ELSE NULL END AS y_24h,
        CASE WHEN b.close_p9 > 0 AND b.close > 0 THEN b.close_p9 / b.close - 1.0 ELSE NULL END AS y_72h,

        -- 24 个标准化方向后的候选因子（越大代表预期做多信号越强）
        (b.close / NULLIF(b.close_m3, 0) - 1.0)                 AS mom_1d,
        (b.close / NULLIF(b.close_m9, 0) - 1.0)                 AS mom_3d,
        (b.close / NULLIF(b.close_m21, 0) - 1.0)                AS mom_7d,
        (b.close / NULLIF(b.close_m90, 0) - 1.0)                AS mom_30d,
        -b.ret_8h                                               AS rev_8h,
        -(b.close / NULLIF(b.close_m3, 0) - 1.0)                AS rev_24h,
        -b.funding_8h_sum                                       AS funding_level,
        -b.funding_zscore_30d                                   AS funding_z30,
        -(b.funding_8h_sum - b.lag_funding)                     AS funding_delta,
        -b.prem_close                                           AS prem_level,
        -b.basis_zscore_30d                                     AS prem_z30,
        -(b.prem_close - b.lag_prem)                            AS prem_delta,
        -b.oi_change_8h                                         AS oi_chg_8h,
        b.oi_change_8h * SIGN(b.ret_8h)                         AS oi_price_interact,
        -b.oi_change_zscore_30d                                 AS oi_z30,
        b.vol_ratio_7d_30d                                      AS vol_shock_7d_30d,
        b.taker_buy_ratio - 0.5                                 AS taker_imbalance,
        -b.rv_7d_ann                                            AS low_vol_7d,
        -b.bar_range_8h                                         AS bar_range_rev,
        b.smart_money_divergence                                AS smart_money_div,
        -b.oi_to_vol_ratio                                      AS crowding_oi_vol,
        b.pit_vol_rank                                          AS liq_rank,
        -((b.close / NULLIF(b.close_m3, 0) - 1.0) - bt.btc_ret_24h)  AS rel_str_btc_24h,
        ((b.close / NULLIF(b.close_m21, 0) - 1.0) - bt.btc_ret_7d)   AS rel_str_btc_7d
    FROM base b
    LEFT JOIN btc bt USING (open_time)
    """).df()


def eval_single_factor(df: pd.DataFrame, fname: str) -> dict:
    sub = df[["decision_time", "symbol", "year", "btc_rv_7d", fname, "y_8h", "y_24h", "y_72h"]].dropna(subset=[fname])
    ann = 3.0 * 365.0

    def ic_series(frame: pd.DataFrame, ycol: str) -> pd.Series:
        s = frame.dropna(subset=[ycol])
        if s.empty:
            return pd.Series(dtype=float)
        # 快速向量化截面秩相关（按 decision_time 分组）
        r_x = s.groupby("decision_time")[fname].rank()
        r_y = s.groupby("decision_time")[ycol].rank()
        tmp = pd.DataFrame({"t": s["decision_time"].reset_index(drop=True), "rx": r_x.to_numpy(), "ry": r_y.to_numpy()})
        cnt = tmp.groupby("t")["rx"].transform("count")
        tmp = tmp[cnt >= 15]
        if tmp.empty:
            return pd.Series(dtype=float)
        mx = tmp.groupby("t")["rx"].transform("mean")
        my = tmp.groupby("t")["ry"].transform("mean")
        dx = tmp["rx"] - mx
        dy = tmp["ry"] - my
        cov = (dx * dy).groupby(tmp["t"]).sum()
        den = np.sqrt((dx * dx).groupby(tmp["t"]).sum() * (dy * dy).groupby(tmp["t"]).sum())
        out = (cov / den.replace(0, np.nan)).dropna()
        out.index = pd.to_datetime(out.index, utc=True)
        return out

    ic8 = ic_series(sub, "y_8h")
    ic24 = ic_series(sub, "y_24h")
    ic72 = ic_series(sub, "y_72h")

    # Train/Val (<=2024) vs Walk-Forward OOS (>=2025)
    ic24_tr = ic24[ic24.index < pd.Timestamp("2025-01-01", tz="UTC")]
    ic24_te = ic24[ic24.index >= pd.Timestamp("2025-01-01", tz="UTC")]

    # 高/低波动市场状态（按 BTC 7d 实现波动率中位数切分）
    med_vol = sub["btc_rv_7d"].median()
    ic24_hivol = ic_series(sub[sub["btc_rv_7d"] >= med_vol], "y_24h")
    ic24_lovol = ic_series(sub[sub["btc_rv_7d"] < med_vol], "y_24h")

    # 5 分组单调性（基于 24h 收益，计算 Q5 - Q1 与 5 组均值单调 Spearman 相关）
    s24 = sub.dropna(subset=["y_24h"]).copy()
    s24["pct"] = s24.groupby("decision_time")[fname].rank(pct=True)
    s24["q"] = np.ceil(s24["pct"] * 5).clip(1, 5).astype(int)
    q_means = s24.groupby("q")["y_24h"].mean()
    mono = float(pd.Series(range(1, 6)).corr(q_means.reindex([1, 2, 3, 4, 5]).reset_index(drop=True), method="spearman")) if len(q_means) == 5 else np.nan
    q5_q1_bps = float((q_means.get(5, np.nan) - q_means.get(1, np.nan)) * 10000)

    # 因子 Top 20% 成员每 8h 自换手率（1 - 相邻期交集占比）
    s_top = sub.copy()
    s_top["pct"] = s_top.groupby("decision_time")[fname].rank(pct=True)
    top_sets = s_top[s_top["pct"] >= 0.8].groupby("decision_time")["symbol"].apply(set)
    turns = []
    prev_s = None
    for cur_s in top_sets:
        if prev_s is not None and len(cur_s) > 0:
            turns.append(1.0 - len(cur_s & prev_s) / max(len(cur_s), 1))
        prev_s = cur_s
    avg_turn = float(np.mean(turns)) if turns else np.nan

    # Newey-West / 简易 t 检验（24h 重叠 3 期，用有效独立样本数 n/3 做保守 t-stat 与 p-value！）
    n_eff = max(1.0, len(ic24) / 3.0)
    t_stat = (ic24.mean() / (ic24.std() / np.sqrt(n_eff))) if len(ic24) > 10 and ic24.std() > 0 else 0.0
    p_val = float(2.0 * (1.0 - stats.t.cdf(abs(t_stat), df=max(1, int(n_eff) - 1))))

    return {
        "factor": fname,
        "coverage_pct": round(100.0 * len(sub) / max(len(df), 1), 1),
        "ic_8h": round(float(ic8.mean()), 4) if len(ic8) else np.nan,
        "ic_24h": round(float(ic24.mean()), 4) if len(ic24) else np.nan,
        "ic_72h": round(float(ic72.mean()), 4) if len(ic72) else np.nan,
        "icir_24h_ann": round(float((ic24.mean() / ic24.std()) * np.sqrt(365.0)), 2) if len(ic24) > 5 and ic24.std() > 0 else 0.0,
        "ic_win_24h": round(float((ic24 > 0).mean()), 3) if len(ic24) else np.nan,
        "ic_24h_train_23_24": round(float(ic24_tr.mean()), 4) if len(ic24_tr) else np.nan,
        "ic_24h_oos_25_26": round(float(ic24_te.mean()), 4) if len(ic24_te) else np.nan,
        "ic_hivol": round(float(ic24_hivol.mean()), 4) if len(ic24_hivol) else np.nan,
        "ic_lovol": round(float(ic24_lovol.mean()), 4) if len(ic24_lovol) else np.nan,
        "q5_q1_24h_bps": round(q5_q1_bps, 2),
        "q_monotonicity": round(mono, 2),
        "top20_turn_8h": round(avg_turn, 3),
        "t_stat_adj": round(float(t_stat), 2),
        "p_value": p_val,
    }


def main() -> int:
    os.makedirs("reports/figures", exist_ok=True)
    con = duckdb.connect(DB, read_only=True)
    try:
        df = build_factor_panel(con)
    finally:
        con.close()
    df["decision_time"] = pd.to_datetime(df["decision_time"], utc=True)

    # 1) 输出 FACTOR_DICTIONARY.md
    dict_lines = [
        "# 候选量化因子字典 (`FACTOR_DICTIONARY.md` — 24 个 Point-in-Time 因子)",
        "",
        "所有因子均在 `decision_time = open_time + 8h` 使用严格向后历史数据计算，零未来函数泄露；缺失值保留 `NULL` 不做跨币种插补。",
        "",
        "| 因子名 | 类别 | 方向 | 数学公式 | 金融逻辑 | 数据来源 |",
        "|---|---|---|---|---|---|",
    ]
    for name, cat, sign, formula, logic, src in FACTOR_SPECS:
        dict_lines.append(f"| `{name}` | {cat} | {'正向' if sign > 0 else '反向'} | `{formula}` | {logic} | `{src}` |")
    with open(DICT_MD, "w", encoding="utf-8") as f:
        f.write("\n".join(dict_lines) + "\n")

    # 2) 评估全部 24 个因子（保留无效与负向因子！）
    rows = []
    for name, cat, *_ in FACTOR_SPECS:
        res = eval_single_factor(df, name)
        res["category"] = cat
        rows.append(res)
    res_df = pd.DataFrame(rows)
    res_df["fdr_q_value"] = np.round(bh_fdr(res_df["p_value"].fillna(1.0).values), 4)
    res_df["p_value"] = np.round(res_df["p_value"], 4)
    res_df["sig_fdr_5pct"] = res_df["fdr_q_value"] < 0.05
    res_df = res_df.sort_values("ic_24h_train_23_24", ascending=False)

    # 因子相关性矩阵（Top 10 Train/Val 因子）
    top10_names = res_df["factor"].head(10).tolist()
    corr_df = df[top10_names].corr(method="spearman").round(2)

    # 绘图：Top 12 因子 8h / 24h / 72h IC 衰减对比 + Train vs OOS 稳定性
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(12, 4.8), dpi=150)
    top12 = res_df.head(12).iloc[::-1]
    y = np.arange(len(top12))
    h = 0.25
    ax1.barh(y + h, top12["ic_8h"], height=h, label="8h IC")
    ax1.barh(y, top12["ic_24h"], height=h, label="24h IC")
    ax1.barh(y - h, top12["ic_72h"], height=h, label="72h IC")
    ax1.set_yticks(y)
    ax1.set_yticklabels(top12["factor"], fontsize=8)
    ax1.axvline(0, color="black", lw=0.8)
    ax1.set_title("Top 12 Factors: Multi-Horizon IC Decay (8h / 24h / 72h)")
    ax1.legend(fontsize=8)

    ax2.scatter(res_df["ic_24h_train_23_24"], res_df["ic_24h_oos_25_26"], c=res_df["sig_fdr_5pct"].map({True: "#d62728", False: "#7f7f7f"}))
    for _, r in res_df.iterrows():
        if abs(r["ic_24h_train_23_24"]) > 0.015 or abs(r["ic_24h_oos_25_26"]) > 0.015:
            ax2.annotate(r["factor"], (r["ic_24h_train_23_24"], r["ic_24h_oos_25_26"]), fontsize=7)
    ax2.axhline(0, color="gray", ls="--", lw=0.8)
    ax2.axvline(0, color="gray", ls="--", lw=0.8)
    ax2.set_xlabel("Train/Val 24h Rank IC (2023–2024)")
    ax2.set_ylabel("Walk-Forward OOS 24h Rank IC (2025–2026)")
    ax2.set_title("Factor Stability: Train/Val vs. Walk-Forward OOS (Red = FDR < 5%)")
    fig.tight_layout()
    fig.savefig(FIG_PATH)
    plt.close(fig)

    cols_show = [
        "factor", "category", "coverage_pct", "ic_8h", "ic_24h", "ic_72h",
        "icir_24h_ann", "ic_win_24h", "ic_24h_train_23_24", "ic_24h_oos_25_26",
        "q5_q1_24h_bps", "q_monotonicity", "top20_turn_8h", "t_stat_adj", "fdr_q_value", "sig_fdr_5pct",
    ]
    n_sig = int(res_df["sig_fdr_5pct"].sum())
    n_oos_pos = int(((res_df["ic_24h_train_23_24"] > 0) & (res_df["ic_24h_oos_25_26"] > 0)).sum())

    md = [
        "# 量化因子系统研究报告 (`ALPHA_RESEARCH_REPORT.md` — 24 因子全量评估)",
        "",
        f"- 对应源代码：`src/research/alpha_research.py`（样本规模：`{len(df):,}` 条 Point-in-Time 流动性前 50% 记录，覆盖 2023–2026-10）",
        "- **多重假设检验与诚实披露**：24h 预测窗口在 8h 频率下存在 3 期重叠，采用保守有效独立样本数 $N_{\\text{eff}} = N / 3$ 计算调整后 t 统计量与 **Benjamini–Hochberg FDR q-value**；**严格保留全部无效及负向因子**。",
        f"- **核心统计发现**：24 个候选因子中，通过 5% FDR 显著性检验的有 **{n_sig} 个**；在 Train/Val (2023–2024) 与 Walk-Forward OOS (2025–2026) 均保持同向正 IC 的有 **{n_oos_pos} 个**。",
        "",
        "## 1. 24 个候选因子全量评估表（按 Train/Val 24h IC 排序，禁止事后按测试集筛选）",
        "",
        _df_to_md(res_df[cols_show]),
        "",
        "![因子多周期衰减与样本外稳定性](figures/research_01_factor_ic_decay.png)",
        "",
        "## 2. 市场状态稳健性（高波动 vs 低波动 BTC 环境，24h Rank IC）",
        "",
        _df_to_md(res_df[["factor", "category", "ic_hivol", "ic_lovol", "ic_24h_train_23_24", "ic_24h_oos_25_26"]].head(12)),
        "",
        "## 3. Top 10 因子 Spearman 相关性矩阵（识别重复因子与正交化依据）",
        "",
        _df_to_md(corr_df.reset_index().rename(columns={"index": "factor"})),
        "",
    ]
    with open(REPORT_MD, "w", encoding="utf-8") as f:
        f.write("\n".join(md) + "\n")
    print(f"已生成：{DICT_MD} 与 {REPORT_MD}")
    print(res_df[["factor", "ic_8h", "ic_24h", "ic_72h", "ic_24h_train_23_24", "ic_24h_oos_25_26", "fdr_q_value", "top20_turn_8h"]].head(12).to_string(index=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
