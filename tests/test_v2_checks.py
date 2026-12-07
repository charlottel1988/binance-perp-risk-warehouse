"""
Phase 1 V2 工程可靠性、时间一致性与风险降级单元测试（pytest）。
"""
from __future__ import annotations

import hashlib
import os

import duckdb
import pandas as pd
import pytest

from src.etl.build_silver import DDL, flush_batch_atomic, record_failure
from src.ingest.binance_vision import GeoBlockedError, RateLimitError, verify_local_file


def test_custom_http_error_types():
    assert issubclass(RateLimitError, RuntimeError)
    assert issubclass(GeoBlockedError, RuntimeError)


def test_verify_local_file_integrity(tmp_path):
    p = tmp_path / "sample.bin"
    payload = b"binance-vision-test-payload"
    p.write_bytes(payload)
    good_sha = hashlib.sha256(payload).hexdigest()
    assert verify_local_file(str(p), good_sha) is True
    assert verify_local_file(str(p), "0" * 64) is False


def test_atomic_transaction_rollback_and_failure_persistence():
    con = duckdb.connect(":memory:")
    con.execute("SET TimeZone = 'UTC'")
    con.execute(DDL)

    good_df = pd.DataFrame([{
        "symbol": "BTCUSDT",
        "open_time": pd.Timestamp("2025-01-01 00:00:00+00:00"),
        "open": 90000.0, "high": 91000.0, "low": 89000.0, "close": 90500.0,
        "volume": 100.0, "quote_volume": 9050000.0, "n_trades": 500,
        "taker_buy_quote": 4500000.0, "is_tradable": True,
    }])
    now = pd.Timestamp("2025-01-02 00:00:00+00:00")

    flush_batch_atomic(con, {"klines_8h": [good_df]}, [("p1.zip", "sha1", "klines_8h", 1, now)])
    flush_batch_atomic(con, {"klines_8h": [good_df]}, [("p1.zip", "sha1", "klines_8h", 1, now)])
    assert con.execute("SELECT COUNT(*) FROM silver.klines_8h").fetchone()[0] == 1
    assert con.execute("SELECT COUNT(*) FROM meta.etl_file_log").fetchone()[0] == 1

    bad_df = good_df.copy()
    bad_df["open_time"] = pd.Timestamp("2025-01-01 08:00:00+00:00")
    with pytest.raises(Exception) as exc_info:
        flush_batch_atomic(con, {"klines_8h": [bad_df]}, [("p2.zip", "sha2")])
    assert con.execute("SELECT COUNT(*) FROM silver.klines_8h").fetchone()[0] == 1
    assert con.execute("SELECT COUNT(*) FROM meta.etl_file_log").fetchone()[0] == 1

    record_failure(con, "p2.zip", "klines", "BTCUSDT", "load_commit", exc_info.value)
    assert con.execute("SELECT COUNT(*) FROM meta.etl_failures WHERE path = 'p2.zip'").fetchone()[0] == 1


def test_v2_time_consistency_and_risk_degradation_on_real_warehouse():
    db_path = "data/warehouse.duckdb"
    if not os.path.exists(db_path):
        pytest.skip("warehouse.duckdb not present")
    con = duckdb.connect(db_path, read_only=True)
    try:
        bad_time = con.execute("""
            SELECT COUNT(*) FROM gold_v2.perp_panel_8h
            WHERE window_end <> window_start + INTERVAL 8 HOUR
               OR decision_time <> window_end
               OR label_end_time <> decision_time + INTERVAL 24 HOUR
        """).fetchone()[0]
        assert bad_time == 0

        bad_label = con.execute("""
            SELECT COUNT(*) FROM gold_v2.perp_panel_8h
            WHERE NOT is_label_complete AND (fwd_ret_24h IS NOT NULL OR fwd_tail_risk_24h IS NOT NULL)
        """).fetchone()[0]
        assert bad_label == 0

        bad_degrade = con.execute("""
            SELECT COUNT(*) FROM gold_v2.risk_alerts_8h
            WHERE risk_tier = 'NORMAL'
              AND (feature_coverage_ratio < 0.6 OR data_quality_status IN ('DATA_STALE_FUNDING', 'INSUFFICIENT_HISTORY'))
        """).fetchone()[0]
        assert bad_degrade == 0
    finally:
        con.close()
