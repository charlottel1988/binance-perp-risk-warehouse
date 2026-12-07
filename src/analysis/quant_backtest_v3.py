"""
Project 1A V3 Final Patch — 轻量级仓位驱动回测引擎 (`quant_backtest_v3.py`)

修复独立代码审计指出的全部 4 项问题：
  1. 解除 50,000 行截断，为全部 4 个策略完整落盘 orders / fills / position_snapshots / funding_cashflows / portfolio_nav / exit_events 至 DuckDB `backtest_v3.*`。
  2. 彻底分离「信号生成 → 订单提交 → 成交执行 → 持仓估值」：
     - 候选池筛选仅使用决策时点已可得信息（`pit_vol_rank >= 0.5` & `signal_col.notna()`），彻底移除 `next_open.notna()` 与 `fwd_funding_status` 未来筛选！
     - 无法成交的订单保留 `UNFILLED_NO_NEXT_OPEN` 状态记录，不提前从候选池删除。
     - 执行阶段仅检查 `next_open` 是否可得，不再要求 `next_close` 同时存在。
  3. 增加严格账务对账断言：`期末权益 == 期初权益 + 交易盯市盈亏 + 资金费现金流 - 手续费 - 滑点/退市冲击`（误差 < $0.01）。
  4. 资金费用明确标注为「基于 8h 收盘价与聚合资金费的近似估算」，并显式统计 `missing_funding_pos_bars`，绝不将缺失静默当作已验证零现金流。

用法（在 perp-funding-factors 目录下）：
  python -m src.analysis.quant_backtest_v3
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
REPORT_MD = "reports/QUANT_BACKTEST_FINAL.md"
FIG_PATH = "reports/figures/v3_01_position_backtest.png"

INITIAL_EQUITY = 1_000_000.0
TAKER_FEE_RATE = 4.0 / 10000.0    # 单边 4 bps
SLIPPAGE_RATE = 2.0 / 10000.0     # 单边 2 bps
DELIST_PENALTY_RATE = 0.01        # 事后归因推断退市时的模拟强平冲击 1%


@dataclass
class Position:
    symbol: str
    qty: float
    entry_price: float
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
            elif isinstance(v, float):
                vals.append(f"{v:.4f}" if abs(v) < 10 else f"{v:,.2f}")
            else:
                vals.append(str(v))
        lines.append("| " + " | ".join(vals) + " |")
    return "\n".join(lines)


def run_position_backtest(
    panel_df: pd.DataFrame,
    strategy_name: str,
    signal_col: str,
    sign: float,
    rebalance_every: int = 1,
    initial_equity: float = INITIAL_EQUITY,
    save_detail: bool = True,
) -> tuple[dict, dict[str, pd.DataFrame]]:
    """
    严格无未来信息的四阶段仓位驱动回测引擎（全量记录，无截断）：
      Stage 1 (Signal Generation): 仅用 t 期已知特征选出目标多空候选池，绝不使用 next_open/next_close。
      Stage 2 (Order Submission & Execution): 在 t+1 开盘价 next_open 模拟撮合；无 next_open 则记录 UNFILLED_NO_NEXT_OPEN。
      Stage 3 (Mark-to-Market Valuation): 若 t+1 收盘价 next_close 可得则逐日盯市，否则维持上次标记价并标记 DATA_GAP_UNVALUED。
      Stage 4 (Funding Approximation): 使用 8h 收盘名义价值与聚合资金费估算资金费现金流，显式区分缺失。
    """
    times = sorted(panel_df["decision_time"].unique())
    by_time = {t: g.set_index("symbol") for t, g in panel_df.groupby("decision_time")}

    cash_equity = initial_equity
    positions: dict[str, Position] = {}

    orders_rows, fills_rows, snap_rows, fund_rows, nav_rows, exit_rows = [], [], [], [], [], []
    order_seq = 0
    missing_funding_bars = 0
    unfilled_orders = 0
    exit_reason_counts: dict[str, int] = {}

    for idx, t in enumerate(times):
        g = by_time[t]
        is_rebal = (idx % rebalance_every == 0) or (len(positions) == 0)

        # ---- Stage 1: Signal Generation（严格零未来信息：不使用 next_open / next_close / fwd_funding）----
        target_notional: dict[str, float] | None = None
        if is_rebal:
            cand = g[(g["pit_vol_rank"] >= 0.5) & (g[signal_col].notna())]
            if len(cand) >= 20:
                sig = cand[signal_col] * sign
                q_hi = sig.quantile(0.8)
                q_lo = sig.quantile(0.2)
                longs = cand.index[sig >= q_hi].tolist()
                shorts = cand.index[sig <= q_lo].tolist()
                target_notional = {}
                long_alloc = 0.5 * cash_equity / max(len(longs), 1)
                short_alloc = -0.5 * cash_equity / max(len(shorts), 1)
                for s in longs:
                    target_notional[s] = target_notional.get(s, 0.0) + long_alloc
                for s in shorts:
                    target_notional[s] = target_notional.get(s, 0.0) + short_alloc

        bar_fee = 0.0
        bar_slippage = 0.0
        bar_traded_notional = 0.0
        bar_funding_pnl = 0.0
        bar_mtm_pnl = 0.0

        # ---- Stage 2: Order Submission & Execution（仅依据 next_open 判断是否可成交）----
        for s in list(positions.keys()):
            pos = positions[s]
            in_g = s in g.index
            row = g.loc[s] if in_g else None
            has_next_open = bool(in_g and pd.notna(row["next_open"]) and float(row["next_open"]) > 0)

            if not has_next_open:
                # 事后退出归因（非事前决策特征）：仅当合约已达历史最后可交易 K 线时触发模拟强平退出
                is_delist_end = bool(
                    in_g and row["is_inferred_delisted"]
                    and pd.notna(row["days_to_inferred_delist"])
                    and float(row["days_to_inferred_delist"]) <= 1.0
                )
                if is_delist_end:
                    exit_px = pos.last_mark_price
                    notional = abs(pos.qty * exit_px)
                    penalty = notional * DELIST_PENALTY_RATE
                    fee = notional * TAKER_FEE_RATE
                    cash_equity -= (penalty + fee)
                    bar_fee += fee
                    bar_slippage += penalty
                    bar_traded_notional += notional
                    exit_reason_counts["INFERRED_DELISTING_EXIT"] = exit_reason_counts.get("INFERRED_DELISTING_EXIT", 0) + 1
                    if save_detail:
                        exit_rows.append({
                            "strategy": strategy_name, "decision_time": t, "symbol": s,
                            "exit_reason": "INFERRED_DELISTING_EXIT", "qty_closed": -pos.qty,
                            "exit_price": exit_px, "fee_usd": fee, "slippage_or_penalty_usd": penalty,
                        })
                    del positions[s]
                else:
                    exit_reason_counts["DATA_GAP_UNVALUED"] = exit_reason_counts.get("DATA_GAP_UNVALUED", 0) + 1
                    if target_notional is not None and target_notional.get(s, 0.0) == 0.0:
                        unfilled_orders += 1
                        order_seq += 1
                        if save_detail:
                            orders_rows.append({
                                "order_id": order_seq, "strategy": strategy_name, "signal_time": t,
                                "execution_time": t, "symbol": s, "side": "SELL" if pos.qty > 0 else "BUY",
                                "order_qty": -pos.qty, "order_status": "UNFILLED_NO_NEXT_OPEN",
                                "reason": "CLOSE_BLOCKED_BY_GAP",
                            })
                continue

            next_open = float(row["next_open"])
            open_gap_pnl = pos.qty * (next_open - pos.last_mark_price)
            cash_equity += open_gap_pnl
            bar_mtm_pnl += open_gap_pnl
            pos.last_mark_price = next_open

            if target_notional is not None:
                tgt_not = target_notional.get(s, 0.0)
                tgt_qty = tgt_not / next_open
                delta_qty = tgt_qty - pos.qty
                if abs(delta_qty * next_open) > 1e-6:
                    side = "BUY" if delta_qty > 0 else "SELL"
                    exec_px = next_open * (1.0 + SLIPPAGE_RATE if delta_qty > 0 else 1.0 - SLIPPAGE_RATE)
                    trade_not = abs(delta_qty * next_open)
                    fee = trade_not * TAKER_FEE_RATE
                    slip = abs(delta_qty * (exec_px - next_open))
                    cash_equity -= (fee + slip)
                    bar_fee += fee
                    bar_slippage += slip
                    bar_traded_notional += trade_not
                    order_seq += 1
                    reason = "DROPPED_FROM_CANDIDATE_POOL" if (abs(tgt_qty) < 1e-12 and row["pit_vol_rank"] < 0.5) else "NORMAL_REBALANCE"
                    if save_detail:
                        orders_rows.append({
                            "order_id": order_seq, "strategy": strategy_name, "signal_time": t,
                            "execution_time": t, "symbol": s, "side": side, "order_qty": delta_qty,
                            "order_status": "FILLED", "reason": reason,
                        })
                        fills_rows.append({
                            "order_id": order_seq, "strategy": strategy_name, "execution_time": t,
                            "symbol": s, "fill_qty": delta_qty, "ref_open_price": next_open,
                            "exec_price": exec_px, "fee_usd": fee, "slippage_usd": slip,
                        })
                    if abs(tgt_qty) < 1e-12:
                        exit_reason_counts[reason] = exit_reason_counts.get(reason, 0) + 1
                        if save_detail:
                            exit_rows.append({
                                "strategy": strategy_name, "decision_time": t, "symbol": s,
                                "exit_reason": reason, "qty_closed": delta_qty,
                                "exit_price": exec_px, "fee_usd": fee, "slippage_or_penalty_usd": slip,
                            })
                        del positions[s]
                    else:
                        pos.qty = tgt_qty
                        pos.entry_price = exec_px

        # 2b) 新开仓订单（若无 next_open 则显式记录 UNFILLED_NO_NEXT_OPEN，不静默丢弃！）
        if target_notional is not None:
            for s, tgt_not in target_notional.items():
                if s in positions or abs(tgt_not) < 1e-6 or s not in g.index:
                    continue
                row = g.loc[s]
                if pd.isna(row["next_open"]) or float(row["next_open"]) <= 0:
                    unfilled_orders += 1
                    order_seq += 1
                    if save_detail:
                        orders_rows.append({
                            "order_id": order_seq, "strategy": strategy_name, "signal_time": t,
                            "execution_time": t, "symbol": s, "side": "BUY" if tgt_not > 0 else "SELL",
                            "order_qty": np.nan, "order_status": "UNFILLED_NO_NEXT_OPEN",
                            "reason": "OPEN_BLOCKED_BY_MISSING_OPEN",
                        })
                    continue
                next_open = float(row["next_open"])
                qty = tgt_not / next_open
                exec_px = next_open * (1.0 + SLIPPAGE_RATE if qty > 0 else 1.0 - SLIPPAGE_RATE)
                trade_not = abs(tgt_not)
                fee = trade_not * TAKER_FEE_RATE
                slip = abs(qty * (exec_px - next_open))
                cash_equity -= (fee + slip)
                bar_fee += fee
                bar_slippage += slip
                bar_traded_notional += trade_not
                positions[s] = Position(symbol=s, qty=qty, entry_price=exec_px, last_mark_price=next_open)
                order_seq += 1
                if save_detail:
                    orders_rows.append({
                        "order_id": order_seq, "strategy": strategy_name, "signal_time": t,
                        "execution_time": t, "symbol": s, "side": "BUY" if qty > 0 else "SELL",
                        "order_qty": qty, "order_status": "FILLED", "reason": "OPEN_NEW_POSITION",
                    })
                    fills_rows.append({
                        "order_id": order_seq, "strategy": strategy_name, "execution_time": t,
                        "symbol": s, "fill_qty": qty, "ref_open_price": next_open,
                        "exec_price": exec_px, "fee_usd": fee, "slippage_usd": slip,
                    })

        # ---- Stage 3 & 4: Valuation (Mark-to-Market) & 8h Close Funding Approximation ----
        gross_exposure = 0.0
        for s, pos in positions.items():
            if s not in g.index:
                continue
            row = g.loc[s]
            if pd.notna(row["next_close"]) and float(row["next_close"]) > 0:
                mark_px = float(row["next_close"])
                pnl = pos.qty * (mark_px - pos.last_mark_price)
                cash_equity += pnl
                bar_mtm_pnl += pnl
                pos.last_mark_price = mark_px
            else:
                mark_px = pos.last_mark_price
            gross_exposure += abs(pos.qty * mark_px)

            f_status = row["fwd_funding_status"]
            if f_status == "OK" and pd.notna(row["fwd_funding_8h"]):
                f_rate = float(row["fwd_funding_8h"])
                f_cf = -(pos.qty * mark_px) * f_rate
                cash_equity += f_cf
                bar_funding_pnl += f_cf
                if save_detail:
                    fund_rows.append({
                        "strategy": strategy_name, "settlement_bar_time": t, "symbol": s,
                        "position_notional_usd": pos.qty * mark_px, "funding_rate_8h": f_rate,
                        "funding_cashflow_usd": f_cf, "funding_status": "OK_8H_CLOSE_APPROX",
                    })
            else:
                missing_funding_bars += 1

            if save_detail:
                snap_rows.append({
                    "strategy": strategy_name, "snapshot_time": t, "symbol": s,
                    "qty": pos.qty, "entry_price": pos.entry_price, "mark_price": mark_px,
                    "notional_usd": pos.qty * mark_px,
                    "weight_pct": (pos.qty * mark_px) / max(cash_equity, 1.0),
                })

        prev_nav = nav_rows[-1]["equity_usd"] if nav_rows else initial_equity
        net_ret = (cash_equity / prev_nav - 1.0) if prev_nav > 0 else 0.0
        gross_ret = ((bar_mtm_pnl + bar_funding_pnl) / prev_nav) if prev_nav > 0 else 0.0
        turnover = (0.5 * bar_traded_notional / prev_nav) if prev_nav > 0 else 0.0

        nav_rows.append({
            "strategy": strategy_name, "decision_time": t, "year": t.year,
            "equity_usd": cash_equity, "nav": cash_equity / initial_equity,
            "gross_exposure_usd": gross_exposure, "n_positions": len(positions),
            "turnover": turnover, "mtm_pnl_usd": bar_mtm_pnl, "funding_pnl_usd": bar_funding_pnl,
            "fee_usd": bar_fee, "slippage_usd": bar_slippage,
            "gross_ret": gross_ret, "net_ret": net_ret,
        })

    nav_df = pd.DataFrame(nav_rows)
    # 严格权益对账：期末权益 == 期初权益 + sum(mtm) + sum(funding) - sum(fee) - sum(slippage)
    recon_equity = (
        initial_equity
        + float(nav_df["mtm_pnl_usd"].sum())
        + float(nav_df["funding_pnl_usd"].sum())
        - float(nav_df["fee_usd"].sum())
        - float(nav_df["slippage_usd"].sum())
    )
    recon_diff = abs(float(nav_df["equity_usd"].iloc[-1]) - recon_equity)
    assert recon_diff < 1e-2, f"Equity reconciliation failed for {strategy_name}: diff={recon_diff}"

    ann = 3.0 * 365.0
    eq_gross = (1.0 + nav_df["gross_ret"]).cumprod()
    eq_net = nav_df["nav"]
    summary = {
        "strategy": strategy_name,
        "n_periods": len(nav_df),
        "avg_turnover_8h": round(float(nav_df["turnover"].mean()), 4),
        "gross_8h_bps": round(float(nav_df["gross_ret"].mean() * 10000), 2),
        "cost_8h_bps": round(float(((nav_df["fee_usd"] + nav_df["slippage_usd"]) / nav_df["equity_usd"].shift(1).fillna(initial_equity)).mean() * 10000), 2),
        "net_8h_bps": round(float(nav_df["net_ret"].mean() * 10000), 2),
        "gross_sharpe": round(float((nav_df["gross_ret"].mean() / max(nav_df["gross_ret"].std(), 1e-12)) * np.sqrt(ann)), 2),
        "net_sharpe": round(float((nav_df["net_ret"].mean() / max(nav_df["net_ret"].std(), 1e-12)) * np.sqrt(ann)), 2),
        "max_dd_net": round(float((eq_net / eq_net.cummax() - 1.0).min()), 4),
        "delist_exits": exit_reason_counts.get("INFERRED_DELISTING_EXIT", 0),
        "dropped_pool_exits": exit_reason_counts.get("DROPPED_FROM_CANDIDATE_POOL", 0),
        "unfilled_orders": unfilled_orders,
        "missing_funding_bars": missing_funding_bars,
        "equity_recon_diff_usd": round(recon_diff, 6),
    }
    tables = {
        "fact_backtest_orders": pd.DataFrame(orders_rows),
        "fact_backtest_fills": pd.DataFrame(fills_rows),
        "fact_position_snapshots": pd.DataFrame(snap_rows),
        "fact_funding_cashflows": pd.DataFrame(fund_rows),
        "fact_portfolio_nav": nav_df,
        "fact_exit_events": pd.DataFrame(exit_rows),
    }
    return summary, tables


def main() -> int:
    os.makedirs("reports/figures", exist_ok=True)
    con = duckdb.connect(DB)
    con.execute("SET TimeZone = 'UTC'")
    con.execute("CREATE SCHEMA IF NOT EXISTS backtest_v3")

    # 仅按已知决策时间截止资金费月度文件边界（2026-10-31），不按未来 fwd_funding_status 过滤事前候选池！
    panel = con.execute("""
        SELECT
            p.decision_time,
            p.symbol,
            p.funding_8h_sum,
            p.prem_close,
            p.pit_vol_rank,
            p.fwd_funding_8h,
            p.fwd_funding_status,
            p.is_inferred_delisted,
            p.days_to_inferred_delist,
            k_next.open  AS next_open,
            k_next.close AS next_close
        FROM gold_v2.perp_panel_8h p
        LEFT JOIN silver.klines_8h k_next
          ON p.symbol = k_next.symbol
         AND k_next.open_time = p.open_time + INTERVAL 8 HOUR
         AND k_next.is_tradable = TRUE
        WHERE p.decision_time <= TIMESTAMPTZ '2026-10-31 00:00:00+00'
    """).df()
    panel["decision_time"] = pd.to_datetime(panel["decision_time"], utc=True)

    configs = [
        ("FundingCarry_8h_NextOpen", "funding_8h_sum", -1.0, 1),
        ("FundingCarry_24h_NextOpen", "funding_8h_sum", -1.0, 3),
        ("BasisReversion_8h_NextOpen", "prem_close", -1.0, 1),
        ("BasisReversion_24h_NextOpen", "prem_close", -1.0, 3),
    ]

    summaries, all_navs, yearly_rows = [], [], []
    first_write = {k: True for k in (
        "fact_backtest_orders", "fact_backtest_fills", "fact_position_snapshots",
        "fact_funding_cashflows", "fact_portfolio_nav", "fact_exit_events",
    )}

    # 分策略流式写入 DuckDB，完整保留全部 4 个策略、零截断！
    for name, col, sign, reb in configs:
        sm, tbls = run_position_backtest(panel, name, col, sign, rebalance_every=reb, save_detail=True)
        summaries.append(sm)
        nav = tbls["fact_portfolio_nav"]
        all_navs.append((name, nav))
        for tbl_name, df_t in tbls.items():
            if df_t.empty:
                continue
            con.register("_bt", df_t)
            if first_write[tbl_name]:
                con.execute(f"CREATE OR REPLACE TABLE backtest_v3.{tbl_name} AS SELECT * FROM _bt")
                first_write[tbl_name] = False
            else:
                con.execute(f"INSERT INTO backtest_v3.{tbl_name} SELECT * FROM _bt")
            con.unregister("_bt")
        ann = 3.0 * 365.0
        for yr, g in nav.groupby("year"):
            yearly_rows.append({
                "strategy": name, "year": yr, "n_periods": len(g),
                "gross_cum_ret": round(float((1 + g["gross_ret"]).prod() - 1), 4),
                "net_cum_ret": round(float((1 + g["net_ret"]).prod() - 1), 4),
                "net_sharpe": round(float((g["net_ret"].mean() / max(g["net_ret"].std(), 1e-12)) * np.sqrt(ann)), 2),
            })

    audit_counts = []
    for tbl_name in first_write:
        cnt = con.execute(f"SELECT COUNT(*) FROM backtest_v3.{tbl_name}").fetchone()[0]
        audit_counts.append((tbl_name, cnt))
        print(f"已完整落盘 backtest_v3.{tbl_name:26s}: {cnt:,} 行（零截断）")
    con.close()

    summ_df = pd.DataFrame(summaries)
    yearly_df = pd.DataFrame(yearly_rows)

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(11.5, 4.3), dpi=150)
    for name, nav in all_navs:
        ax1.plot(nav["decision_time"], (1 + nav["gross_ret"]).cumprod(), label=name)
        ax2.plot(nav["decision_time"], nav["nav"], label=name)
    ax1.set_title("Position-Based Gross Equity (Zero-Lookahead Next-Open)")
    ax2.set_title("Position-Based Net Equity (After 4bps Fee + 2bps Slippage)")
    for ax in (ax1, ax2):
        ax.set_ylabel("NAV (Start = 1.0)")
        ax.legend(fontsize=7)
        ax.grid(True, alpha=0.25)
    fig.tight_layout()
    fig.savefig(FIG_PATH)
    plt.close(fig)

    cnt_lines = [f"- `backtest_v3.{t}`：**{c:,}** 行（4 策略全量，无截断）" for t, c in audit_counts]
    md = [
        "# 量化仓位驱动回测最终报告 (`QUANT_BACKTEST_FINAL.md` — V3 Final Patch)",
        "",
        "- 对应源代码：`src/analysis/quant_backtest_v3.py`",
        "- **执行与近似假设声明**：",
        "  1. 所有价格与资金费来自真实 Binance 历史数据，但订单、成交与仓位属于回测模拟执行。",
        "  2. **零未来信息信号生成**：候选池筛选仅使用 `decision_time` 已可得的 `pit_vol_rank >= 0.5` 与信号值，彻底移除 `next_open.notna()` 与 `fwd_funding_status` 事前过滤；无法成交的订单显式记录为 `UNFILLED_NO_NEXT_OPEN`。",
        "  3. **资金费用近似说明**：由于缺少每次 1h/4h 结算瞬间的精确标记价格，资金费现金流采用「8h 收盘名义价值 × 8h 聚合资金费」近似估算，并单独记录 `missing_funding_bars`（未将缺失静默混同为已验证零现金流）。",
        "  4. **完整审计流水与权益对账**：全部 4 个策略已解除截断全量落盘至 `backtest_v3.*`，且全部通过 `期末权益 = 期初权益 + 盯市盈亏 + 资金费 - 手续费 - 滑点` 严格对账（误差 `< $0.01`）。",
        "",
        "## 1. 完整回测审计事实表行数（无截断）",
        *cnt_lines,
        "",
        "## 2. 四策略全成本仓位回测总览（费前 vs 费后 + 对账误差）",
        "",
        _df_to_md(summ_df),
        "",
        "![仓位驱动回测净值曲线](figures/v3_01_position_backtest.png)",
        "",
        "## 3. 分年份净收益与 Sharpe（2023–2026）",
        "",
        _df_to_md(yearly_df),
        "",
    ]
    with open(REPORT_MD, "w", encoding="utf-8") as f:
        f.write("\n".join(md) + "\n")
    print(f"已更新：{REPORT_MD}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
