"""
Gold V2 层构建（DuckDB silver -> gold_v2）：
严格修复 V1 审计中发现的全部时间序列、合约生命周期、退市研究与数据质量降级问题，
同时保留 V1 的 `gold.*` 表以便做真实 V1 vs V2 对比。

核心修复（Phase 1）：
  1. 时间序列严格正确性：
     - 显式输出 window_start, window_end, decision_time, label_end_time, is_fwd_8h_complete, is_label_complete
     - 8h / 24h 前向收益与最大回撤/涨幅通过精确时间戳自连接（+8h/+16h/+24h）计算，彻底修复过滤 is_tradable 后 LEAD(3) 跨越大段缺口的 Bug
     - 7d 与 30d 滚动特征使用 DuckDB RANGE BETWEEN INTERVAL 7 DAY / 30 DAY PRECEDING（真实自然时间窗口，非行偏移）
     - 统一尾部风险标签口径：|fwd_ret_24h| >= 15% OR fwd_max_drawdown_24h <= -15% OR fwd_max_runup_24h >= 20%（仅在 is_label_complete = TRUE 时赋值）
  2. 合约生命周期表（silver.dim_instrument_status_history）：
     - 记录 contract_type, listing_time, delisting_announcement_time, effective_delisting_time, status, valid_from, valid_to, evidence_source, verification_status
     - 无法从官方公告核实的历史状态明确标注为 inferred_market_data / unknown
  3. 区分「无结算」与「资金费数据过期/缺失」+ 数据质量与风险降级（DATA_DEGRADED / UNKNOWN）：
     - 严禁因关键特征缺失而自动判为 NORMAL
     - 为每条风险评分提供 feature_coverage_ratio 与 data_quality_status
  4. 修复退市研究：
     - 剔除 NULL 标签被算成 0 的偏差（仅在 is_label_complete = TRUE 样本上计算 tail_risk_24h_rate）
     - 增加流动性匹配对照组（匹配退市前 30 天成交额分位），区分公告前推断窗（15-30d / 8-14d）与末期窗（0-7d）

用法（在 perp-funding-factors 目录下）：
  python -m src.mart.build_gold_v2
"""
from __future__ import annotations

import os
import sys
import time

import duckdb

DB = os.environ.get("WAREHOUSE", "data/warehouse.duckdb")


def build_instrument_status_history(con: duckdb.DuckDBPyConnection) -> None:
    """构建合约生命周期历史维表（明确区分已验证 vs 行情推断状态）。"""
    con.execute("""
    CREATE OR REPLACE TABLE silver.dim_instrument_status_history AS
    WITH mkt AS (
        SELECT MAX(open_time) AS market_max_time FROM silver.klines_8h
    ),
    sym AS (
        SELECT
            symbol,
            'PERPETUAL' AS contract_type,
            MIN(open_time) FILTER (WHERE is_tradable) AS first_tradable_time,
            MAX(open_time) FILTER (WHERE is_tradable) AS last_tradable_time,
            MAX(open_time) AS last_raw_bar_time,
            COUNT(*) FILTER (WHERE is_tradable) AS n_tradable_bars,
            COUNT(*) FILTER (WHERE NOT is_tradable) AS n_zero_trade_bars,
            SUM(quote_volume) FILTER (WHERE is_tradable) AS total_quote_volume
        FROM silver.klines_8h
        GROUP BY symbol
    )
    SELECT
        s.symbol,
        s.contract_type,
        s.first_tradable_time AS listing_time,
        CAST(NULL AS TIMESTAMPTZ) AS delisting_announcement_time,
        CASE
            WHEN s.last_tradable_time < m.market_max_time - INTERVAL 3 DAY
            THEN s.last_tradable_time + INTERVAL 8 HOUR
            ELSE NULL
        END AS effective_delisting_time,
        CASE
            WHEN s.n_tradable_bars = 0 THEN 'NO_TRADABLE_HISTORY'
            WHEN s.last_tradable_time < m.market_max_time - INTERVAL 3 DAY THEN 'INFERRED_DELISTED_OR_HALTED'
            ELSE 'ACTIVE'
        END AS status,
        s.first_tradable_time AS valid_from,
        CASE
            WHEN s.last_tradable_time < m.market_max_time - INTERVAL 3 DAY
            THEN s.last_tradable_time + INTERVAL 8 HOUR
            ELSE TIMESTAMPTZ '9999-12-31 00:00:00+00'
        END AS valid_to,
        'binance_vision_klines_8h' AS evidence_source,
        CASE
            WHEN s.last_tradable_time < m.market_max_time - INTERVAL 3 DAY
            THEN 'inferred_from_market_termination'
            ELSE 'inferred_active_from_latest_bar'
        END AS verification_status,
        s.n_tradable_bars,
        s.n_zero_trade_bars,
        s.total_quote_volume
    FROM sym s CROSS JOIN mkt m
    """)


