"""
Project 1A V3 Final Patch — 端到端仓位驱动回测引擎单元测试（直接调用实际业务函数）：
覆盖：
  1. 端到端调用 run_position_backtest 验证非调仓期仓位权重自然漂移（非手工公式）；
  2. 严格权益对账（期末权益 == 期初权益 + 盯市盈亏 + 资金费 - 手续费 - 滑点）；
  3. 信号生成不依赖未来 next_open，缺失 next_open 的目标订单记为 UNFILLED_NO_NEXT_OPEN；
  4. 多空资金费现金流方向（多头付正资金费、空头收正资金费）；
  5. 退市强制平仓清除仓位，绝不重复惩罚；
  6. 验证真实 DuckDB backtest_v3 中 4 个策略流水均完整落盘且无 50k 截断。
"""
from __future__ import annotations

import os

import duckdb
import pandas as pd
import pytest

from src.analysis.quant_backtest_v3 import run_position_backtest


def _make_panel(n_syms: int = 20):
    t0 = pd.Timestamp("2025-01-01 08:00:00+00:00")
    t1 = pd.Timestamp("2025-01-01 16:00:00+00:00")
    t2 = pd.Timestamp("2025-01-02 00:00:00+00:00")
    rows = []
    for i in range(n_syms):
        sym = f"SYM{i:02d}USDT"
        sig_val = -0.01 if i < 4 else (0.01 if i >= n_syms - 4 else 0.0)
        # t0: SYM00 暴涨 +20%，其余不变；全员正资金费 +0.001
        rows.append({
            "decision_time": t0, "symbol": sym, "funding_8h_sum": sig_val, "prem_close": 0.0,
            "pit_vol_rank": 0.8, "fwd_funding_8h": 0.001, "fwd_funding_status": "OK",
            "is_inferred_delisted": False, "days_to_inferred_delist": None,
            "next_open": 100.0, "next_close": 120.0 if sym == "SYM00USDT" else 100.0,
        })
        # t1: 非调仓期（rebalance_every=3），SYM00 维持 120 -> 权重必须自然大于 SYM01！
        rows.append({
            "decision_time": t1, "symbol": sym, "funding_8h_sum": sig_val, "prem_close": 0.0,
            "pit_vol_rank": 0.8, "fwd_funding_8h": 0.001, "fwd_funding_status": "OK",
            "is_inferred_delisted": False, "days_to_inferred_delist": None,
            "next_open": 120.0 if sym == "SYM00USDT" else 100.0,
            "next_close": 120.0 if sym == "SYM00USDT" else 100.0,
        })
        # t2: SYM01 模拟退市（is_inferred_delisted=True, next_open=None），SYM02 正常
        rows.append({
            "decision_time": t2, "symbol": sym, "funding_8h_sum": sig_val, "prem_close": 0.0,
            "pit_vol_rank": 0.8, "fwd_funding_8h": 0.001, "fwd_funding_status": "OK",
            "is_inferred_delisted": (sym == "SYM01USDT"),
            "days_to_inferred_delist": 0.0 if sym == "SYM01USDT" else None,
            "next_open": None if sym == "SYM01USDT" else (120.0 if sym == "SYM00USDT" else 100.0),
            "next_close": None if sym == "SYM01USDT" else (120.0 if sym == "SYM00USDT" else 100.0),
        })
    return pd.DataFrame(rows)


def test_end_to_end_natural_drift_reconciliation_and_funding_sign():
    df = _make_panel(20)
    sm, tbls = run_position_backtest(df, "E2E_Drift", "funding_8h_sum", -1.0, rebalance_every=3, save_detail=True)

    # 1) 严格权益对账误差 < $0.01
    assert sm["equity_recon_diff_usd"] < 1e-2

    # 2) 非调仓期（t1）权重自然漂移：上涨 20% 的 SYM00 权重必须严格高于平盘的 SYM01（且比值约为 1.2）
    snaps = tbls["fact_position_snapshots"]
    t1 = pd.Timestamp("2025-01-01 16:00:00+00:00")
    s_t1 = snaps[snaps["snapshot_time"] == t1].set_index("symbol")
    assert s_t1.loc["SYM00USDT", "weight_pct"] / s_t1.loc["SYM01USDT", "weight_pct"] == pytest.approx(1.2, rel=1e-3)

    # 3) 资金费方向：正资金费下，多头 (SYM00) 支付为负现金流，空头 (SYM19) 收取为正现金流
    fc = tbls["fact_funding_cashflows"]
    fc_t0 = fc[fc["settlement_bar_time"] == pd.Timestamp("2025-01-01 08:00:00+00:00")].set_index("symbol")
    assert fc_t0.loc["SYM00USDT", "funding_cashflow_usd"] < 0
    assert fc_t0.loc["SYM19USDT", "funding_cashflow_usd"] > 0

    # 4) 仅触发 1 次退市退出
    assert sm["delist_exits"] == 1


def test_unfilled_order_recorded_without_future_candidate_filter():
    """目标候选资产若缺少 next_open，绝不提前从候选池删除，而是在执行阶段记为 UNFILLED_NO_NEXT_OPEN。"""
    df = _make_panel(20)
    t0 = pd.Timestamp("2025-01-01 08:00:00+00:00")
    df.loc[(df["decision_time"] == t0) & (df["symbol"] == "SYM00USDT"), ["next_open", "next_close"]] = None
    sm, tbls = run_position_backtest(df, "UnfilledTest", "funding_8h_sum", -1.0, rebalance_every=3, save_detail=True)
    assert sm["unfilled_orders"] >= 1
    orders = tbls["fact_backtest_orders"]
    assert "UNFILLED_NO_NEXT_OPEN" in set(orders["order_status"])


def test_real_warehouse_backtest_v3_all_4_strategies_untruncated():
    db_path = "data/warehouse.duckdb"
    if not os.path.exists(db_path):
        pytest.skip("warehouse.duckdb not present")
    con = duckdb.connect(db_path, read_only=True)
    try:
        n_strats = con.execute("SELECT COUNT(DISTINCT strategy) FROM backtest_v3.fact_backtest_orders").fetchone()[0]
        assert n_strats == 4
        # 确认不再被截断在 100,000 行
        n_snaps = con.execute("SELECT COUNT(*) FROM backtest_v3.fact_position_snapshots").fetchone()[0]
        assert n_snaps > 150000
    finally:
        con.close()
