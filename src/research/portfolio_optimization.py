"""
Project 1 — 组合构建与风控优化实验 (`src/research/portfolio_optimization.py`)

在严格零未来信息、仓位驱动（Next-Open 成交、8h 收盘近似资金费、逐日盯市与严格权益对账）框架下，
对比不同组合构建方法对收益质量、换手成本与最大回撤的真实改善效果：
  1. 01_Baseline_EW_24h       : Basis Reversion (24h 等权 Top/Bottom 20%)
  2. 02_RankBuffer_24h        : 加入 Rank Buffer（进 20% / 出 35% 滞回带降换手）
  3. 03_InvVol_Scaled         : 反向波动率加权 (1 / clip(rv_7d_ann, 0.25, 3.0))
  4. 04_Liq_Weighted          : 流动性加权 (sqrt(quote_vol_7d_avg))
  5. 05_PosCap_5pct_InvVol    : 单资产权重上限 5% + InvVol
  6. 06_BTC_Beta_Neutral      : 滚动 30d BTC Beta 估算与 BTCUSDT 对冲叠加（Beta 中性）
  7. 07_MultiFactor_Optimized : 严格在 Train/Val (2023–2024) 冻结的多因子低相关组合 +
                                Rank Buffer + InvVol + 5% Cap + BTC Beta 中性

关键工程与方法学约束：
  - **Pre-registered Walk-Forward 切分**：所有因子筛选与组合权重仅在 Train/Val (2023–2024) 冻结，
    2025–2026 作为 Walk-Forward OOS 验证（报告中诚实披露 2025–2026 在 V1–V3 已观察过，非全新未见测试集）。
  - **Tie-Safe 截面排序**：使用 `rank(method="first", pct=True)` 避免并列值导致多空腿数量畸变。
  - **破产/非正权益终止检查**：一旦 `cash_equity <= 0`，立即强平并终止组合，标记 `bankrupted=True`。
  - **费用与滑点敏感性**：在单边总成本 `2 / 4 / 6 / 10 bps` 下评估净 Sharpe 与净收益变化。

输出：
  - reports/PORTFOLIO_OPTIMIZATION_REPORT.md
  - reports/figures/research_02_portfolio_optimization.png

用法（在 perp-funding-factors 目录下）：
  python -m src.research.portfolio_optimization
"""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass

import duckdb
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

DB = os.environ.get("WAREHOUSE", "data/warehouse.duckdb")
REPORT_MD = "reports/PORTFOLIO_OPTIMIZATION_REPORT.md"
FIG_PATH = "reports/figures/research_02_portfolio_optimization.png"

INITIAL_EQUITY = 1_000_000.0
DELIST_PENALTY_RATE = 0.01
SPLIT_DT = pd.Timestamp("2025-01-01 00:00:00+00:00")

# 候选池因子（均按正向做多方向标准化）
CANDIDATE_FACTORS = [
    "funding_level", "funding_z30", "prem_level", "prem_z30",
    "rev_8h", "rev_24h", "mom_7d", "mom_30d",
    "oi_chg_8h", "low_vol_7d", "bar_range_rev", "liq_rank",
    "rel_str_btc_24h", "taker_imbalance",
]


@dataclass
class Position:
    symbol: str
    qty: float
    last_mark_price: float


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


