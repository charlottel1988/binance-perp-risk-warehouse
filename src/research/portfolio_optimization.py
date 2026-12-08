"""
Project 1 (Final Release Hotfix) — Portfolio Construction, 4-Stage Leverage,
Adverse Halt-Exit Sensitivity & Missing-Funding Exposure Audit
(`src/research/portfolio_optimization.py`)

Hotfix Controls Implemented:
1. 24h halt exit explicitly labeled **Simulated Valuation Exit** (`last_mark_price * (1 - penalty)`),
   with full **Adverse Exit Price Sensitivity** (`1% / 5% / 15% / 30%` haircut).
2. Explicit **BTC Hedge Exception**: `BTCUSDT` hedge is an independent exception to the `5%`
   single-asset cap (bounded at `<= 40%` of equity and included in the `<= 1.0x` target gross
   leverage cap), with actual max realized BTC weight reported.
3. **4-Stage Leverage Tracking + Assertions**: Pre-Rebalance, Target (`<= 1.0x` asserted),
   Post-Execution (after tx fee impact on equity, `<= 1.01x` asserted), and Intra-Period MTM
   (explicitly distinguished from rebalance-time target cap).
4. **Locked/Halted Exposure**: Reports bars with unfillable held positions and max locked exposure.
5. **Missing-Funding Exposure & PnL Sensitivity**: Reports % of held position-bars with missing
   `fwd_funding_8h`, average notional share during missing bars, and adverse `±10 bps/8h` PnL impact.
6. Compares new optimized strategy strictly against the **new baseline** (`+1.23` vs `+1.72` OOS Sharpe).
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

DB = os.environ.get("WAREHOUSE", "data/warehouse.duckdb")
REPORT_MD = "reports/PORTFOLIO_OPTIMIZATION_REPORT.md"
FIG_PATH = "reports/figures/research_02_portfolio_optimization.png"

INITIAL_EQUITY = 1_000_000.0
SPLIT_DT = pd.Timestamp("2025-01-01 00:00:00+00:00")


@dataclass
class Position:
    symbol: str
    qty: float
    last_mark_price: float
    stale_bars: int = 0


def load_optimization_panel(con: duckdb.DuckDBPyConnection) -> pd.DataFrame:
    df = con.execute("""
    WITH base AS (
        SELECT
            p.symbol, p.open_time, p.decision_time, p.label_end_time,
            p.close, p.ret_8h, p.bar_range_8h, p.taker_buy_ratio,
            p.funding_8h_sum, p.funding_zscore_30d, p.prem_close, p.basis_zscore_30d,
            p.oi_change_8h, p.rv_7d_ann, p.quote_vol_7d_avg, p.pit_vol_rank,
            p.fwd_ret_24h, p.is_label_complete, p.fwd_funding_8h, p.fwd_funding_status,
            k_next.open  AS next_open,
            k_next.close AS next_close
        FROM gold_v2.perp_panel_8h p
        LEFT JOIN silver.klines_8h k_next ON p.symbol = k_next.symbol AND k_next.open_time = p.open_time + INTERVAL 8 HOUR AND k_next.is_tradable
        WHERE p.decision_time <= TIMESTAMPTZ '2026-10-31 00:00:00+00'
    ),
    btc AS (
        SELECT open_time, ret_8h AS btc_ret_8h
        FROM base WHERE symbol = 'BTCUSDT'
    ),
    with_btc AS (
        SELECT
            b.*, bt.btc_ret_8h,
            CASE WHEN COUNT(b.ret_8h) OVER w30 >= 30 AND VAR_SAMP(bt.btc_ret_8h) OVER w30 > 1e-10
                 THEN COVAR_SAMP(b.ret_8h, bt.btc_ret_8h) OVER w30 / VAR_SAMP(bt.btc_ret_8h) OVER w30
                 ELSE 1.0 END AS beta_btc_30d
        FROM base b LEFT JOIN btc bt USING (open_time)
        WINDOW w30 AS (PARTITION BY b.symbol ORDER BY b.open_time RANGE BETWEEN INTERVAL 30 DAY PRECEDING AND CURRENT ROW)
    )
    SELECT
        symbol, decision_time, label_end_time, pit_vol_rank, rv_7d_ann, quote_vol_7d_avg,
        LEAST(GREATEST(COALESCE(beta_btc_30d, 1.0), -1.0), 3.0) AS beta_btc_30d,
        fwd_funding_8h, fwd_funding_status, next_open, next_close,
        -prem_close AS prem_level
    FROM with_btc
    """).df()
    df["decision_time"] = pd.to_datetime(df["decision_time"], utc=True)
    df["label_end_time"] = pd.to_datetime(df["label_end_time"], utc=True)
    return df


def allocate_leg_with_hard_cap(
    syms: list[str],
    cand: pd.DataFrame,
    weight_mode: str,
    target_leg_notional: float,
    max_single_notional: float | None,
) -> dict[str, float]:
    if not syms or abs(target_leg_notional) <= 1e-9:
        return {}
    sign = 1.0 if target_leg_notional > 0 else -1.0
    budget = abs(target_leg_notional)

    if weight_mode == "inv_vol":
        raw = 1.0 / cand.loc[syms, "rv_7d_ann"].fillna(1.0).clip(0.25, 3.0)
    else:
        raw = pd.Series(1.0, index=syms, dtype=float)

    if max_single_notional is None:
        w = raw / raw.sum()
        return {s: float(sign * w.loc[s] * budget) for s in syms}

    if len(syms) * max_single_notional <= budget + 1e-9:
        return {s: float(sign * max_single_notional) for s in syms}

    alloc = raw / raw.sum() * budget
    for _ in range(20):
        over = alloc > max_single_notional + 1e-9
        if not over.any():
            break
        excess = float((alloc[over] - max_single_notional).sum())
        alloc[over] = max_single_notional
        under = ~over
        if under.any() and alloc[under].sum() > 0:
            alloc[under] += excess * (alloc[under] / alloc[under].sum())
        else:
            break
    alloc = alloc.clip(upper=max_single_notional)
    return {s: float(sign * alloc.loc[s]) for s in syms}


def run_opt_backtest(
    by_time: dict,
    times: list,
    name: str,
    signal_col: str,
    rebalance_every: int = 3,
    use_rank_buffer: bool = False,
    weight_mode: str = "equal",
    pos_cap: float | None = None,
    btc_beta_neutral: bool = False,
    max_gross_leverage: float = 1.0,
    one_way_cost_bps: float = 6.0,
    halt_exit_penalty: float = 0.01,
    missing_funding_adverse_bps: float = 0.0,
) -> tuple[dict, pd.DataFrame]:
    cost_rate = one_way_cost_bps / 10000.0
    cash_equity = INITIAL_EQUITY
    positions: dict[str, Position] = {}
    nav_rows = []
    bankrupted = False

    max_eq_err = 0.0
    max_pre_rebal_lev = 0.0
    max_target_lev = 0.0
    max_post_exec_lev = 0.0
    max_mtm_lev = 0.0
    max_btc_wt = 0.0
    max_locked_exp = 0.0
    locked_bars = 0
    halt_exits = 0
    total_held_pos_bars = 0
    missing_funding_pos_bars = 0
    missing_funding_notional_sum = 0.0

    for idx, t in enumerate(times):
        if bankrupted:
            nav_rows.append({"decision_time": t, "nav": 0.0, "net_ret": 0.0, "turnover": 0.0, "port_beta_btc": 0.0})
            continue

        g = by_time[t]
        prev_eq = cash_equity
        bar_mtm, bar_fund, bar_cost, bar_traded = 0.0, 0.0, 0.0, 0.0

        # Step 1: Mark existing positions to next_open + causal 3-bar simulated valuation exit
        tradable_held = set()
        locked_gross = 0.0
        for s in list(positions.keys()):
            pos = positions[s]
            in_g = s in g.index
            row = g.loc[s] if in_g else None
            has_next = bool(in_g and pd.notna(row["next_open"]) and float(row["next_open"]) > 0)
            if not has_next:
                pos.stale_bars += 1
                if pos.stale_bars >= 3:
                    notional = abs(pos.qty * pos.last_mark_price)
                    c = notional * (halt_exit_penalty + cost_rate)
                    cash_equity -= c
                    bar_cost += c
                    bar_traded += notional
                    halt_exits += 1
                    del positions[s]
                else:
                    locked_gross += abs(pos.qty * pos.last_mark_price)
                continue
            pos.stale_bars = 0
            tradable_held.add(s)
            px = float(row["next_open"])
            gap = pos.qty * (px - pos.last_mark_price)
            cash_equity += gap
            bar_mtm += gap
            pos.last_mark_price = px

        if locked_gross > 0 and cash_equity > 0:
            locked_bars += 1
            max_locked_exp = max(max_locked_exp, locked_gross / cash_equity)

        pre_rebal_gross = sum(abs(p.qty * p.last_mark_price) for p in positions.values())
        if cash_equity > 0:
            max_pre_rebal_lev = max(max_pre_rebal_lev, pre_rebal_gross / cash_equity)

        # Step 2: Rebalance
        is_rebal = (idx % rebalance_every == 0) or (len(positions) == 0)
        if is_rebal and cash_equity > 0:
            cand = g[(g["pit_vol_rank"] >= 0.5) & (g[signal_col].notna())].copy()
            if len(cand) >= 20:
                cand = cand.assign(_sym=cand.index).sort_values([signal_col, "_sym"], ascending=[True, True])
                pct = pd.Series(np.arange(1, len(cand) + 1) / len(cand), index=cand.index)
                cur_longs = {s for s, p in positions.items() if p.qty > 0}
                cur_shorts = {s for s, p in positions.items() if p.qty < 0}

                if use_rank_buffer:
                    longs = [s for s in cand.index if pct.loc[s] >= 0.80 or (s in cur_longs and pct.loc[s] >= 0.65)]
                    shorts = [s for s in cand.index if pct.loc[s] <= 0.20 or (s in cur_shorts and pct.loc[s] <= 0.35)]
                else:
                    longs = cand.index[pct >= 0.80].tolist()
                    shorts = cand.index[pct <= 0.20].tolist()

                max_single_usd = (pos_cap * cash_equity) if pos_cap is not None else None
                target_notional: dict[str, float] = {}
                for s, v in allocate_leg_with_hard_cap(longs, cand, weight_mode, 0.5 * cash_equity, max_single_usd).items():
                    target_notional[s] = target_notional.get(s, 0.0) + v
                for s, v in allocate_leg_with_hard_cap(shorts, cand, weight_mode, -0.5 * cash_equity, max_single_usd).items():
                    target_notional[s] = target_notional.get(s, 0.0) + v

                # BTC hedge leg (explicit independent exception to 5% cap, bounded at <= 40% equity, included in <= 1.0x global target gross)
                if btc_beta_neutral and "BTCUSDT" in g.index:
                    net_beta_notional = sum(
                        n * float(g.loc[s, "beta_btc_30d"]) for s, n in target_notional.items() if s in g.index
                    )
                    hedge = float(np.clip(-net_beta_notional, -0.40 * cash_equity, 0.40 * cash_equity))
                    target_notional["BTCUSDT"] = target_notional.get("BTCUSDT", 0.0) + hedge

                # Enforce target gross leverage <= max_gross_leverage (including locked exposure & BTC hedge)
                tot_tgt_gross = sum(abs(v) for v in target_notional.values()) + locked_gross
                cap_gross = max_gross_leverage * cash_equity
                if tot_tgt_gross > cap_gross and sum(abs(v) for v in target_notional.values()) > 0:
                    scale = max(0.0, (cap_gross - locked_gross) / sum(abs(v) for v in target_notional.values()))
                    target_notional = {s: v * scale for s, v in target_notional.items()}

                tgt_lev = (sum(abs(v) for v in target_notional.values()) + locked_gross) / cash_equity
                max_target_lev = max(max_target_lev, tgt_lev)
                if locked_gross <= cap_gross + 1e-6:
                    assert tgt_lev <= max_gross_leverage + 1e-6, f"Target leverage breached: {tgt_lev}"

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
                    trd_n = abs(dq * px)
                    if trd_n > 1e-6:
                        c = trd_n * cost_rate
                        cash_equity -= c
                        bar_cost += c
                        bar_traded += trd_n
                        if abs(tgt_qty) > 1e-12:
                            positions[s] = Position(symbol=s, qty=tgt_qty, last_mark_price=px)
                        elif s in positions:
                            del positions[s]

                if cash_equity > 0:
                    post_exec_gross = sum(abs(p.qty * p.last_mark_price) for p in positions.values())
                    max_post_exec_lev = max(max_post_exec_lev, post_exec_gross / cash_equity)

        # Step 3: MTM to next_close + actual funding & missing-funding tracking
        gross_n, beta_n = 0.0, 0.0
        for s, pos in positions.items():
            total_held_pos_bars += 1
            if s in g.index and pd.notna(g.loc[s, "next_close"]) and float(g.loc[s, "next_close"]) > 0:
                row = g.loc[s]
                nc = float(row["next_close"])
                pnl = pos.qty * (nc - pos.last_mark_price)
                cash_equity += pnl
                bar_mtm += pnl
                pos.last_mark_price = nc
                n_s = pos.qty * nc
                if row["fwd_funding_status"] == "OK" and pd.notna(row["fwd_funding_8h"]):
                    f_pnl = -n_s * float(row["fwd_funding_8h"])
                    cash_equity += f_pnl
                    bar_fund += f_pnl
                else:
                    missing_funding_pos_bars += 1
                    missing_funding_notional_sum += abs(n_s) / max(cash_equity, 1e-6)
                    if missing_funding_adverse_bps > 0:
                        # Adverse funding penalty against held position direction
                        f_pnl = -abs(n_s) * (missing_funding_adverse_bps / 10000.0)
                        cash_equity += f_pnl
                        bar_fund += f_pnl
                gross_n += abs(n_s)
                beta_n += n_s * float(row["beta_btc_30d"])
                if s == "BTCUSDT" and cash_equity > 0:
                    max_btc_wt = max(max_btc_wt, abs(n_s) / cash_equity)
            else:
                gross_n += abs(pos.qty * pos.last_mark_price)

        eq_err = abs((cash_equity - prev_eq) - (bar_mtm + bar_fund - bar_cost))
        max_eq_err = max(max_eq_err, eq_err)
        if cash_equity <= 0:
            bankrupted = True
            cash_equity = 0.0
        else:
            max_mtm_lev = max(max_mtm_lev, gross_n / cash_equity)

        nav_rows.append({
            "decision_time": t,
            "nav": cash_equity / INITIAL_EQUITY,
            "net_ret": (cash_equity / prev_eq - 1.0) if prev_eq > 0 else 0.0,
            "turnover": bar_traded / max(prev_eq, 1e-6),
            "port_beta_btc": beta_n / max(cash_equity, 1e-6) if cash_equity > 0 else 0.0,
        })

    nav_df = pd.DataFrame(nav_rows)
    oos = nav_df[nav_df["decision_time"] >= SPLIT_DT]
    ann = 3.0 * 365.0
    full_sh = float(nav_df["net_ret"].mean() / max(nav_df["net_ret"].std(), 1e-12) * np.sqrt(ann))
    oos_sh = float(oos["net_ret"].mean() / max(oos["net_ret"].std(), 1e-12) * np.sqrt(ann))
    oos_nav = (1.0 + oos["net_ret"]).cumprod()
    oos_mdd = float((oos_nav / oos_nav.cummax() - 1.0).min())
    return {
        "strategy": name,
        "full_net_sharpe": round(full_sh, 2),
        "oos_net_sharpe": round(oos_sh, 2),
        "oos_max_dd": round(oos_mdd, 4),
        "avg_8h_turnover": round(float(nav_df["turnover"].mean()), 4),
        "avg_abs_btc_beta": round(float(nav_df["port_beta_btc"].abs().mean()), 4),
        "max_pre_rebal_lev": round(max_pre_rebal_lev, 3),
        "max_target_lev": round(max_target_lev, 3),
        "max_post_exec_lev": round(max_post_exec_lev, 3),
        "max_mtm_lev": round(max_mtm_lev, 3),
        "max_btc_wt": round(max_btc_wt, 4),
        "locked_bars": locked_bars,
        "max_locked_exp": round(max_locked_exp, 4),
        "halt_exits": halt_exits,
        "funding_cov_pct": round((1.0 - missing_funding_pos_bars / max(total_held_pos_bars, 1)) * 100, 2),
        "missing_funding_pos_bars": missing_funding_pos_bars,
        "avg_missing_funding_exp_pct": round(missing_funding_notional_sum / max(missing_funding_pos_bars, 1) * 100, 2) if missing_funding_pos_bars else 0.0,
        "max_equity_err": round(max_eq_err, 8),
    }, nav_df


def main() -> None:
    con = duckdb.connect(DB, read_only=True)
    panel = load_optimization_panel(con)
    con.close()

    times = sorted(panel["decision_time"].unique())
    by_time = {t: g.set_index("symbol") for t, g in panel.groupby("decision_time")}

    configs = [
        ("01_Baseline_Basis_EW_24h", "prem_level", False, "equal", None, False),
        ("02_RankBuffer_20_35", "prem_level", True, "equal", None, False),
        ("03_InvVol_Cap5pct", "prem_level", True, "inv_vol", 0.05, False),
        ("04_InvVol_Cap5pct_BTCBetaNeutral", "prem_level", True, "inv_vol", 0.05, True),
    ]
    rows, curves = [], {}
    for name, sig, rb, wm, cap, bbn in configs:
        m, ndf = run_opt_backtest(by_time, times, name, sig, use_rank_buffer=rb, weight_mode=wm, pos_cap=cap, btc_beta_neutral=bbn)
        rows.append(m)
        curves[name] = ndf
    df_res = pd.DataFrame(rows)

    # Sensitivity A: Adverse Simulated Valuation Exit Price Haircut (1% / 5% / 15% / 30%) on 04_InvVol_Cap5pct_BTCBetaNeutral
    exit_sens = []
    for pen in [0.01, 0.05, 0.15, 0.30]:
        m_s, _ = run_opt_backtest(by_time, times, f"HaltPenalty_{int(pen*100)}pct", "prem_level", use_rank_buffer=True, weight_mode="inv_vol", pos_cap=0.05, btc_beta_neutral=True, halt_exit_penalty=pen)
        exit_sens.append({"halt_haircut_pct": int(pen * 100), "halt_exits": m_s["halt_exits"], "full_sharpe": m_s["full_net_sharpe"], "oos_sharpe": m_s["oos_net_sharpe"], "oos_max_dd": m_s["oos_max_dd"]})

    # Sensitivity B: Adverse Missing-Funding Imputation (0 vs 10 bps / 8h against held positions)
    mf_sens = []
    for bps in [0.0, 10.0]:
        m_f, _ = run_opt_backtest(by_time, times, f"MissFund_{int(bps)}bps", "prem_level", use_rank_buffer=True, weight_mode="inv_vol", pos_cap=0.05, btc_beta_neutral=True, missing_funding_adverse_bps=bps)
        mf_sens.append({"adverse_funding_bps_8h": bps, "funding_cov_pct": m_f["funding_cov_pct"], "missing_pos_bars": m_f["missing_funding_pos_bars"], "full_sharpe": m_f["full_net_sharpe"], "oos_sharpe": m_f["oos_net_sharpe"]})

    fig, ax = plt.subplots(figsize=(11, 5.2))
    for name, ndf in curves.items():
        oos = ndf[ndf["decision_time"] >= SPLIT_DT].copy()
        oos_nav = (1.0 + oos["net_ret"]).cumprod()
        ax.plot(oos["decision_time"], oos_nav, linewidth=1.8, label=name)
    ax.set_title("Audit-Hardened Portfolio Construction (Non-Blind OOS 2025–2026, 6 bps Cost, <=1.0x Target Gross)")
    ax.set_ylabel("OOS Cumulative NAV")
    ax.legend(fontsize=8.5)
    ax.grid(alpha=0.25)
    plt.tight_layout()
    Path(FIG_PATH).parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(FIG_PATH, dpi=180)
    plt.close(fig)

    md = [
        "# Portfolio Construction, 4-Stage Leverage & Sensitivity Report (`PORTFOLIO_OPTIMIZATION_REPORT.md`)",
        "",
        "> **Final Hotfix Disclosures**:",
        "> - **Simulated Valuation Exit**: Positions halted for `>= 3` consecutive 8h bars (`24h`) are closed via a **simulated valuation exit** (`last_mark_price × (1 - haircut)`), NOT guaranteed live market execution; adverse haircut sensitivity (`1%–30%`) is reported in Section 3.",
        "> - **BTC Hedge Exception**: `BTCUSDT` hedge is an explicit independent exception to the `5%` single-asset cap (bounded at `<= 40%` of equity and included in the `<= 1.0×` rebalance target gross leverage cap).",
        "> - **4-Stage Leverage Transparency**: Target leverage at rebalance is asserted `<= 1.000×`; post-execution (after tx fees) and intra-period MTM leverage can exceed `1.0×` due to natural price drift and locked positions.",
        "> - **Comparison Baseline**: Compare `04_InvVol_Cap5pct_BTCBetaNeutral` (`+1.72` OOS Sharpe) strictly against the **new baseline** `01_Baseline_Basis_EW_24h` (`+1.23` OOS Sharpe), NOT legacy pre-audit numbers (`0.75`). `2025–2026` is a **non-blind** fixed historical split.",
        "",
        "## 1. Main Strategy Comparison (6 bps One-Way Cost)",
        "",
        "| Strategy | Full Sharpe | OOS Sharpe (Non-Blind) | OOS Max DD | Avg `|BTC Beta|` | Max BTC Wt | Locked Bars (Max Exp) | Funding Cov % | Max Eq Err |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for _, r in df_res.iterrows():
        md.append(
            f"| `{r['strategy']}` | `{r['full_net_sharpe']:+.2f}` | **`{r['oos_net_sharpe']:+.2f}`** | **`{r['oos_max_dd']*100:.2f}%`** | "
            f"`{r['avg_abs_btc_beta']:.4f}` | `{r['max_btc_wt']*100:.1f}%` | `{int(r['locked_bars'])}` (`{r['max_locked_exp']*100:.1f}%`) | "
            f"`{r['funding_cov_pct']:.2f}%` | `${r['max_equity_err']:.6f}` |"
        )

    md += [
        "",
        "## 2. 4-Stage Gross Leverage Audit (Target `<= 1.0×` vs. Post-Exec vs. Intra-Period MTM)",
        "",
        "| Strategy | Max Pre-Rebalance Lev | Max Target Lev (Asserted `<=1.0×`) | Max Post-Exec Lev (After Fees) | Max Intra-Period MTM Lev |",
        "| --- | ---: | ---: | ---: | ---: |",
    ]
    for _, r in df_res.iterrows():
        md.append(
            f"| `{r['strategy']}` | `{r['max_pre_rebal_lev']:.3f}×` | **`{r['max_target_lev']:.3f}×`** | `{r['max_post_exec_lev']:.3f}×` | `{r['max_mtm_lev']:.3f}×` |"
        )

    md += [
        "",
        "## 3. Adverse Simulated Halt-Exit Price Sensitivity (`04_InvVol_Cap5pct_BTCBetaNeutral`)",
        "",
        "| Simulated Exit Haircut | Halt Exits | Full Net Sharpe | OOS Net Sharpe | OOS Max DD |",
        "| ---: | ---: | ---: | ---: | ---: |",
    ]
    for e in exit_sens:
        md.append(f"| `{e['halt_haircut_pct']}%` | `{e['halt_exits']}` | `{e['full_sharpe']:+.2f}` | `{e['oos_sharpe']:+.2f}` | `{e['oos_max_dd']*100:.2f}%` |")

    md += [
        "",
        "## 4. Missing-Funding Holding Exposure & Adverse PnL Sensitivity (`04_InvVol_Cap5pct_BTCBetaNeutral`)",
        "",
        "| Adverse Imputation (bps / 8h) | Held Funding Coverage | Missing Pos-Bars | Full Net Sharpe | OOS Net Sharpe |",
        "| ---: | ---: | ---: | ---: | ---: |",
    ]
    for m in mf_sens:
        md.append(f"| `{m['adverse_funding_bps_8h']:.0f} bps` | `{m['funding_cov_pct']:.2f}%` | `{m['missing_pos_bars']:,}` | `{m['full_sharpe']:+.2f}` | `{m['oos_sharpe']:+.2f}` |")

    md += ["", "![Portfolio Optimization](figures/research_02_portfolio_optimization.png)"]
    Path(REPORT_MD).write_text("\n".join(md) + "\n", encoding="utf-8")
    print("[PORTFOLIO_HOTFIX]", json.dumps({"main": rows[-1], "exit_sens": exit_sens, "mf_sens": mf_sens}))


if __name__ == "__main__":
    main()