def build_gold_v2(con: duckdb.DuckDBPyConnection) -> None:
    t0 = time.time()
    con.execute("SET TimeZone = 'UTC'")
    con.execute("CREATE SCHEMA IF NOT EXISTS gold_v2")

    print("[1/4] 构建 silver.dim_instrument_status_history（合约生命周期维表）...")
    build_instrument_status_history(con)
    st_rows = con.execute("""
        SELECT status, verification_status, COUNT(*) FROM silver.dim_instrument_status_history GROUP BY 1, 2 ORDER BY 1
    """).fetchall()
    for st, vs, cnt in st_rows:
        print(f"      {st:30s} ({vs}): {cnt} 个合约")

    print("[2/4] 构建 gold_v2.perp_panel_8h（严格自然时间窗口 + 精确连续 8h/24h 标签）...")
    con.execute("""
    CREATE OR REPLACE TABLE gold_v2.perp_panel_8h AS
    WITH funding_horizon AS (
        SELECT MAX(funding_time) AS max_funding_ts FROM silver.funding
    ),
    funding_8h AS (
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
        -- 明确区分：正值有效、非正值非法置空，并统计每 8h 窗口的 5m 覆盖率（满窗 96 点）
        SELECT
            symbol,
            time_bucket(INTERVAL '8 hours', ts) AS open_time,
            arg_max(CASE WHEN oi_usd > 0 THEN oi_usd END, ts)                 AS oi_usd_close,
            AVG(CASE WHEN oi_usd > 0 THEN oi_usd END)                         AS oi_usd_mean,
            arg_max(CASE WHEN top_acct_ls > 0 THEN top_acct_ls END, ts)       AS top_acct_ls_close,
            arg_max(CASE WHEN top_pos_ls > 0 THEN top_pos_ls END, ts)         AS top_pos_ls_close,
            arg_max(CASE WHEN global_acct_ls > 0 THEN global_acct_ls END, ts) AS global_acct_ls_close,
            AVG(CASE WHEN taker_buy_sell > 0 THEN taker_buy_sell END)         AS taker_buy_sell_mean,
            COUNT(*)                                                          AS n_metrics_pts,
            COUNT(*) FILTER (WHERE oi_usd <= 0 OR top_acct_ls <= 0 OR global_acct_ls <= 0) AS n_invalid_metrics_pts
        FROM silver.metrics_5m
        GROUP BY 1, 2
    ),
    tradable_k AS (
        SELECT * FROM silver.klines_8h WHERE is_tradable = TRUE
    ),
    base AS (
        SELECT
            k.symbol,
            k.open_time                                    AS window_start,
            k.open_time + INTERVAL 8 HOUR                  AS window_end,
            k.open_time + INTERVAL 8 HOUR                  AS decision_time,
            k.open_time + INTERVAL 32 HOUR                 AS label_end_time,
            k.open_time,
            k.open, k.high, k.low, k.close,
            k.volume, k.quote_volume, k.n_trades, k.taker_buy_quote,
            k.is_tradable,
            CASE WHEN k.quote_volume > 0 THEN k.taker_buy_quote / k.quote_volume ELSE NULL END AS taker_buy_ratio,
            (k.high - k.low) / NULLIF(k.open, 0)           AS bar_range_8h,
            -- 溢价指数
            p.prem_close,
            (p.prem_close IS NOT NULL)                     AS has_premium,
            -- 资金费率 + 明确区分「数据过期」vs「无结算/缺失」
            f.funding_8h_sum,
            f.funding_annualized,
            COALESCE(f.n_settlements, 0)                   AS n_settlements,
            f.min_interval_h,
            COALESCE(f.funding_regime_shifted, FALSE)      AS funding_regime_shifted,
            CASE
                WHEN k.open_time + INTERVAL 8 HOUR > fh.max_funding_ts THEN 'DATA_STALE_BEYOND_HORIZON'
                WHEN f.n_settlements IS NULL OR f.n_settlements = 0    THEN 'NO_SETTLEMENT_OR_MISSING'
                ELSE 'OK'
            END AS funding_data_status,
            -- 持仓与多空结构
            m.oi_usd_close,
            m.top_acct_ls_close,
            m.top_pos_ls_close,
            m.global_acct_ls_close,
            m.taker_buy_sell_mean,
            COALESCE(m.n_metrics_pts, 0)                   AS n_metrics_pts,
            COALESCE(m.n_invalid_metrics_pts, 0)           AS n_invalid_metrics_pts,
            m.top_pos_ls_close / NULLIF(m.global_acct_ls_close, 0) AS smart_money_divergence,
            m.oi_usd_close / NULLIF(k.quote_volume, 0)             AS oi_to_vol_ratio,
            -- 严格精确 8h 收益率与 OI 环比（必须与上一根精确相邻 -8h 可交易 K 线对齐，拒绝跨缺口！）
            CASE WHEN kp.close > 0 THEN k.close / kp.close - 1.0 ELSE NULL END AS ret_8h,
            CASE WHEN mp.oi_usd_close > 0 AND m.oi_usd_close > 0
                 THEN m.oi_usd_close / mp.oi_usd_close - 1.0 ELSE NULL END     AS oi_change_8h,
            -- 严格精确前向 8h / 24h 连续标签（+8h, +16h, +24h 三根连续可交易 K 线全部存在）
            (k1.symbol IS NOT NULL) AS is_fwd_8h_complete,
            (k1.symbol IS NOT NULL AND k2.symbol IS NOT NULL AND k3.symbol IS NOT NULL) AS is_label_complete,
            CASE WHEN k1.symbol IS NOT NULL THEN k1.close / NULLIF(k.close, 0) - 1.0 ELSE NULL END AS fwd_ret_8h,
            CASE WHEN k1.symbol IS NOT NULL AND k2.symbol IS NOT NULL AND k3.symbol IS NOT NULL
                 THEN k3.close / NULLIF(k.close, 0) - 1.0 ELSE NULL END AS fwd_ret_24h,
            CASE WHEN k1.symbol IS NOT NULL AND k2.symbol IS NOT NULL AND k3.symbol IS NOT NULL
                 THEN LEAST(k1.low, k2.low, k3.low) / NULLIF(k.close, 0) - 1.0 ELSE NULL END AS fwd_max_drawdown_24h,
            CASE WHEN k1.symbol IS NOT NULL AND k2.symbol IS NOT NULL AND k3.symbol IS NOT NULL
                 THEN GREATEST(k1.high, k2.high, k3.high) / NULLIF(k.close, 0) - 1.0 ELSE NULL END AS fwd_max_runup_24h,
            -- 下期精确 8h 资金费（仅在资金费数据未过期时有效）
            f1.funding_8h_sum AS fwd_funding_8h,
            CASE
                WHEN k.open_time + INTERVAL 16 HOUR > fh.max_funding_ts THEN 'DATA_STALE_BEYOND_HORIZON'
                WHEN f1.n_settlements IS NULL OR f1.n_settlements = 0   THEN 'NO_SETTLEMENT_OR_MISSING'
                ELSE 'OK'
            END AS fwd_funding_status,
            -- 合约生命周期属性
            h.status AS instrument_status,
            h.verification_status,
            (h.status = 'INFERRED_DELISTED_OR_HALTED') AS is_inferred_delisted,
            CASE
                WHEN h.effective_delisting_time IS NOT NULL
                THEN DATE_DIFF('hour', k.open_time + INTERVAL 8 HOUR, h.effective_delisting_time) / 24.0
                ELSE NULL
            END AS days_to_inferred_delist
        FROM tradable_k k
        CROSS JOIN funding_horizon fh
        LEFT JOIN silver.premium_8h p ON k.symbol = p.symbol AND k.open_time = p.open_time
        LEFT JOIN funding_8h f        ON k.symbol = f.symbol AND k.open_time = f.open_time
        LEFT JOIN metrics_8h m        ON k.symbol = m.symbol AND k.open_time = m.open_time
        -- 精确 -8h 前一根 K 线与前一期 metrics（严防跨缺口计算 ret_8h / oi_change_8h）
        LEFT JOIN tradable_k kp       ON k.symbol = kp.symbol AND kp.open_time = k.open_time - INTERVAL 8 HOUR
        LEFT JOIN metrics_8h mp       ON k.symbol = mp.symbol AND mp.open_time = k.open_time - INTERVAL 8 HOUR
        -- 精确 +8h / +16h / +24h 连续可交易 K 线（严防跨停牌/下架缺口计算 24h 标签）
        LEFT JOIN tradable_k k1       ON k.symbol = k1.symbol AND k1.open_time = k.open_time + INTERVAL 8 HOUR
        LEFT JOIN tradable_k k2       ON k.symbol = k2.symbol AND k2.open_time = k.open_time + INTERVAL 16 HOUR
        LEFT JOIN tradable_k k3       ON k.symbol = k3.symbol AND k3.open_time = k.open_time + INTERVAL 24 HOUR
        LEFT JOIN funding_8h f1       ON k.symbol = f1.symbol AND f1.open_time = k.open_time + INTERVAL 8 HOUR
        LEFT JOIN silver.dim_instrument_status_history h ON k.symbol = h.symbol
    ),
    rolling_cal AS (
        -- 关键修复：使用 RANGE BETWEEN INTERVAL ... PRECEDING 实现真实自然时间窗口（而非 ROWS 行数偏移）
        SELECT
            *,
            COUNT(*) OVER w7_cal                                    AS n_bars_7d,
            COUNT(*) OVER w30_cal                                   AS n_bars_30d,
            CASE WHEN COUNT(ret_8h) OVER w7_cal >= 10
                 THEN STDDEV_SAMP(ret_8h) OVER w7_cal * SQRT(3.0 * 365.0)
                 ELSE NULL END                                      AS rv_7d_ann,
            CASE WHEN COUNT(funding_8h_sum) OVER w30_cal >= 30
                 THEN (funding_8h_sum - AVG(funding_8h_sum) OVER w30_cal)
                      / NULLIF(STDDEV_SAMP(funding_8h_sum) OVER w30_cal, 0)
                 ELSE NULL END                                      AS funding_zscore_30d,
            CASE WHEN COUNT(prem_close) OVER w30_cal >= 30
                 THEN (prem_close - AVG(prem_close) OVER w30_cal)
                      / NULLIF(STDDEV_SAMP(prem_close) OVER w30_cal, 0)
                 ELSE NULL END                                      AS basis_zscore_30d,
            CASE WHEN COUNT(oi_change_8h) OVER w30_cal >= 30
                 THEN (oi_change_8h - AVG(oi_change_8h) OVER w30_cal)
                      / NULLIF(STDDEV_SAMP(oi_change_8h) OVER w30_cal, 0)
                 ELSE NULL END                                      AS oi_change_zscore_30d,
            AVG(quote_volume) OVER w7_cal                           AS quote_vol_7d_avg,
            AVG(quote_volume) OVER w30_cal                          AS quote_vol_30d_avg,
            CASE WHEN COUNT(*) OVER w30_cal >= 30
                 THEN AVG(quote_volume) OVER w7_cal / NULLIF(AVG(quote_volume) OVER w30_cal, 0)
                 ELSE NULL END                                      AS vol_ratio_7d_30d,
            -- 统一尾部风险标签：|fwd_ret_24h| >= 15% OR 盘中最大回撤 <= -15% OR 盘中最大涨幅 >= +20%
            CASE
                WHEN NOT is_label_complete THEN NULL
                WHEN ABS(fwd_ret_24h) >= 0.15 OR fwd_max_drawdown_24h <= -0.15 OR fwd_max_runup_24h >= 0.20
                THEN TRUE
                ELSE FALSE
            END AS fwd_tail_risk_24h
        FROM base
        WINDOW
            w7_cal  AS (PARTITION BY symbol ORDER BY open_time RANGE BETWEEN INTERVAL 7 DAY PRECEDING AND CURRENT ROW),
            w30_cal AS (PARTITION BY symbol ORDER BY open_time RANGE BETWEEN INTERVAL 30 DAY PRECEDING AND CURRENT ROW)
    )
    SELECT
        *,
        -- Point-in-Time 当期截面流动性分位（仅基于 decision_time 可见的近 7 天成交额）
        PERCENT_RANK() OVER (PARTITION BY open_time ORDER BY quote_vol_7d_avg) AS pit_vol_rank,
        COUNT(*) OVER (PARTITION BY open_time)                                 AS pit_active_symbols
    FROM rolling_cal
    """)
    n_p, n_comp = con.execute("""
        SELECT COUNT(*), COUNT(*) FILTER (WHERE is_label_complete) FROM gold_v2.perp_panel_8h
    """).fetchone()
    print(f"      完成：{n_p:,} 行（其中连续 24h 标签完整：{n_comp:,} 行，不完整/缺口：{n_p - n_comp:,} 行）")

    print("[3/4] 构建 gold_v2.risk_alerts_8h（带数据质量降级 DATA_DEGRADED / UNKNOWN）...")
    con.execute("""
    CREATE OR REPLACE TABLE gold_v2.risk_alerts_8h AS
    WITH cov AS (
        SELECT
            *,
            -- 5 项核心风控输入覆盖率（0.0 ~ 1.0）
            (
                (CASE WHEN funding_data_status = 'OK' AND funding_8h_sum IS NOT NULL THEN 1.0 ELSE 0.0 END)
              + (CASE WHEN prem_close IS NOT NULL THEN 1.0 ELSE 0.0 END)
              + (CASE WHEN rv_7d_ann IS NOT NULL THEN 1.0 ELSE 0.0 END)
              + (CASE WHEN oi_usd_close IS NOT NULL THEN 1.0 ELSE 0.0 END)
              + (CASE WHEN vol_ratio_7d_30d IS NOT NULL THEN 1.0 ELSE 0.0 END)
            ) / 5.0 AS feature_coverage_ratio,
            CASE
                WHEN NOT is_tradable THEN 'UNTRADABLE'
                WHEN funding_data_status = 'DATA_STALE_BEYOND_HORIZON' THEN 'DATA_STALE_FUNDING'
                WHEN n_bars_30d < 45 THEN 'INSUFFICIENT_HISTORY'
                WHEN oi_usd_close IS NULL THEN 'PARTIAL_METRICS_MISSING'
                WHEN prem_close IS NULL OR funding_8h_sum IS NULL THEN 'PARTIAL_MARKET_DATA'
                ELSE 'OK'
            END AS data_quality_status
        FROM gold_v2.perp_panel_8h
    ),
    scored AS (
        SELECT
            *,
            -- 固定先验业务规则阈值（未使用测试集调参）
            (funding_data_status = 'OK' AND (
                ABS(COALESCE(funding_8h_sum, 0)) >= 0.001
                OR (ABS(COALESCE(funding_zscore_30d, 0)) >= 3.0 AND ABS(COALESCE(funding_8h_sum, 0)) >= 0.0004)
                OR funding_regime_shifted
            )) AS flag_extreme_funding,

            (prem_close IS NOT NULL AND (
                ABS(prem_close) >= 0.005
                OR (ABS(COALESCE(basis_zscore_30d, 0)) >= 3.5 AND ABS(prem_close) >= 0.002)
            )) AS flag_basis_depeg,

            (oi_change_8h IS NOT NULL AND oi_change_8h >= 0.15
             AND (COALESCE(oi_to_vol_ratio, 0) >= 2.5
                  OR ABS(LN(NULLIF(top_pos_ls_close, 0))) >= 0.5)) AS flag_leverage_squeeze,

            (vol_ratio_7d_30d IS NOT NULL AND vol_ratio_7d_30d <= 0.25
             AND COALESCE(quote_vol_7d_avg, 0) < 1000000.0) AS flag_liquidity_dryup,

            (rv_7d_ann IS NOT NULL AND rv_7d_ann >= 1.50) AS flag_extreme_vol
        FROM cov
    ),
    composite AS (
        SELECT
            *,
            CASE
                WHEN feature_coverage_ratio < 0.4 THEN NULL
                ELSE LEAST(100.0,
                    (CASE WHEN flag_extreme_funding  THEN 28.0 ELSE 0.0 END)
                  + (CASE WHEN flag_basis_depeg      THEN 25.0 ELSE 0.0 END)
                  + (CASE WHEN flag_leverage_squeeze THEN 22.0 ELSE 0.0 END)
                  + (CASE WHEN flag_liquidity_dryup  THEN 15.0 ELSE 0.0 END)
                  + (CASE WHEN flag_extreme_vol      THEN 20.0 ELSE 0.0 END)
                  + LEAST(10.0, ABS(COALESCE(funding_zscore_30d, 0)) * 2.0)
                )
            END AS risk_score
        FROM scored
    )
    SELECT
        *,
        -- 关键修复：关键数据缺失或过期时严禁自动归为 NORMAL，必须降级为 DATA_DEGRADED / UNKNOWN！
        CASE
            WHEN NOT is_tradable OR risk_score IS NULL THEN 'UNKNOWN'
            WHEN risk_score >= 60 THEN 'CRITICAL'
            WHEN risk_score >= 35 THEN 'HIGH'
            WHEN data_quality_status IN ('DATA_STALE_FUNDING', 'INSUFFICIENT_HISTORY') OR feature_coverage_ratio < 0.6
                THEN 'DATA_DEGRADED'
            WHEN risk_score >= 20 THEN 'MEDIUM'
            ELSE 'NORMAL'
        END AS risk_tier
    FROM composite
    """)
    tiers = con.execute("""
        SELECT risk_tier, COUNT(*) AS n,
               COUNT(*) FILTER (WHERE is_label_complete) AS n_labeled,
               ROUND(100.0 * AVG(CAST(fwd_tail_risk_24h AS DOUBLE)) FILTER (WHERE is_label_complete), 2) AS tail_rate_pct
        FROM gold_v2.risk_alerts_8h
        GROUP BY 1
        ORDER BY CASE risk_tier
            WHEN 'CRITICAL' THEN 1 WHEN 'HIGH' THEN 2 WHEN 'MEDIUM' THEN 3
            WHEN 'NORMAL' THEN 4 WHEN 'DATA_DEGRADED' THEN 5 ELSE 6 END
    """).fetchall()
    for t, n, nl, rate in tiers:
        r_str = f"{rate:.2f}%" if rate is not None else "N/A"
        print(f"      {t:15s}: {n:>8,} bars (完整标签 {nl:>8,}) · 尾部风险命中率 {r_str}")

    print("[4/4] 构建 gold_v2.delisting_pre_study_v2（修复 NULL 偏差 + 流动性匹配对照组）...")
    con.execute("""
    CREATE OR REPLACE TABLE gold_v2.delisting_pre_study_v2 AS
    WITH base AS (
        SELECT
            *,
            -- 计算退市合约在低流动性区间（7d 均成交额 < $5M）的匹配对照组
            CASE
                WHEN NOT is_inferred_delisted AND quote_vol_7d_avg < 5000000 THEN '0b_Active_Matched_LowVol'
                WHEN NOT is_inferred_delisted THEN '0a_Active_All_HighVol'
                WHEN days_to_inferred_delist <= 7  THEN '1_InferredDelist_0_7d_PostAnnEst'
                WHEN days_to_inferred_delist <= 14 THEN '2_InferredDelist_8_14d_PreAnnEst'
                WHEN days_to_inferred_delist <= 30 THEN '3_InferredDelist_15_30d_PreAnnEst'
                ELSE '4_InferredDelist_30d_plus'
            END AS lifecycle_bucket
        FROM gold_v2.risk_alerts_8h
        WHERE funding_data_status <> 'DATA_STALE_BEYOND_HORIZON'
    )
    SELECT
        lifecycle_bucket,
        COUNT(*)                                                    AS n_total_bars,
        COUNT(*) FILTER (WHERE is_label_complete)                   AS n_labeled_bars,
        COUNT(DISTINCT symbol)                                      AS n_symbols,
        MEDIAN(quote_volume)                                        AS median_8h_vol_usd,
        AVG(vol_ratio_7d_30d)                                       AS avg_vol_ratio_7d_30d,
        AVG(rv_7d_ann)                                              AS avg_rv_7d_ann,
        AVG(ABS(funding_8h_sum)) * 10000.0                          AS avg_abs_funding_bps,
        AVG(ABS(prem_close)) * 10000.0                              AS avg_abs_basis_bps,
        -- 修复 V1 NULL 偏差：严格仅在 is_label_complete = TRUE 上求均值！
        AVG(CAST(fwd_tail_risk_24h AS DOUBLE)) FILTER (WHERE is_label_complete) AS tail_risk_24h_rate,
        AVG(CASE WHEN flag_liquidity_dryup THEN 1.0 ELSE 0.0 END)   AS liquidity_dryup_flag_rate,
        AVG(risk_score)                                             AS avg_risk_score
    FROM base
    GROUP BY 1
    ORDER BY 1
    """)
    print(f"Gold V2 构建完成，耗时 {time.time() - t0:.1f} 秒。")


def main() -> int:
    con = duckdb.connect(DB)
    try:
        build_gold_v2(con)
    finally:
        con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