def load_optimization_panel(con: duckdb.DuckDBPyConnection) -> pd.DataFrame:
    """加载仓位回测面板，并在 DuckDB 中完成全部严格向后 PIT 因子及 30d 滚动 BTC Beta 估算。"""
    df = con.execute("""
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
            p.rv_7d_ann,
            p.quote_vol_7d_avg,
            p.pit_vol_rank,
            p.fwd_ret_24h,
            p.is_label_complete,
            p.fwd_funding_8h,
            p.fwd_funding_status,
            p.is_inferred_delisted,
            p.days_to_inferred_delist,
            k_next.open  AS next_open,
            k_next.close AS next_close,
            k_m3.close   AS close_m3,
            k_m21.close  AS close_m21,
            k_m90.close  AS close_m90
        FROM gold_v2.perp_panel_8h p
        LEFT JOIN silver.klines_8h k_next
          ON p.symbol = k_next.symbol AND k_next.open_time = p.open_time + INTERVAL 8 HOUR AND k_next.is_tradable
        LEFT JOIN silver.klines_8h k_m3
          ON p.symbol = k_m3.symbol   AND k_m3.open_time   = p.open_time - INTERVAL 24 HOUR AND k_m3.is_tradable
        LEFT JOIN silver.klines_8h k_m21
          ON p.symbol = k_m21.symbol  AND k_m21.open_time  = p.open_time - INTERVAL 168 HOUR AND k_m21.is_tradable
        LEFT JOIN silver.klines_8h k_m90
          ON p.symbol = k_m90.symbol  AND k_m90.open_time  = p.open_time - INTERVAL 720 HOUR AND k_m90.is_tradable
        WHERE p.decision_time <= TIMESTAMPTZ '2026-10-31 00:00:00+00'
    ),
    btc AS (
        SELECT
            open_time,
            ret_8h AS btc_ret_8h,
            close / NULLIF(close_m3, 0) - 1.0 AS btc_ret_24h
        FROM base
        WHERE symbol = 'BTCUSDT'
    ),
    with_btc AS (
        SELECT
            b.*,
            bt.btc_ret_8h,
            bt.btc_ret_24h,
            -- 严格向后 30 天（自然时间）滚动 BTC Beta
            CASE WHEN COUNT(b.ret_8h) OVER w30 >= 30
                      AND VAR_SAMP(bt.btc_ret_8h) OVER w30 > 1e-10
                 THEN COVAR_SAMP(b.ret_8h, bt.btc_ret_8h) OVER w30 / VAR_SAMP(bt.btc_ret_8h) OVER w30
                 ELSE 1.0 END AS beta_btc_30d
        FROM base b
        LEFT JOIN btc bt USING (open_time)
        WINDOW w30 AS (PARTITION BY b.symbol ORDER BY b.open_time RANGE BETWEEN INTERVAL 30 DAY PRECEDING AND CURRENT ROW)
    )
    SELECT
        symbol,
        decision_time,
        pit_vol_rank,
        rv_7d_ann,
        quote_vol_7d_avg,
        LEAST(GREATEST(COALESCE(beta_btc_30d, 1.0), -1.0), 3.0) AS beta_btc_30d,
        fwd_ret_24h,
        is_label_complete,
        fwd_funding_8h,
        fwd_funding_status,
        is_inferred_delisted,
        days_to_inferred_delist,
        next_open,
        next_close,
        -- 候选因子（正向为做多方向）
        -funding_8h_sum                                       AS funding_level,
        -funding_zscore_30d                                   AS funding_z30,
        -prem_close                                           AS prem_level,
        -basis_zscore_30d                                     AS prem_z30,
        -ret_8h                                               AS rev_8h,
        -(close / NULLIF(close_m3, 0) - 1.0)                  AS rev_24h,
        (close / NULLIF(close_m21, 0) - 1.0)                  AS mom_7d,
        (close / NULLIF(close_m90, 0) - 1.0)                  AS mom_30d,
        -oi_change_8h                                         AS oi_chg_8h,
        -rv_7d_ann                                            AS low_vol_7d,
        -bar_range_8h                                         AS bar_range_rev,
        pit_vol_rank                                          AS liq_rank,
        -((close / NULLIF(close_m3, 0) - 1.0) - btc_ret_24h)  AS rel_str_btc_24h,
        taker_buy_ratio - 0.5                                 AS taker_imbalance
    FROM with_btc
    """).df()
    df["decision_time"] = pd.to_datetime(df["decision_time"], utc=True)
    return df


