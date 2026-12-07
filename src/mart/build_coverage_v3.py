"""
Project 1A V3 — 数据覆盖率矩阵 (`meta.data_coverage_daily`) 与覆盖报告生成：
  - 按 (symbol, date, dataset) 统计 expected_records / actual_records / missing_records / coverage_ratio
  - 区分：OK / PARTIAL / STALE_BEYOND_HORIZON / INGEST_GAP / NOT_LISTED_OR_TERMINATED
  - 绝不人为填补缺失数据，如实披露当前数据覆盖边界与未补采比例。
  - 同时生成不含未经证实公告前后命名的 `gold_v2.delisting_pre_study_v3`（仅使用基于最后可交易 K 线的客观时间窗口名）。

用法（在 perp-funding-factors 目录下）：
  python -m src.mart.build_coverage_v3
"""
from __future__ import annotations

import os
import sys
import time

import duckdb

DB = os.environ.get("WAREHOUSE", "data/warehouse.duckdb")
REPORT_MD = "reports/DATA_COVERAGE_REPORT.md"


def build_coverage(con: duckdb.DuckDBPyConnection) -> None:
    t0 = time.time()
    con.execute("SET TimeZone = 'UTC'")
    con.execute("CREATE SCHEMA IF NOT EXISTS meta")

    print("[1/2] 构建 meta.data_coverage_daily（全市场日级覆盖率矩阵）...")
    con.execute("""
    CREATE OR REPLACE TABLE meta.data_coverage_daily AS
    WITH sym_span AS (
        SELECT
            symbol,
            CAST(listing_time AS DATE) AS start_date,
            CAST(LEAST(valid_to, (SELECT MAX(open_time) FROM silver.klines_8h)) AS DATE) AS end_date,
            status
        FROM silver.dim_instrument_status_history
        WHERE listing_time IS NOT NULL
    ),
    horizons AS (
        SELECT
            CAST(MAX(open_time) AS DATE) AS kline_max_d,
            CAST(MAX(funding_time) AS DATE) AS funding_max_d
        FROM silver.klines_8h, silver.funding
    ),
    cal AS (
        SELECT
            s.symbol,
            CAST(gs.d AS DATE) AS date,
            s.status
        FROM sym_span s,
        LATERAL generate_series(s.start_date, s.end_date, INTERVAL 1 DAY) AS gs(d)
    ),
    k_agg AS (
        SELECT symbol, CAST(open_time AS DATE) AS date, COUNT(*) FILTER (WHERE is_tradable) AS n_actual
        FROM silver.klines_8h GROUP BY 1, 2
    ),
    p_agg AS (
        SELECT symbol, CAST(open_time AS DATE) AS date, COUNT(*) AS n_actual
        FROM silver.premium_8h GROUP BY 1, 2
    ),
    f_agg AS (
        SELECT symbol, CAST(funding_time AS DATE) AS date, COUNT(*) AS n_actual, MIN(interval_h) AS min_iv
        FROM silver.funding GROUP BY 1, 2
    ),
    m_agg AS (
        SELECT symbol, CAST(ts AS DATE) AS date, COUNT(*) FILTER (WHERE oi_usd > 0) AS n_actual
        FROM silver.metrics_5m GROUP BY 1, 2
    )
    -- 1) klines_8h (expected 3 bars/day)
    SELECT
        c.symbol, c.date, 'klines_8h' AS dataset,
        3 AS expected_records,
        COALESCE(k.n_actual, 0) AS actual_records,
        GREATEST(0, 3 - COALESCE(k.n_actual, 0)) AS missing_records,
        LEAST(1.0, COALESCE(k.n_actual, 0) / 3.0) AS coverage_ratio,
        TRUE AS source_available,
        CASE
            WHEN COALESCE(k.n_actual, 0) >= 3 THEN 'OK'
            WHEN COALESCE(k.n_actual, 0) > 0  THEN 'PARTIAL'
            ELSE 'INGEST_GAP_OR_HALTED'
        END AS ingestion_status
    FROM cal c LEFT JOIN k_agg k USING (symbol, date)
    UNION ALL
    -- 2) premium_8h (expected 3 bars/day)
    SELECT
        c.symbol, c.date, 'premium_8h' AS dataset,
        3 AS expected_records,
        COALESCE(p.n_actual, 0) AS actual_records,
        GREATEST(0, 3 - COALESCE(p.n_actual, 0)) AS missing_records,
        LEAST(1.0, COALESCE(p.n_actual, 0) / 3.0) AS coverage_ratio,
        TRUE AS source_available,
        CASE
            WHEN COALESCE(p.n_actual, 0) >= 3 THEN 'OK'
            WHEN COALESCE(p.n_actual, 0) > 0  THEN 'PARTIAL'
            ELSE 'MISSING_OR_GAP'
        END AS ingestion_status
    FROM cal c LEFT JOIN p_agg p USING (symbol, date)
    UNION ALL
    -- 3) funding (expected 3 settlements/day under standard 8h cadence)
    SELECT
        c.symbol, c.date, 'funding' AS dataset,
        CASE WHEN f.min_iv IS NOT NULL AND f.min_iv > 0 THEN CAST(24 / f.min_iv AS INTEGER) ELSE 3 END AS expected_records,
        COALESCE(f.n_actual, 0) AS actual_records,
        GREATEST(0, (CASE WHEN f.min_iv IS NOT NULL AND f.min_iv > 0 THEN CAST(24 / f.min_iv AS INTEGER) ELSE 3 END) - COALESCE(f.n_actual, 0)) AS missing_records,
        LEAST(1.0, COALESCE(f.n_actual, 0) * 1.0 / (CASE WHEN f.min_iv IS NOT NULL AND f.min_iv > 0 THEN 24.0 / f.min_iv ELSE 3.0 END)) AS coverage_ratio,
        (c.date <= h.funding_max_d) AS source_available,
        CASE
            WHEN c.date > h.funding_max_d THEN 'STALE_BEYOND_MONTHLY_HORIZON'
            WHEN COALESCE(f.n_actual, 0) >= 3 THEN 'OK'
            WHEN COALESCE(f.n_actual, 0) > 0  THEN 'PARTIAL'
            ELSE 'NO_SETTLEMENT_OR_MISSING'
        END AS ingestion_status
    FROM cal c CROSS JOIN horizons h LEFT JOIN f_agg f USING (symbol, date)
    UNION ALL
    -- 4) metrics_5m (expected 288 points/day)
    SELECT
        c.symbol, c.date, 'metrics_5m' AS dataset,
        288 AS expected_records,
        COALESCE(m.n_actual, 0) AS actual_records,
        GREATEST(0, 288 - COALESCE(m.n_actual, 0)) AS missing_records,
        LEAST(1.0, COALESCE(m.n_actual, 0) / 288.0) AS coverage_ratio,
        TRUE AS source_available,
        CASE
            WHEN COALESCE(m.n_actual, 0) >= 270 THEN 'OK'
            WHEN COALESCE(m.n_actual, 0) > 0    THEN 'PARTIAL'
            ELSE 'INGEST_GAP_PENDING_RETRY'
        END AS ingestion_status
    FROM cal c LEFT JOIN m_agg m USING (symbol, date)
    """)

    print("[2/2] 生成客观命名的 gold_v2.delisting_pre_study_v3 并输出 DATA_COVERAGE_REPORT.md...")
    con.execute("""
    CREATE OR REPLACE TABLE gold_v2.delisting_pre_study_v3 AS
    SELECT
        CASE lifecycle_bucket
            WHEN '1_InferredDelist_0_7d_PostAnnEst'  THEN '1_Final_0_7d_Before_LastTradableBar'
            WHEN '2_InferredDelist_8_14d_PreAnnEst'  THEN '2_Window_8_14d_Before_LastTradableBar'
            WHEN '3_InferredDelist_15_30d_PreAnnEst' THEN '3_Window_15_30d_Before_LastTradableBar'
            ELSE lifecycle_bucket
        END AS lifecycle_window,
        * EXCLUDE (lifecycle_bucket)
    FROM gold_v2.delisting_pre_study_v2
    ORDER BY 1
    """)

    summ = con.execute("""
        SELECT
            dataset,
            COUNT(*) AS symbol_days,
            ROUND(100.0 * AVG(coverage_ratio), 2) AS avg_coverage_pct,
            SUM(CASE WHEN ingestion_status = 'OK' THEN 1 ELSE 0 END) AS ok_days,
            SUM(CASE WHEN ingestion_status = 'PARTIAL' THEN 1 ELSE 0 END) AS partial_days,
            SUM(CASE WHEN ingestion_status NOT IN ('OK', 'PARTIAL') THEN 1 ELSE 0 END) AS missing_or_stale_days
        FROM meta.data_coverage_daily
        GROUP BY 1
        ORDER BY 1
    """).fetchall()

    status_dist = con.execute("""
        SELECT dataset, ingestion_status, COUNT(*) AS symbol_days,
               ROUND(100.0 * COUNT(*) / SUM(COUNT(*)) OVER (PARTITION BY dataset), 2) AS pct
        FROM meta.data_coverage_daily
        GROUP BY 1, 2
        ORDER BY 1, 3 DESC
    """).fetchall()

    md = [
        "# 市场数据覆盖率与可获得性审计报告 (`DATA_COVERAGE_REPORT.md`)",
        "",
        "- 对应源代码：`src/mart/build_coverage_v3.py`（持久化表：`meta.data_coverage_daily`）",
        "- 说明：仅基于本地已入库真实 Binance 历史数据统计，**不人为填补任何缺失区间**，明确区分正常、部分缺失、采集缺口与月度文件边界过期。",
        "",
        "## 1. 四大核心数据集日级覆盖总览（Symbol-Day 粒度）",
        "",
        "| dataset | 总 Symbol-Days | 平均日覆盖率 | OK 天数 | PARTIAL 天数 | 缺失/过期天数 |",
        "|---|---|---|---|---|---|",
    ]
    for ds, sd, cov, ok_d, part_d, mis_d in summ:
        md.append(f"| `{ds}` | {sd:,} | {cov:.2f}% | {ok_d:,} | {part_d:,} | {mis_d:,} |")

    md += [
        "",
        "## 2. 按数据集与入库状态明细",
        "",
        "| dataset | ingestion_status | Symbol-Days | 占比 |",
        "|---|---|---|---|",
    ]
    for ds, st, cnt, pct in status_dist:
        md.append(f"| `{ds}` | `{st}` | {cnt:,} | {pct:.2f}% |")

    md += [
        "",
        "## 3. 扩展市场数据源可获得性评估（Mark Price / Index Price / Liquidation / Order Book）",
        "",
        "| 数据源 | Binance Vision 免费历史可获得性 | 当前项目状态与定位说明 |",
        "|---|---|---|",
        "| `markPriceKlines` / `indexPriceKlines` | 公开按月/按天 zip 可获得（路径同 `klines`） | 本版本已具备 `premiumIndexKlines`（永续相对现货基差）；Mark/Index 单独入库列为可选增量扩展 |",
        "| `aggTrades` / `bookTicker` | 公开按天 zip 可获得，但单日全市场体积达数十 GB | 超过本地笔记本存储与研究性价比，不强行拉取全量逐笔 |",
        "| `Liquidation Events`（公开强平流） | Binance Vision **不提供**历史完整强平归档（仅 WebSocket 实时推送或付费第三方） | **明确不可获得**：本项目尾部风险标签严格定义为「市场极端价格波动与去杠杆风险」，不将其谎称为真实用户强平事件 |",
        "",
        "## 4. 样本选择偏差与历史资产池边界声明",
        "- 标的池 `data/universe.json`（481 个合约）由「采集时点成交额前 80 活跃合约 + S3 仓库历史已下架合约」构成，历史上曾经活跃但目前跌出前 80 的中尾活跃合约未包含在内，因此仍存在部分样本选择偏差。",
        "- 官方退市公告时间戳在历史行情仓库中不可直接获得，因此 V3 退市窗口严格采用客观命名（如 `1_Final_0_7d_Before_LastTradableBar`），不再使用未经证实的 `PreAnn`/`PostAnn` 术语。",
    ]
    os.makedirs("reports", exist_ok=True)
    with open(REPORT_MD, "w", encoding="utf-8") as f:
        f.write("\n".join(md) + "\n")
    print(f"覆盖率矩阵与报告构建完成（{time.time() - t0:.1f}s）：{REPORT_MD}")


def main() -> int:
    con = duckdb.connect(DB)
    try:
        build_coverage(con)
    finally:
        con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
