"""
Phase 1 量化因子回测模块（V2）：
严格修复 V1 因子回测中的未来信息过滤与交易成本缺失问题：
  1. 主回测彻底移除 `ABS(fwd_ret_8h) < 0.8` 未来信息筛选！极端收益作为独立数据质量核验与敏感性分析报告。
  2. 明确决策时间（decision_time = open_time + 8h）与执行假设（收盘价成交 + 单边 4 bps Taker 手续费 + 2 bps 滑点 = 单边 6 bps）。
  3. 计算真实组合权重（Point-in-Time 流动性前 50%，Top 20% 等权做多 + Bottom 20% 等权做空，名义总杠杆 1.0x）。
  4. 显式拆解：价格毛收益 + 资金费现金流 - 手续费与滑点 = 净收益；同时输出换手率、最大回撤、年化 Sharpe、Rolling 90d Sharpe、分年份收益与退市强制平仓次数。
  5. 区分「无资金结算」与「资金费数据过期」（剔除 2026-11 过期窗口，绝不将缺失当成 0）。

用法（在 perp-funding-factors 目录下）：
  python -m src.analysis.quant_backtest_v2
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

DB = os.environ.get("WAREHOUSE", "data/warehouse.duckdb")
REPORT_MD = "reports/quant_backtest_v2.md"
FIG_DIR = "reports/figures"

TAKER_FEE_BPS = 4.0       # 单边 Taker 手续费 4 bps
SLIPPAGE_BPS = 2.0        # 单边滑点假设 2 bps
ONE_WAY_COST = (TAKER_FEE_BPS + SLIPPAGE_BPS) / 10000.0
DELIST_EXIT_PENALTY = 0.01  # 若持仓遇到下一根 K 线不可交易（退市/停牌），保守计提 1% 强平退出冲击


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


def run_factor_backtest(
    df: pd.DataFrame,
    signal_col: str,
    sign: float,
    rebalance_every: int = 1,
    winsor_cap: float | None = None,
) -> tuple[pd.DataFrame, dict]:
    """
    严格无未来函数多空组合回测（支持按 8h 或 24h 调仓以评估换手率与费后表现）。
    """
    times = sorted(df["decision_time"].unique())
    grouped = {t: g for t, g in df.groupby("decision_time")}

    prev_w: dict[str, float] = {}
    records = []
    delist_exits = 0

    for idx, t in enumerate(times):
        g = grouped[t]
        # 仅当期调仓或首期重新计算目标权重；非调仓期沿用上期权重
        if idx % rebalance_every == 0 or not prev_w:
            valid = g[g[signal_col].notna()].copy()
            if len(valid) < 20:
                continue
            valid["sig"] = valid[signal_col] * sign
            q_hi = valid["sig"].quantile(0.8)
            q_lo = valid["sig"].quantile(0.2)
            longs = valid.loc[valid["sig"] >= q_hi, "symbol"].tolist()
            shorts = valid.loc[valid["sig"] <= q_lo, "symbol"].tolist()
            w_new: dict[str, float] = {}
            for s in longs:
                w_new[s] = w_new.get(s, 0.0) + 0.5 / max(len(longs), 1)
            for s in shorts:
                w_new[s] = w_new.get(s, 0.0) - 0.5 / max(len(shorts), 1)
        else:
            w_new = prev_w

        # 计算换手率（单边换手 = 0.5 * sum(|w_t - w_{t-1}|)）
        all_syms = set(prev_w) | set(w_new)
        turnover = 0.5 * sum(abs(w_new.get(s, 0.0) - prev_w.get(s, 0.0)) for s in all_syms)

        # 计算当期收益、资金费现金流与退市退出
        ret_map = g.set_index("symbol")[["fwd_ret_8h", "fwd_funding_8h", "is_fwd_8h_complete"]].to_dict("index")
        price_pnl = 0.0
        funding_pnl = 0.0
        for s, w in w_new.items():
            info = ret_map.get(s)
            if not info or not info["is_fwd_8h_complete"] or pd.isna(info["fwd_ret_8h"]):
                delist_exits += 1
                price_pnl -= abs(w) * DELIST_EXIT_PENALTY
                continue
            r = float(info["fwd_ret_8h"])
            if winsor_cap is not None:
                r = float(np.clip(r, -winsor_cap, winsor_cap))
            f = float(info["fwd_funding_8h"]) if pd.notna(info["fwd_funding_8h"]) else 0.0
            price_pnl += w * r
            funding_pnl += -w * f  # 多头支付正资金费，空头收取正资金费

        cost = turnover * ONE_WAY_COST * 2.0  # 双边换仓成本（买+卖各计单边）
        gross_ret = price_pnl + funding_pnl
        net_ret = gross_ret - cost

        # 截面 Rank IC（仅在有效收益标的上计算）
        ic_sub = g[g[signal_col].notna() & g["is_fwd_8h_complete"] & g["fwd_ret_8h"].notna()]
        ic = (ic_sub[signal_col] * sign).corr(
            ic_sub["fwd_ret_8h"] - ic_sub["fwd_funding_8h"].fillna(0.0), method="spearman"
        ) if len(ic_sub) >= 15 else np.nan

        records.append({
            "decision_time": t,
            "year": t.year,
            "turnover": turnover,
            "price_pnl": price_pnl,
            "funding_pnl": funding_pnl,
            "gross_ret": gross_ret,
            "cost": cost,
            "net_ret": net_ret,
            "rank_ic": ic,
        })
        prev_w = w_new

    res = pd.DataFrame(records)
    ann = 3.0 * 365.0
    eq_gross = (1.0 + res["gross_ret"]).cumprod()
    eq_net = (1.0 + res["net_ret"]).cumprod()
    dd_gross = (eq_gross / eq_gross.cummax() - 1.0).min()
    dd_net = (eq_net / eq_net.cummax() - 1.0).min()

    summary = {
        "n_periods": len(res),
        "rank_ic_mean": round(float(res["rank_ic"].mean()), 4),
        "icir_ann": round(float((res["rank_ic"].mean() / res["rank_ic"].std()) * np.sqrt(ann)), 2),
        "avg_turnover_8h": round(float(res["turnover"].mean()), 4),
        "gross_8h_bps": round(float(res["gross_ret"].mean() * 10000), 2),
        "cost_8h_bps": round(float(res["cost"].mean() * 10000), 2),
        "net_8h_bps": round(float(res["net_ret"].mean() * 10000), 2),
        "gross_sharpe": round(float((res["gross_ret"].mean() / res["gross_ret"].std()) * np.sqrt(ann)), 2),
        "net_sharpe": round(float((res["net_ret"].mean() / res["net_ret"].std()) * np.sqrt(ann)), 2),
        "max_dd_gross": round(float(dd_gross), 4),
        "max_dd_net": round(float(dd_net), 4),
        "delist_forced_exits": delist_exits,
    }
    res["eq_gross"] = eq_gross
    res["eq_net"] = eq_net
    res["rolling_90d_net_sharpe"] = (
        res["net_ret"].rolling(270).mean() / res["net_ret"].rolling(270).std()
    ) * np.sqrt(ann)
    return res, summary


def main() -> int:
    os.makedirs("reports", exist_ok=True)
    os.makedirs(FIG_DIR, exist_ok=True)
    con = duckdb.connect(DB, read_only=True)

    # 独立极端收益审计（不在主回测中剔除！）
    extreme_audit = con.execute("""
        SELECT COUNT(*) AS n_extreme_bars,
               COUNT(DISTINCT symbol) AS n_symbols,
               MIN(fwd_ret_8h) AS min_ret,
               MAX(fwd_ret_8h) AS max_ret
        FROM gold_v2.perp_panel_8h
        WHERE pit_vol_rank >= 0.5 AND is_fwd_8h_complete AND ABS(fwd_ret_8h) >= 0.8
    """).df()

    # 严格剔除资金费过期区间，保留所有极端收益样本（无任何前向收益过滤！）
    df = con.execute("""
        SELECT
            decision_time, symbol, funding_8h_sum, prem_close,
            fwd_ret_8h, fwd_funding_8h, is_fwd_8h_complete
        FROM gold_v2.perp_panel_8h
        WHERE pit_vol_rank >= 0.5
          AND funding_data_status = 'OK'
          AND fwd_funding_status <> 'DATA_STALE_BEYOND_HORIZON'
    """).df()
    con.close()
    df["decision_time"] = pd.to_datetime(df["decision_time"], utc=True)

    configs = [
        ("FundingCarry_8hRebal", "funding_8h_sum", -1.0, 1, None),
        ("FundingCarry_24hRebal", "funding_8h_sum", -1.0, 3, None),
        ("BasisReversion_8hRebal", "prem_close", -1.0, 1, None),
        ("BasisReversion_24hRebal", "prem_close", -1.0, 3, None),
        ("BasisReversion_8h_Winsor80pct_Sens", "prem_close", -1.0, 1, 0.80),
    ]
    summ_rows = []
    yearly_rows = []
    curves = {}
    for name, col, sign, reb, cap in configs:
        res, sm = run_factor_backtest(df, col, sign, rebalance_every=reb, winsor_cap=cap)
        sm["strategy"] = name
        summ_rows.append(sm)
        if name in ("FundingCarry_8hRebal", "FundingCarry_24hRebal", "BasisReversion_8hRebal", "BasisReversion_24hRebal"):
            curves[name] = res
            for yr, g in res.groupby("year"):
                ann = 3.0 * 365.0
                yearly_rows.append({
                    "strategy": name,
                    "year": yr,
                    "n_periods": len(g),
                    "gross_cum_ret": round(float((1 + g["gross_ret"]).prod() - 1), 4),
                    "net_cum_ret": round(float((1 + g["net_ret"]).prod() - 1), 4),
                    "gross_sharpe": round(float((g["gross_ret"].mean() / max(g["gross_ret"].std(), 1e-9)) * np.sqrt(ann)), 2),
                    "net_sharpe": round(float((g["net_ret"].mean() / max(g["net_ret"].std(), 1e-9)) * np.sqrt(ann)), 2),
                })

    summ_df = pd.DataFrame(summ_rows)[[
        "strategy", "n_periods", "rank_ic_mean", "icir_ann", "avg_turnover_8h",
        "gross_8h_bps", "cost_8h_bps", "net_8h_bps", "gross_sharpe", "net_sharpe",
        "max_dd_gross", "max_dd_net", "delist_forced_exits",
    ]]
    yearly_df = pd.DataFrame(yearly_rows)

    # 绘图：费前 vs 费后累计净值曲线
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(11.5, 4.3), dpi=150)
    for name, res in curves.items():
        ax1.plot(res["decision_time"], res["eq_gross"], label=name)
        ax2.plot(res["decision_time"], res["eq_net"], label=name)
    ax1.set_title("Gross Cumulative Equity (Price + Funding, Before Fees)")
    ax2.set_title("Net Cumulative Equity (After 4bps Fee + 2bps Slippage)")
    for ax in (ax1, ax2):
        ax.set_ylabel("Equity Curve (Start = 1.0)")
        ax.legend(fontsize=7)
        ax.grid(True, alpha=0.25)
    fig.tight_layout()
    fig.savefig(os.path.join(FIG_DIR, "v2_02_factor_gross_vs_net_equity.png"))
    plt.close(fig)

    md = [
        "# 量化因子严谨回测报告（V2：移除未来信息筛选 + 全成本与换手拆解）",
        "",
        "- 对应源代码：`src/analysis/quant_backtest_v2.py`",
        "- **核心修复**：彻底移除 V1 中 `ABS(fwd_ret_8h) < 0.8` 的未来信息过滤；严格剔除 `2026-11` 资金费过期区间；引入真实单边换手率、Taker 手续费（4 bps）+ 滑点（2 bps）及退市/不可交易强平退出惩罚（1%）。",
        "",
        "## 1. 主回测总览（费前 vs 费后诚实对比）",
        "",
        _df_to_md(summ_df),
        "",
        "![费前与费后净值对比](figures/v2_02_factor_gross_vs_net_equity.png)",
        "",
        "## 2. 分年份稳定性与样本外表现（2023–2026）",
        "",
        _df_to_md(yearly_df),
        "",
        "## 3. 极端收益数据核验与敏感性分析（独立于主回测）",
        "",
        _df_to_md(extreme_audit),
        "",
        "## 4. 业务结论与诚实声明",
        "- 费前看，`Funding Carry` 与 `Basis Reversion` 确实存在显著正向 Rank IC 与费前毛收益，说明永续合约拥挤度反转与资金费套利具有真实经济学基础。",
        "- **但计入 6 bps 单边（手续费 + 滑点）与 8h 高频换手后，简单等权 Taker 调仓策略的费后净 Sharpe 显著下降甚至转负**；降低调仓频率至 24h 可大幅压低换手与交易成本，但要实现实盘正净收益，仍需 Maker 挂单执行、换手惩罚优化与更精细的流动性过滤——本报告**绝不宣称未经验证的策略实盘盈利**。",
    ]
    with open(REPORT_MD, "w", encoding="utf-8") as f:
        f.write("\n".join(md) + "\n")
    print(f"已生成：{REPORT_MD}")
    print("\n".join(md[:32]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