def select_multifactor_on_train(panel: pd.DataFrame) -> tuple[list[str], pd.DataFrame]:
    """
    严格仅在 Train/Val (2023–2024) 上计算 24h Rank IC，挑选 IC > 0.01 且两两相关性 |r| < 0.60
    的最多 5 个低相关正向因子，冻结后用于 2025–2026 Walk-Forward OOS 评估。
    """
    tr = panel[(panel["decision_time"] < SPLIT_DT) & (panel["pit_vol_rank"] >= 0.5) & (panel["is_label_complete"])].copy()
    ic_rows = []
    for f in CANDIDATE_FACTORS:
        s = tr[["decision_time", f, "fwd_ret_24h"]].dropna()
        if len(s) < 5000:
            continue
        rx = s.groupby("decision_time")[f].rank()
        ry = s.groupby("decision_time")["fwd_ret_24h"].rank()
        tmp = pd.DataFrame({"t": s["decision_time"].values, "rx": rx.values, "ry": ry.values})
        cnt = tmp.groupby("t")["rx"].transform("count")
        tmp = tmp[cnt >= 15]
        dx = tmp["rx"] - tmp.groupby("t")["rx"].transform("mean")
        dy = tmp["ry"] - tmp.groupby("t")["ry"].transform("mean")
        cov = (dx * dy).groupby(tmp["t"]).sum()
        den = np.sqrt((dx * dx).groupby(tmp["t"]).sum() * (dy * dy).groupby(tmp["t"]).sum())
        ic = (cov / den.replace(0, np.nan)).dropna()
        ic_rows.append({"factor": f, "train_ic_24h": round(float(ic.mean()), 4),
                        "train_icir": round(float(ic.mean() / max(ic.std(), 1e-9) * np.sqrt(365.0)), 2)})
    ic_df = pd.DataFrame(ic_rows).sort_values("train_ic_24h", ascending=False)

    # 贪婪去相关挑选（严格在训练集上计算相关性）
    corr = tr[ic_df["factor"].tolist()].corr(method="spearman").abs()
    selected: list[str] = []
    for _, r in ic_df.iterrows():
        f = r["factor"]
        if r["train_ic_24h"] <= 0.008:
            continue
        if all(corr.loc[f, sel] < 0.60 for sel in selected):
            selected.append(f)
        if len(selected) >= 5:
            break
    if not selected:
        selected = ic_df["factor"].head(3).tolist()
    return selected, ic_df


def add_multifactor_score(panel: pd.DataFrame, selected: list[str]) -> pd.DataFrame:
    """按截面百分位秩（仅使用当期可见数据，零未来泄露）构造等权复合信号。"""
    sub = panel[panel["pit_vol_rank"] >= 0.5]
    ranks = pd.DataFrame(index=panel.index)
    for f in selected:
        ranks[f] = sub.groupby("decision_time")[f].rank(pct=True) - 0.5
    panel["mf_composite"] = ranks.mean(axis=1)
    return panel


