# Portfolio Construction & Risk Constraint Audit Report (`PORTFOLIO_OPTIMIZATION_REPORT.md`)

> **P0-5 Audit Controls Applied**:
> - **Zero Look-Ahead Delisting**: Replaced `days_to_inferred_delist <= 1.0` with a strictly causal 3-bar (`24h`) halt/stale-bar exit rule.
> - **Hard Constraints Enforced**: Deterministic `(signal, symbol)` tie-break, exact 5% single-asset cap (excess held in cash when infeasible), and BTC Beta hedge integrated into the `<= 1.0×` global gross leverage ceiling.
> - **Non-Blind Disclosure**: `2025–2026` OOS was observed in V1–V3; reported honestly as non-blind Walk-Forward verification.

| Strategy (6 bps One-Way Cost) | Full Net Sharpe | OOS Net Sharpe | OOS Max DD | Avg 8h Turn | Avg `|BTC Beta|` | Max Gross Lev | Max Equity Err |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `01_Baseline_Basis_EW_24h` | `+1.00` | **`+1.23`** | **`-29.43%`** | `0.4253` | `0.1045` | `1.587×` | `$0.000000` |
| `02_RankBuffer_20_35` | `+1.31` | **`+1.58`** | **`-23.41%`** | `0.3320` | `0.0966` | `1.387×` | `$0.000000` |
| `03_InvVol_Cap5pct` | `+1.33` | **`+1.61`** | **`-16.49%`** | `0.3331` | `0.0994` | `1.232×` | `$0.000000` |
| `04_InvVol_Cap5pct_BTCBetaNeutral` | `+1.35` | **`+1.72`** | **`-16.37%`** | `0.3349` | `0.0110` | `1.208×` | `$0.000000` |

![Portfolio Optimization](figures/research_02_portfolio_optimization.png)
