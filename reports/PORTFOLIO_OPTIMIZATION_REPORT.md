# Portfolio Construction, 4-Stage Leverage & Sensitivity Report (`PORTFOLIO_OPTIMIZATION_REPORT.md`)

> **Final Hotfix Disclosures**:
> - **Simulated Valuation Exit**: Positions halted for `>= 3` consecutive 8h bars (`24h`) are closed via a **simulated valuation exit** (`last_mark_price × (1 - haircut)`), NOT guaranteed live market execution; adverse haircut sensitivity (`1%–30%`) is reported in Section 3.
> - **BTC Hedge Exception**: `BTCUSDT` hedge is an explicit independent exception to the `5%` single-asset cap (bounded at `<= 40%` of equity and included in the `<= 1.0×` rebalance target gross leverage cap).
> - **4-Stage Leverage Transparency**: Target leverage at rebalance is asserted `<= 1.000×`; post-execution (after tx fees) and intra-period MTM leverage can exceed `1.0×` due to natural price drift and locked positions.
> - **Comparison Baseline**: Compare `04_InvVol_Cap5pct_BTCBetaNeutral` (`+1.72` OOS Sharpe) strictly against the **new baseline** `01_Baseline_Basis_EW_24h` (`+1.23` OOS Sharpe), NOT legacy pre-audit numbers (`0.75`). `2025–2026` is a **non-blind** fixed historical split.

## 1. Main Strategy Comparison (6 bps One-Way Cost)

| Strategy | Full Sharpe | OOS Sharpe (Non-Blind) | OOS Max DD | Avg `|BTC Beta|` | Max BTC Wt | Locked Bars (Max Exp) | Funding Cov % | Max Eq Err |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `01_Baseline_Basis_EW_24h` | `+1.00` | **`+1.23`** | **`-29.43%`** | `0.1045` | `7.5%` | `86` (`11.9%`) | `99.95%` | `$0.000000` |
| `02_RankBuffer_20_35` | `+1.31` | **`+1.58`** | **`-23.41%`** | `0.0966` | `6.4%` | `96` (`11.2%`) | `99.95%` | `$0.000000` |
| `03_InvVol_Cap5pct` | `+1.33` | **`+1.61`** | **`-16.49%`** | `0.0994` | `5.5%` | `96` (`7.2%`) | `99.95%` | `$0.000000` |
| `04_InvVol_Cap5pct_BTCBetaNeutral` | `+1.35` | **`+1.72`** | **`-16.37%`** | `0.0110` | `31.8%` | `96` (`7.0%`) | `99.95%` | `$0.000000` |

## 2. 4-Stage Gross Leverage Audit (Target `<= 1.0×` vs. Post-Exec vs. Intra-Period MTM)

| Strategy | Max Pre-Rebalance Lev | Max Target Lev (Asserted `<=1.0×`) | Max Post-Exec Lev (After Fees) | Max Intra-Period MTM Lev |
| --- | ---: | ---: | ---: | ---: |
| `01_Baseline_Basis_EW_24h` | `1.587×` | **`1.000×`** | `1.001×` | `1.587×` |
| `02_RankBuffer_20_35` | `1.387×` | **`1.000×`** | `1.001×` | `1.387×` |
| `03_InvVol_Cap5pct` | `1.232×` | **`1.000×`** | `1.001×` | `1.232×` |
| `04_InvVol_Cap5pct_BTCBetaNeutral` | `1.208×` | **`1.000×`** | `1.001×` | `1.208×` |

## 3. Adverse Simulated Halt-Exit Price Sensitivity (`04_InvVol_Cap5pct_BTCBetaNeutral`)

| Simulated Exit Haircut | Halt Exits | Full Net Sharpe | OOS Net Sharpe | OOS Max DD |
| ---: | ---: | ---: | ---: | ---: |
| `1%` | `66` | `+1.35` | `+1.72` | `-16.37%` |
| `5%` | `66` | `+1.30` | `+1.65` | `-16.47%` |
| `15%` | `66` | `+1.17` | `+1.48` | `-16.72%` |
| `30%` | `66` | `+0.98` | `+1.22` | `-17.10%` |

## 4. Missing-Funding Holding Exposure & Adverse PnL Sensitivity (`04_InvVol_Cap5pct_BTCBetaNeutral`)

| Adverse Imputation (bps / 8h) | Held Funding Coverage | Missing Pos-Bars | Full Net Sharpe | OOS Net Sharpe |
| ---: | ---: | ---: | ---: | ---: |
| `0 bps` | `99.95%` | `64` | `+1.35` | `+1.72` |
| `10 bps` | `99.95%` | `64` | `+1.35` | `+1.72` |

![Portfolio Optimization](figures/research_02_portfolio_optimization.png)