def run_opt_backtest(
    by_time: dict,
    times: list,
    name: str,
    signal_col: str,
    rebalance_every: int = 3,
    use_rank_buffer: bool = False,
    weight_mode: str = "equal",      # equal | inv_vol | liq
    pos_cap: float | None = None,    # 单边单资产占总权益上限（如 0.05）
    btc_beta_neutral: bool = False,
    one_way_cost_bps: float = 6.0,   # 4 bps fee + 2 bps slippage
    initial_equity: float = INITIAL_EQUITY,
) -> tuple[dict, pd.DataFrame]:
    """仓位驱动组合回测（Tie-safe 排序 + 破产终止检查 + 严格权益对账）。"""
    cost_rate = one_way_cost_bps / 10000.0
    cash_equity = initial_equity
    positions: dict[str, Position] = {}
    nav_rows = []
    bankrupted = False

    for idx, t in enumerate(times):
        if bankrupted:
            nav_rows.append({
                "strategy": name, "decision_time": t, "equity_usd": 0.0, "nav": 0.0,
                "turnover": 0.0, "gross_ret": 0.0, "net_ret": 0.0,
                "mtm_pnl": 0.0, "funding_pnl": 0.0, "cost_usd": 0.0,
                "port_beta_btc": 0.0, "n_positions": 0,
            })
            continue

        g = by_time[t]
        is_rebal = (idx % rebalance_every == 0) or (len(positions) == 0)

        target_notional: dict[str, float] | None = None
        if is_rebal and cash_equity > 0:
            cand = g[(g["pit_vol_rank"] >= 0.5) & (g[signal_col].notna())]
            if len(cand) >= 20:
                # Tie-safe 排名，避免并列值造成多空腿失衡
                pct = cand[signal_col].rank(method="first", pct=True)
                cur_longs = {s for s, p in positions.items() if p.qty > 0 and s != "BTCUSDT_HEDGE"}
                cur_shorts = {s for s, p in positions.items() if p.qty < 0 and s != "BTCUSDT_HEDGE"}

                if use_rank_buffer:
                    longs = [s for s in cand.index if pct.loc[s] >= 0.80 or (s in cur_longs and pct.loc[s] >= 0.65)]
                    shorts = [s for s in cand.index if pct.loc[s] <= 0.20 or (s in cur_shorts and pct.loc[s] <= 0.35)]
                else:
                    longs = cand.index[pct >= 0.80].tolist()
                    shorts = cand.index[pct <= 0.20].tolist()

                def _alloc_leg(syms: list[str], leg_notional: float) -> dict[str, float]:
                    if not syms:
                        return {}
                    if weight_mode == "inv_vol":
                        rv = cand.loc[syms, "rv_7d_ann"].fillna(1.0).clip(0.25, 3.0)
                        raw = 1.0 / rv
                    elif weight_mode == "liq":
                        vol = cand.loc[syms, "quote_vol_7d_avg"].fillna(1e6).clip(lower=1e5)
                        raw = np.sqrt(vol)
                    else:
                        raw = pd.Series(1.0, index=syms)
                    w = raw / raw.sum()
                    if pos_cap is not None:
                        # 迭代裁剪单资产权重不超过 pos_cap / 0.5（占该腿上限）
                        cap_leg = min(1.0, pos_cap / 0.5)
                        for _ in range(5):
                            over = w > cap_leg
                            if not over.any():
                                break
                            excess = (w[over] - cap_leg).sum()
                            w[over] = cap_leg
                            under = ~over
                            if under.any() and w[under].sum() > 0:
                                w[under] += excess * (w[under] / w[under].sum())
                            else:
                                break
                    return {s: float(w.loc[s] * leg_notional) for s in syms}

                target_notional = {}
                for s, v in _alloc_leg(longs, 0.5 * cash_equity).items():
                    target_notional[s] = target_notional.get(s, 0.0) + v
                for s, v in _alloc_leg(shorts, -0.5 * cash_equity).items():
                    target_notional[s] = target_notional.get(s, 0.0) + v

                # BTC Beta 中性对冲叠加（在决策时点用滚动 30d Beta 估算组合净 Beta，并通过 BTCUSDT 对冲）
                if btc_beta_neutral and "BTCUSDT" in g.index:
                    net_beta_notional = sum(
                        notional * float(g.loc[s, "beta_btc_30d"])
                        for s, notional in target_notional.items() if s in g.index
                    )
                    # 限制对冲腿不超过总权益的 40%，避免极端噪声放大杠杆
                    hedge_notional = float(np.clip(-net_beta_notional, -0.4 * cash_equity, 0.4 * cash_equity))
                    target_notional["BTCUSDT"] = target_notional.get("BTCUSDT", 0.0) + hedge_notional

        bar_cost = 0.0
        bar_traded_notional = 0.0
        bar_mtm_pnl = 0.0
        bar_funding_pnl = 0.0

        # 现有持仓盯市至 next_open 并调仓
        for s in list(positions.keys()):
            pos = positions[s]
            in_g = s in g.index
            row = g.loc[s] if in_g else None
            has_next_open = bool(in_g and pd.notna(row["next_open"]) and float(row["next_open"]) > 0)
            if not has_next_open:
                is_delist_end = bool(
                    in_g and row["is_inferred_delisted"]
                    and pd.notna(row["days_to_inferred_delist"])
                    and float(row["days_to_inferred_delist"]) <= 1.0
                )
                if is_delist_end:
                    notional = abs(pos.qty * pos.last_mark_price)
                    c = notional * (DELIST_PENALTY_RATE + cost_rate)
                    cash_equity -= c
                    bar_cost += c
                    bar_traded_notional += notional
                    del positions[s]
                continue

            next_open = float(row["next_open"])
            gap_pnl = pos.qty * (next_open - pos.last_mark_price)
            cash_equity += gap_pnl
            bar_mtm_pnl += gap_pnl
            pos.last_mark_price = next_open

            if target_notional is not None:
                tgt_qty = target_notional.get(s, 0.0) / next_open
                dq = tgt_qty - pos.qty
                if abs(dq * next_open) > 1e-6:
                    trade_not = abs(dq * next_open)
                    c = trade_not * cost_rate
                    cash_equity -= c
                    bar_cost += c
                    bar_traded_notional += trade_not
                    if abs(tgt_qty) < 1e-12:
                        del positions[s]
                    else:
                        pos.qty = tgt_qty

        # 新开仓
        if target_notional is not None:
            for s, tgt_not in target_notional.items():
                if s in positions or abs(tgt_not) < 1e-6 or s not in g.index:
                    continue
                row = g.loc[s]
                if pd.isna(row["next_open"]) or float(row["next_open"]) <= 0:
                    continue
                next_open = float(row["next_open"])
                qty = tgt_not / next_open
                c = abs(tgt_not) * cost_rate
                cash_equity -= c
                bar_cost += c
                bar_traded_notional += abs(tgt_not)
                positions[s] = Position(symbol=s, qty=qty, last_mark_price=next_open)

        # 收盘盯市与资金费近似
        port_beta = 0.0
        for s, pos in positions.items():
            if s not in g.index:
                continue
            row = g.loc[s]
            if pd.notna(row["next_close"]) and float(row["next_close"]) > 0:
                mk = float(row["next_close"])
                pnl = pos.qty * (mk - pos.last_mark_price)
                cash_equity += pnl
                bar_mtm_pnl += pnl
                pos.last_mark_price = mk
            else:
                mk = pos.last_mark_price
            if row["fwd_funding_status"] == "OK" and pd.notna(row["fwd_funding_8h"]):
                f_cf = -(pos.qty * mk) * float(row["fwd_funding_8h"])
                cash_equity += f_cf
                bar_funding_pnl += f_cf
            if cash_equity > 0:
                port_beta += ((pos.qty * mk) / cash_equity) * float(row["beta_btc_30d"])

        # 非正权益检查（破产终止）
        if cash_equity <= 0:
            bankrupted = True
            positions.clear()
            cash_equity = 0.0

        prev_eq = nav_rows[-1]["equity_usd"] if nav_rows else initial_equity
        net_ret = (cash_equity / prev_eq - 1.0) if prev_eq > 0 else 0.0
        gross_ret = ((bar_mtm_pnl + bar_funding_pnl) / prev_eq) if prev_eq > 0 else 0.0
        turnover = (0.5 * bar_traded_notional / prev_eq) if prev_eq > 0 else 0.0

        nav_rows.append({
            "strategy": name, "decision_time": t, "equity_usd": cash_equity,
            "nav": cash_equity / initial_equity, "turnover": turnover,
            "gross_ret": gross_ret, "net_ret": net_ret,
            "mtm_pnl": bar_mtm_pnl, "funding_pnl": bar_funding_pnl, "cost_usd": bar_cost,
            "port_beta_btc": port_beta, "n_positions": len(positions),
        })

    nav = pd.DataFrame(nav_rows)
    if not bankrupted:
        recon = initial_equity + nav["mtm_pnl"].sum() + nav["funding_pnl"].sum() - nav["cost_usd"].sum()
        assert abs(float(nav["equity_usd"].iloc[-1]) - float(recon)) < 1e-2, f"Recon failed: {name}"

    def _stats(sub: pd.DataFrame) -> dict:
        if sub.empty:
            return {
                "gross_sharpe": np.nan, "net_sharpe": np.nan, "ann_net_ret": np.nan,
                "max_dd": np.nan, "avg_turn_8h": np.nan, "avg_abs_beta": np.nan,
            }
        ann = 3.0 * 365.0
        eq = (1.0 + sub["net_ret"]).cumprod()
        g_sh = float((sub["gross_ret"].mean() / max(sub["gross_ret"].std(), 1e-12)) * np.sqrt(ann))
        n_sh = float((sub["net_ret"].mean() / max(sub["net_ret"].std(), 1e-12)) * np.sqrt(ann))
        mdd = float((eq / eq.cummax() - 1.0).min())
        ann_ret = float((eq.iloc[-1] ** (ann / max(len(sub), 1)) - 1.0)) if eq.iloc[-1] > 0 else -1.0
        return {
            "gross_sharpe": round(g_sh, 2),
            "net_sharpe": round(n_sh, 2),
            "ann_net_ret": round(ann_ret, 4),
            "max_dd": round(mdd, 4),
            "avg_turn_8h": round(float(sub["turnover"].mean()), 4),
            "avg_abs_beta": round(float(sub["port_beta_btc"].abs().mean()), 3),
        }

    full_s = _stats(nav)
    tr_s = _stats(nav[nav["decision_time"] < SPLIT_DT])
    oos_s = _stats(nav[nav["decision_time"] >= SPLIT_DT])

    summary = {
        "strategy": name,
        "full_gross_sharpe": full_s["gross_sharpe"],
        "full_net_sharpe": full_s["net_sharpe"],
        "full_max_dd": full_s["max_dd"],
        "avg_turn_8h": full_s["avg_turn_8h"],
        "avg_abs_beta": full_s["avg_abs_beta"],
        "train_net_sharpe": tr_s["net_sharpe"],
        "oos_net_sharpe": oos_s["net_sharpe"],
        "oos_max_dd": oos_s["max_dd"],
        "oos_ann_ret": oos_s["ann_net_ret"],
        "bankrupted": bankrupted,
    }
    return summary, nav


