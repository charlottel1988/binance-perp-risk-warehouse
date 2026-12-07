"""
Gold 层（应用/特征层）构建：DuckDB silver -> gold

贴合真实交易所「风控 + 数据工程 + 数据分析」业务场景：
  1. gold.perp_panel_8h
     - 8h 严格时间对齐宽表（无未来函数、防幸存者偏差：保留已下架合约至最后可交易 K 线）
     - 动态资金费结算间隔归一化（8h / 4h / 1h -> 统一聚合到 8h 周期与年化口径）
     - 5 分钟持仓/大户多空比降频（使用 time_bucket 实现 O(N) 哈希聚合，避免范围连接爆炸）
     - 严格向后滚动的市场风险特征（实现波动率、资金费 Z-Score、基差脱锚、杠杆拥挤度 OI/Vol、流动性衰减比）
     - 前向评估标签（未来 8h/24h 收益、未来 24h 最大回撤、±15% 尾部极端波动事件、距下架天数）

  2. gold.risk_alerts_8h
     - 模拟 CEX 合约风控引擎：4 大规则模块（极端资金费拥挤、基差脱锚、高杠杆挤仓、流动性枯竭/退市预警）
     - 输出综合风险分（0-100）与风险分级（CRITICAL / HIGH / MEDIUM / NORMAL）

  3. gold.delisting_pre_study
     - 专门针对已下架合约的生命周期窗口分析（退市前 30-15天 vs 14-8天 vs 7-0天 vs 正常在交易合约）

用法（在 perp-funding-factors 目录下）：
  python -m src.mart.build_gold
"""
from __future__ import annotations

import os
import sys
import time

import duckdb

DB = os.environ.get("WAREHOUSE", "data/warehouse.duckdb")


