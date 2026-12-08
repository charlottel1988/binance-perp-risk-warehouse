"""Audit boundary unit tests for P0-4 & P0-5 constraints."""

import numpy as np
import pandas as pd

from src.research.alpha_research import FACTOR_SPECS, hac_mean_test
from src.research.portfolio_optimization import allocate_leg_with_hard_cap


def test_factor_list_has_no_mathematical_duplicates():
    names = [f[0] for f in FACTOR_SPECS]
    assert len(names) == 21
    assert len(set(names)) == 21
    for dup in ("mom_1d", "rel_str_btc_24h", "rel_str_btc_7d"):
        assert dup not in names


def test_hard_position_cap_infeasible_leaves_cash():
    syms = [f"S{i}" for i in range(6)]
    cand = pd.DataFrame({"rv_7d_ann": [0.5] * 6, "quote_vol_7d_avg": [1e7] * 6}, index=syms)
    alloc = allocate_leg_with_hard_cap(syms, cand, "inv_vol", target_leg_notional=500_000.0, max_single_notional=50_000.0)
    assert all(abs(v) <= 50_000.0 + 1e-9 for v in alloc.values())
    assert abs(sum(alloc.values()) - 300_000.0) < 1e-6


def test_hard_position_cap_feasible_waterfills_to_budget():
    syms = [f"S{i}" for i in range(15)]
    cand = pd.DataFrame({"rv_7d_ann": [0.25] + [2.0] * 14, "quote_vol_7d_avg": [1e7] * 15}, index=syms)
    alloc = allocate_leg_with_hard_cap(syms, cand, "inv_vol", target_leg_notional=500_000.0, max_single_notional=50_000.0)
    assert all(abs(v) <= 50_000.0 + 1e-6 for v in alloc.values())
    assert abs(sum(alloc.values()) - 500_000.0) < 1e-4


def test_hac_se_exceeds_iid_se_under_positive_autocorrelation():
    rng = np.random.default_rng(42)
    e = rng.normal(size=500)
    x = np.zeros(500)
    for i in range(1, 500):
        x[i] = 0.7 * x[i - 1] + e[i]
    _, se_hac, _, _ = hac_mean_test(x, maxlags=5)
    se_iid = float(np.std(x, ddof=1) / np.sqrt(len(x)))
    assert se_hac > se_iid * 1.4