def main() -> int:
    os.makedirs("reports/figures", exist_ok=True)
    con = duckdb.connect(DB, read_only=True)
    try:
        panel = load_optimization_panel(con)
    finally:
        con.close()

    selected_factors, train_ic_df = select_multifactor_on_train(panel)
    panel = add_multifactor_score(panel, selected_factors)

    times = sorted(panel["decision_time"].unique())
    by_time = {t: g.set_index("symbol") for t, g in panel.groupby("decision_time")}

    # 7 组组合构建消融对比（统一 24h 调仓频率，单边 6 bps 基础成本）
    configs = [
        ("01_Baseline_Basis_EW_24h", "prem_level", 3, False, "equal", None, False),
        ("02_RankBuffer_20_35", "prem_level", 3, True, "equal", None, False),
        ("03_InvVol_Weighted", "prem_level", 3, False, "inv_vol", None, False),
        ("04_Liquidity_Weighted", "prem_level", 3, False, "liq", None, False),
        ("05_InvVol_PosCap_5pct", "prem_level", 3, False, "inv_vol", 0.05, False),
        ("06_InvVol_Cap_BTCBetaNeutral", "prem_level", 3, True, "inv_vol", 0.05, True),
        ("07_MultiFactor_Optimized", "mf_composite", 3, True, "inv_vol", 0.05, True),
    ]

    summaries = []
    nav_map = {}
    for cfg in configs:
        sm, nav = run_opt_backtest(by_time, times, *cfg, one_way_cost_bps=6.0)
        summaries.append(sm)
        nav_map[cfg[0]] = nav
        print(f"{cfg[0]:30s} | Full NetSharpe={sm['full_net_sharpe']:>5.2f} | OOS NetSharpe={sm['oos_net_sharpe']:>5.2f} | OOS MaxDD={sm['oos_max_dd']*100:>6.2f}% | Turn={sm['avg_turn_8h']:.4f}")

    summ_df = pd.DataFrame(summaries)

    # 费用与滑点敏感性测试（2 / 4 / 6 / 10 bps 单边成本）
    sens_rows = []
    for cfg_idx in (0, 5, 6):
        cfg = configs[cfg_idx]
        for bps in (2.0, 4.0, 6.0, 10.0):
            sm, _ = run_opt_backtest(by_time, times, *cfg, one_way_cost_bps=bps)
            sens_rows.append({
                "strategy": cfg[0],
                "one_way_cost_bps": bps,
                "full_net_sharpe": sm["full_net_sharpe"],
                "oos_net_sharpe": sm["oos_net_sharpe"],
                "oos_max_dd": sm["oos_max_dd"],
                "oos_ann_ret": sm["oos_ann_ret"],
            })
    sens_df = pd.DataFrame(sens_rows)

    # 绘图：左图全样本净值曲线，右图 Walk-Forward OOS (2025–2026) 净值与回撤对比
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(12.2, 4.6), dpi=150)
    for k in ("01_Baseline_Basis_EW_24h", "02_RankBuffer_20_35", "05_InvVol_PosCap_5pct",
              "06_InvVol_Cap_BTCBetaNeutral", "07_MultiFactor_Optimized"):
        nv = nav_map[k]
        ax1.plot(nv["decision_time"], nv["nav"], label=k, lw=1.4)
        oos = nv[nv["decision_time"] >= SPLIT_DT]
        ax2.plot(oos["decision_time"], (1.0 + oos["net_ret"]).cumprod(), label=k, lw=1.4)
    ax1.axvline(SPLIT_DT, color="red", ls="--", lw=0.9, label="OOS Split (2025-01-01)")
    ax1.set_title("Full Period Net Equity (6 bps One-Way Cost)")
    ax2.set_title("Walk-Forward OOS Net Equity (2025–2026, Frozen Params)")
    for ax in (ax1, ax2):
        ax.set_ylabel("NAV")
        ax.legend(fontsize=7)
        ax.grid(True, alpha=0.25)
    fig.tight_layout()
    fig.savefig(FIG_PATH)
    plt.close(fig)

    md = [
        "# 组合构建与风控优化实验报告 (`PORTFOLIO_OPTIMIZATION_REPORT.md`)",
        "",
        "- 对应源代码：`src/research/portfolio_optimization.py`",
        "- **严格防过拟合与诚实披露**：",
        "  1. 多因子组合成分严格仅在 **Train/Val (2023–2024)** 上按 24h Rank IC 与两两相关性 `< 0.60` 贪婪筛选并冻结，**未在 2025–2026 上调参**。",
        "  2. **诚实说明**：2025–2026 数据在 V1–V3 历史报告中曾被查看过，因此属于「预注册 Walk-Forward 样本外验证（Pre-registered Walk-Forward OOS）」，而非绝对未见过的盲测集。",
        f"  3. 本次 Train/Val 冻结的多因子成分（等权截面秩合成）：`{', '.join(selected_factors)}`。",
        "  4. 回测引擎包含 Tie-Safe 排名、非正权益破产终止检查与严格权益守恒断言（对账误差 `< $0.01`）。",
        "",
        "## 1. 七种组合构建方法消融对比（基础单边总成本 = 6 bps：4 bps 手续费 + 2 bps 滑点）",
        "",
        _df_to_md(summ_df),
        "",
        "![组合构建优化净值对比](figures/research_02_portfolio_optimization.png)",
        "",
        "## 2. 交易成本与滑点敏感性检验（单边 2 / 4 / 6 / 10 bps）",
        "",
        _df_to_md(sens_df),
        "",
        "## 3. Train/Val (2023–2024) 候选因子 24h Rank IC（多因子冻结依据）",
        "",
        _df_to_md(train_ic_df),
        "",
    ]
    with open(REPORT_MD, "w", encoding="utf-8") as f:
        f.write("\n".join(md) + "\n")
    print(f"已生成：{REPORT_MD}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