def build_gold(con: duckdb.DuckDBPyConnection) -> None:
    t0 = time.time()
    con.execute("SET TimeZone = 'UTC'")
    con.execute("CREATE SCHEMA IF NOT EXISTS gold")

    print("[1/3] 构建 gold.perp_panel_8h（8h 严格对齐特征与风险宽表）...")
    con.execute("""
    CREATE OR REPLACE TABLE gold.perp_panel_8h AS
    WITH funding_8h AS (
        -- 关键工程处理：Binance 极端行情下会把结算间隔从 8h 缩至 4h 或 1h。
        -- 将 (open_time, open_time + 8h] 内的所有结算通过 (funding_time - 1s) 映射到对应 8h K 线，
        -- 既解决多频率对齐，又避免范围 JOIN。
        SELECT
            symbol,
            time_bucket(INTERVAL '8 hours', funding_time - INTERVAL '1 second') AS open_time,
            SUM(funding_rate)                  AS funding_8h_sum,
            SUM(funding_rate) * 3.0 * 365.0    AS funding_annualized,
            COUNT(*)                           AS n_settlements,
            MIN(interval_h)                    AS min_interval_h,
            (MIN(interval_h) < 8)              AS funding_regime_shifted
        FROM silver.funding
        GROUP BY 1, 2
    ),
    metrics_8h AS (
        -- 将 5 分钟高频持仓与多空比降频到 8h 窗口 [open_time, open_time + 8h)，无未来函数。
        -- 根据 DQ 报告发现 28,991 行（0.121%）非正脏数据，在聚合层做防御性置空清洗。
        SELECT
            symbol,
            time_bucket(INTERVAL '8 hours', ts) AS open_time,
            arg_max(CASE WHEN oi_usd > 0 THEN oi_usd END, ts)                 AS oi_usd_close,
            AVG(CASE WHEN oi_usd > 0 THEN oi_usd END)                         AS oi_usd_mean,
            MAX(CASE WHEN oi_usd > 0 THEN oi_usd END)                         AS oi_usd_max,
            arg_max(CASE WHEN top_acct_ls > 0 THEN top_acct_ls END, ts)       AS top_acct_ls_close,
            arg_max(CASE WHEN top_pos_ls > 0 THEN top_pos_ls END, ts)         AS top_pos_ls_close,
            arg_max(CASE WHEN global_acct_ls > 0 THEN global_acct_ls END, ts) AS global_acct_ls_close,
            AVG(CASE WHEN taker_buy_sell > 0 THEN taker_buy_sell END)         AS taker_buy_sell_mean,
            COUNT(*)                                                          AS n_metrics_pts
        FROM silver.metrics_5m
        GROUP BY 1, 2
    ),
    base AS (
        SELECT
            k.symbol,
            k.open_time,
            k.open,
            k.high,
            k.low,
            k.close,
            k.volume,
            k.quote_volume,
            k.n_trades,
            k.taker_buy_quote,
            k.taker_buy_quote / NULLIF(k.quote_volume, 0) AS taker_buy_ratio,
            -- 溢价指数（永续相对现货指数的基差）
            p.prem_open,
            p.prem_high,
            p.prem_low,
            p.prem_close,
            -- 资金费率（已按 8h 归一化）
            f.funding_8h_sum,
            f.funding_annualized,
            COALESCE(f.n_settlements, 0)                  AS n_settlements,
            f.min_interval_h,
            COALESCE(f.funding_regime_shifted, FALSE)     AS funding_regime_shifted,
            -- 持仓与多空结构
            m.oi_usd_close,
            m.oi_usd_mean,
            m.oi_usd_max,
            m.top_acct_ls_close,
            m.top_pos_ls_close,
            m.global_acct_ls_close,
            m.taker_buy_sell_mean,
            COALESCE(m.n_metrics_pts, 0)                  AS n_metrics_pts,
            -- 核心风控衍生比值：
            -- 1) 大户持仓多空比 / 全市场散户账户多空比 -> 聪明钱与散户背离度
            m.top_pos_ls_close / NULLIF(m.global_acct_ls_close, 0) AS smart_money_divergence,
            -- 2) 持仓价值 / 8h 成交额 -> 杠杆拥挤度与流动性承接风险
            m.oi_usd_close / NULLIF(k.quote_volume, 0)             AS oi_to_vol_ratio,
            -- 合约生命周期属性（来自维表）
            d.is_delisted,
            d.last_tradable_bar,
            CASE
                WHEN d.is_delisted
                THEN DATE_DIFF('hour', k.open_time, d.last_tradable_bar) / 24.0
                ELSE NULL
            END AS days_to_delist
        FROM silver.klines_8h k
        LEFT JOIN silver.premium_8h p USING (symbol, open_time)
        LEFT JOIN funding_8h f USING (symbol, open_time)
        LEFT JOIN metrics_8h m USING (symbol, open_time)
        LEFT JOIN silver.dim_symbol d USING (symbol)
        WHERE k.is_tradable = TRUE
    ),
    returns_and_deltas AS (
        SELECT
            *,
            -- 当期 8h 收益率（已实现，无未来函数）
            close / NULLIF(LAG(close, 1) OVER w, 0) - 1.0 AS ret_8h,
            -- 当期 8h 持仓量变化率
            oi_usd_close / NULLIF(LAG(oi_usd_close, 1) OVER w, 0) - 1.0 AS oi_change_8h,
            -- 当期振幅（高-低)/开
            (high - low) / NULLIF(open, 0) AS bar_range_8h,
            -- 前向评估标签（仅用于风控策略/因子回测评估，严禁作为特征输入！）
            LEAD(close, 1) OVER w / NULLIF(close, 0) - 1.0 AS fwd_ret_8h,
            LEAD(close, 3) OVER w / NULLIF(close, 0) - 1.0 AS fwd_ret_24h,
            -- 未来 24h（下 3 根 8h K 线）盘中最大跌幅（衡量多头强平风险）
            LEAST(
                LEAD(low, 1) OVER w,
                LEAD(low, 2) OVER w,
                LEAD(low, 3) OVER w
            ) / NULLIF(close, 0) - 1.0 AS fwd_max_drawdown_24h,
            -- 未来 24h 盘中最大涨幅（衡量空头逼空/轧空风险）
            GREATEST(
                LEAD(high, 1) OVER w,
                LEAD(high, 2) OVER w,
                LEAD(high, 3) OVER w
            ) / NULLIF(close, 0) - 1.0 AS fwd_max_runup_24h,
            -- 下期资金费（用于计算含资金费净收益）
            LEAD(funding_8h_sum, 1) OVER w AS fwd_funding_8h
        FROM base
        WINDOW w AS (PARTITION BY symbol ORDER BY open_time)
    ),
    rolling_features AS (
        SELECT
            *,
            -- 7 天（21 根 8h）实现波动率
            STDDEV_SAMP(ret_8h) OVER (
                PARTITION BY symbol ORDER BY open_time ROWS BETWEEN 20 PRECEDING AND CURRENT ROW
            ) * SQRT(3.0 * 365.0) AS rv_7d_ann,
            -- 30 天（90 根 8h）滚动资金费率 Z-Score
            (funding_8h_sum - AVG(funding_8h_sum) OVER w30)
                / NULLIF(STDDEV_SAMP(funding_8h_sum) OVER w30, 0) AS funding_zscore_30d,
            -- 30 天滚动基差（溢价指数）Z-Score
            (prem_close - AVG(prem_close) OVER w30)
                / NULLIF(STDDEV_SAMP(prem_close) OVER w30, 0) AS basis_zscore_30d,
            -- 30 天滚动 OI 变化率 Z-Score
            (oi_change_8h - AVG(oi_change_8h) OVER w30)
                / NULLIF(STDDEV_SAMP(oi_change_8h) OVER w30, 0) AS oi_change_zscore_30d,
            -- 流动性衰减指标：近 7d 均成交额 / 近 30d 均成交额
            AVG(quote_volume) OVER w7  AS quote_vol_7d_avg,
            AVG(quote_volume) OVER w30 AS quote_vol_30d_avg,
            AVG(quote_volume) OVER w7 / NULLIF(AVG(quote_volume) OVER w30, 0) AS vol_ratio_7d_30d,
            -- 尾部风险事件标签：未来 24h 涨跌幅绝对值 >= 15% 或盘中最大回撤 <= -15%
            CASE
                WHEN fwd_ret_24h IS NULL THEN NULL
                WHEN ABS(fwd_ret_24h) >= 0.15 OR fwd_max_drawdown_24h <= -0.15 OR fwd_max_runup_24h >= 0.20
                THEN TRUE
                ELSE FALSE
            END AS fwd_tail_risk_24h
        FROM returns_and_deltas
        WINDOW
            w7  AS (PARTITION BY symbol ORDER BY open_time ROWS BETWEEN 20 PRECEDING AND CURRENT ROW),
            w30 AS (PARTITION BY symbol ORDER BY open_time ROWS BETWEEN 89 PRECEDING AND CURRENT ROW)
    )
    SELECT
        *,
        -- 截面流动性分位（0=最冷门小币，1=BTC/ETH 主流币）
        PERCENT_RANK() OVER (PARTITION BY open_time ORDER BY quote_vol_7d_avg) AS cross_sec_vol_rank
    FROM rolling_features
    """)
    n_panel = con.execute("SELECT COUNT(*), COUNT(DISTINCT symbol) FROM gold.perp_panel_8h").fetchone()
    print(f"      完成：{n_panel[0]:,} 行，覆盖 {n_panel[1]} 个合约")

    print("[2/3] 构建 gold.risk_alerts_8h（合约市场风控规则引擎与风险评分）...")
    con.execute("""
    CREATE OR REPLACE TABLE gold.risk_alerts_8h AS
    WITH scored AS (
        SELECT
            symbol,
            open_time,
            close,
            quote_volume,
            quote_vol_7d_avg,
            cross_sec_vol_rank,
            is_delisted,
            days_to_delist,
            funding_8h_sum,
            funding_annualized,
            funding_zscore_30d,
            funding_regime_shifted,
            prem_close,
            basis_zscore_30d,
            oi_usd_close,
            oi_change_8h,
            oi_to_vol_ratio,
            top_pos_ls_close,
            smart_money_divergence,
            vol_ratio_7d_30d,
            rv_7d_ann,
            bar_range_8h,
            taker_buy_ratio,
            fwd_ret_24h,
            fwd_max_drawdown_24h,
            fwd_max_runup_24h,
            fwd_tail_risk_24h,

            -- 规则 1：极端资金费拥挤（单期 |funding| >= 0.1% 即年化 >109%，或 30d Z-Score >= 3 且伴随调频/极端）
            (ABS(COALESCE(funding_8h_sum, 0)) >= 0.001
             OR (ABS(COALESCE(funding_zscore_30d, 0)) >= 3.0 AND ABS(COALESCE(funding_8h_sum, 0)) >= 0.0004)
             OR funding_regime_shifted) AS flag_extreme_funding,

            -- 规则 2：永续相对现货基差严重脱锚（溢价/折价 >= 50 bps 或 30d Z-Score >= 3.5）
            (ABS(COALESCE(prem_close, 0)) >= 0.005
             OR (ABS(COALESCE(basis_zscore_30d, 0)) >= 3.5 AND ABS(COALESCE(prem_close, 0)) >= 0.002)) AS flag_basis_depeg,

            -- 规则 3：高杠杆拥挤 / 挤仓风险（持仓骤增 > 15% 且 OI/Vol > 2.5 或大户多空极度偏斜）
            (COALESCE(oi_change_8h, 0) >= 0.15
             AND (COALESCE(oi_to_vol_ratio, 0) >= 2.5
                  OR ABS(LN(NULLIF(top_pos_ls_close, 0))) >= 0.5)) AS flag_leverage_squeeze,

            -- 规则 4：流动性枯竭 / 退市前兆（7d 成交额跌至 30d 均值的 25% 以下且日均成交额偏低）
            (COALESCE(vol_ratio_7d_30d, 1.0) <= 0.25
             AND COALESCE(quote_vol_7d_avg, 0) < 1000000.0) AS flag_liquidity_dryup,

            -- 规则 5：高波动率 regimes（7d 年化实现波动率 >= 150%）
            (COALESCE(rv_7d_ann, 0) >= 1.50) AS flag_extreme_vol
        FROM gold.perp_panel_8h
    ),
    composite AS (
        SELECT
            *,
            -- 综合风险评分（0-100，可解释加权）
            LEAST(100.0,
                (CASE WHEN flag_extreme_funding  THEN 28.0 ELSE 0.0 END)
              + (CASE WHEN flag_basis_depeg      THEN 25.0 ELSE 0.0 END)
              + (CASE WHEN flag_leverage_squeeze THEN 22.0 ELSE 0.0 END)
              + (CASE WHEN flag_liquidity_dryup  THEN 15.0 ELSE 0.0 END)
              + (CASE WHEN flag_extreme_vol      THEN 20.0 ELSE 0.0 END)
              + LEAST(10.0, ABS(COALESCE(funding_zscore_30d, 0)) * 2.0)
            ) AS risk_score
        FROM scored
    )
    SELECT
        *,
        CASE
            WHEN risk_score >= 60 THEN 'CRITICAL'
            WHEN risk_score >= 35 THEN 'HIGH'
            WHEN risk_score >= 20 THEN 'MEDIUM'
            ELSE 'NORMAL'
        END AS risk_tier
    FROM composite
    """)
    tiers = con.execute("""
        SELECT risk_tier, COUNT(*) AS n,
               ROUND(100.0 * AVG(CASE WHEN fwd_tail_risk_24h THEN 1.0 ELSE 0.0 END), 2) AS tail_risk_rate_pct
        FROM gold.risk_alerts_8h
        WHERE fwd_tail_risk_24h IS NOT NULL
        GROUP BY 1
        ORDER BY CASE risk_tier WHEN 'CRITICAL' THEN 1 WHEN 'HIGH' THEN 2 WHEN 'MEDIUM' THEN 3 ELSE 4 END
    """).fetchall()
    for tier, n, rate in tiers:
        print(f"      {tier:10s}: {n:>9,} bars · 未来 24h 尾部极端波动命中率 {rate:.2f}%")

    print("[3/3] 构建 gold.delisting_pre_study（已下架合约退市前风险衰减研究）...")
    con.execute("""
    CREATE OR REPLACE TABLE gold.delisting_pre_study AS
    SELECT
        CASE
            WHEN NOT is_delisted THEN '0_Active_Control'
            WHEN days_to_delist <= 7  THEN '1_Delist_0_7d'
            WHEN days_to_delist <= 14 THEN '2_Delist_8_14d'
            WHEN days_to_delist <= 30 THEN '3_Delist_15_30d'
            ELSE '4_Delist_30d_plus'
        END AS lifecycle_bucket,
        COUNT(*)                                                    AS n_bars,
        COUNT(DISTINCT symbol)                                      AS n_symbols,
        MEDIAN(quote_volume)                                        AS median_8h_vol_usd,
        AVG(vol_ratio_7d_30d)                                       AS avg_vol_ratio_7d_30d,
        AVG(rv_7d_ann)                                              AS avg_rv_7d_ann,
        AVG(ABS(funding_8h_sum)) * 10000.0                          AS avg_abs_funding_bps,
        AVG(ABS(prem_close)) * 10000.0                              AS avg_abs_basis_bps,
        AVG(CASE WHEN fwd_tail_risk_24h THEN 1.0 ELSE 0.0 END)      AS tail_risk_24h_rate,
        AVG(CASE WHEN flag_liquidity_dryup THEN 1.0 ELSE 0.0 END)   AS liquidity_dryup_flag_rate,
        AVG(risk_score)                                             AS avg_risk_score
    FROM gold.risk_alerts_8h
    GROUP BY 1
    ORDER BY 1
    """)
    print(f"Gold 层全部构建完成，耗时 {time.time() - t0:.1f} 秒。")


def main() -> int:
    con = duckdb.connect(DB)
    try:
        build_gold(con)
    finally:
        con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
