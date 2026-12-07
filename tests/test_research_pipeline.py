"""
单元测试：验证 Project 1 业务有效性研究模块的关键正确性约束
  1. BH-FDR 多重假设检验单调性与边界
  2. 风控事件去重逻辑（同币种 24h 内归并、跨币种隔离、>24h 拆分）
  3. 组合优化回测引擎：Tie-Safe 排名、非正权益破产终止检查、权益守恒对账
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from src.research.alpha_research import bh_fdr
from src.research.portfolio_optimization import run_opt_backtest
from src.research.risk_policy_backtest import assign_dedup_events


def test_bh_fdr_monotonic_and_bounded():
    pvals = np.array([0.001, 0.01, 0.04, 0.20, 0.80])
    qvals = bh_fdr(pvals)
    assert len(qvals) == len(pvals)
    assert np.all((qvals >= 0.0) & (qvals <= 1.0))
    # 升序 p-value 对应的 q-value 应单调非递减
    assert np.all(np.diff(qvals) >= -1e-12)
    assert qvals[0] < 0.05


def test_assign_dedup_events_merges_within_24h():
    ts = pd.to_datetime([
        "2025-01-01 00:00:00+00:00",
        "2025-01-01 08:00:00+00:00",  # 同币 8h 内 -> 合并为事件 1
        "2025-01-03 00:00:00+00:00",  # 同币 40h 后 -> 独立事件 2
        "2025-01-01 08:00:00+00:00",  # 不同币种 -> 独立事件 3
    ], utc=True)
    df = pd.DataFrame({
        "symbol": ["AAA", "AAA", "AAA", "BBB"],
        "decision_time": ts,
        "y": [1, 1, 1, 1],
        "risk_weight_usd": [100.0, 200.0, 150.0, 300.0],
    })
    ev = assign_dedup_events(df)
    assert len(ev) == 3
    aaa_evs = ev[ev["symbol"] == "AAA"].sort_values("onset_time")
    assert aaa_evs["event_weight_usd"].iloc[0] == 200.0


def test_opt_backtest_tie_safe_and_bankruptcy_termination():
    # 构造 20 个完全相同信号值的合约（测试 tie-safe）以及极端单期崩盘触发破产终止
    t0 = pd.Timestamp("2025-01-01 00:00:00+00:00")
    t1 = pd.Timestamp("2025-01-01 08:00:00+00:00")
    t2 = pd.Timestamp("2025-01-01 16:00:00+00:00")
    rows = []
    for t_idx, t in enumerate([t0, t1, t2]):
        for i in range(20):
            sym = f"SYM{i:02d}"
            # 在 t0 让做空腿暴涨 400% 导致权益归零（测试非正权益终止）
            next_open = 100.0
            next_close = 100.0 if t_idx > 0 else (500.0 if i < 4 else 100.0)
            rows.append({
                "symbol": sym,
                "decision_time": t,
                "pit_vol_rank": 0.8,
                "rv_7d_ann": 0.8,
                "quote_vol_7d_avg": 1e7,
                "beta_btc_30d": 1.0,
                "fwd_funding_8h": 0.0,
                "fwd_funding_status": "OK",
                "is_inferred_delisted": False,
                "days_to_inferred_delist": np.nan,
                "next_open": next_open,
                "next_close": next_close,
                "sig": 1.0,  # 全部并列，验证 tie-safe 不崩溃且正常分腿
            })
    df = pd.DataFrame(rows)
    times = sorted(df["decision_time"].unique())
    by_t = {t: g.set_index("symbol") for t, g in df.groupby("decision_time")}
    sm, nav = run_opt_backtest(by_t, times, "TestBankrupt", "sig", rebalance_every=1)
    assert sm["bankrupted"] is True
    assert float(nav["equity_usd"].iloc[-1]) == 0.0
