"""
数据工程单元测试（pytest）：
覆盖真实 Web3 数据的核心脏数据场景与无未来函数（Zero Lookahead）断言。

运行方式：
  cd ~/Desktop/web3/perp-funding-factors
  pytest -v
"""
from __future__ import annotations

import io
import zipfile

import duckdb
import pandas as pd
import pytest

from src.etl.parse import parse_funding, parse_klines, parse_metrics, parse_premium


def _zip_csv(content: str, filename: str = "test.csv") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr(filename, content.encode("utf-8"))
    return buf.getvalue()


def test_parse_klines_headerless_and_zombie_bar():
    # 旧格式无表头 + 2025微秒级时间戳 + 零成交僵尸 K 线
    csv_text = (
        "1704067200000000,42000.0,42500.0,41800.0,42300.0,100.0,1704095999999000,4230000.0,500,55.0,2326500.0,0\n"
        "1704096000000000,42300.0,42300.0,42300.0,42300.0,0.0,1704124799999000,0.0,0,0.0,0.0,0\n"
    )
    df = parse_klines(_zip_csv(csv_text), "BTCUSDT")
    assert len(df) == 2
    assert df["open_time"].iloc[0] == pd.Timestamp("2024-01-01 00:00:00+00:00")
    assert bool(df["is_tradable"].iloc[0]) is True
    assert bool(df["is_tradable"].iloc[1]) is False  # 僵尸 K 线必须被标记为不可交易


def test_parse_funding_jitter_rounding_and_dynamic_interval():
    # 结算时间戳毫秒抖动（...007ms）+ 动态结算间隔（8h -> 4h）
    csv_text = (
        "calc_time,funding_interval_hours,last_funding_rate\n"
        "1704096000007,8,0.0001\n"
        "1704110400012,4,0.0003\n"
    )
    df = parse_funding(_zip_csv(csv_text), "ETHUSDT")
    assert len(df) == 2
    assert df["funding_time"].iloc[0] == pd.Timestamp("2024-01-01 08:00:00+00:00")
    assert df["funding_time"].iloc[1] == pd.Timestamp("2024-01-01 12:00:00+00:00")
    assert list(df["interval_h"]) == [8, 4]


def test_parse_metrics_dedup_and_sort():
    csv_text = (
        "create_time,symbol,sum_open_interest,sum_open_interest_value,"
        "count_toptrader_long_short_ratio,sum_toptrader_long_short_ratio,"
        "count_long_short_ratio,sum_taker_long_short_vol_ratio\n"
        "2024-01-01 00:10:00,BTCUSDT,100,4200000,1.5,1.2,1.8,1.1\n"
        "2024-01-01 00:05:00,BTCUSDT,99,4150000,1.4,1.1,1.7,0.9\n"
        "2024-01-01 00:05:00,BTCUSDT,99.5,4180000,1.45,1.15,1.75,0.95\n"
    )
    df = parse_metrics(_zip_csv(csv_text), "BTCUSDT")
    assert len(df) == 2
    assert df["ts"].is_monotonic_increasing
    assert df["oi_contracts"].iloc[0] == pytest.approx(99.5)


def test_funding_8h_bucket_alignment_no_lookahead():
    """验证 (open_time, open_time + 8h] 结算窗口映射到对应 8h K 线，不发生未来函数泄露。"""
    con = duckdb.connect(":memory:")
    con.execute("SET TimeZone = 'UTC'")
    rows = con.execute("""
        WITH f(funding_time, rate) AS (
            VALUES
                (TIMESTAMPTZ '2024-01-01 00:00:00+00', 0.0001), -- 属于前一日 16:00 K 线
                (TIMESTAMPTZ '2024-01-01 04:00:00+00', 0.0002), -- 4h 结算，属于 00:00 K 线
                (TIMESTAMPTZ '2024-01-01 08:00:00+00', 0.0003)  -- 8h/4h 结算，属于 00:00 K 线
        )
        SELECT time_bucket(INTERVAL '8 hours', funding_time - INTERVAL '1 second') AS open_time,
               SUM(rate) AS funding_8h_sum,
               COUNT(*) AS n_settlements
        FROM f
        GROUP BY 1
        ORDER BY 1
    """).fetchall()
    assert len(rows) == 2
    assert float(rows[0][1]) == pytest.approx(0.0001)
    assert rows[0][2] == 1
    assert float(rows[1][1]) == pytest.approx(0.0005)
    assert rows[1][2] == 2
