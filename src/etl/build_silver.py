"""
清洗层（silver）构建：原始 zip -> DuckDB 数仓 data/warehouse.duckdb

  python -m src.etl.build_silver load              # 增量入库（只处理新增/变更的文件）+ 质量检查
  python -m src.etl.build_silver dq                # 只重跑质量检查
  python -m src.etl.build_silver backfill-funding  # 用 API 补齐当月资金费率（需要网络）
  python -m src.etl.build_silver verify-metrics    # 用 API 核验持仓/多空比字段含义（需要网络）

数仓结构
  silver.klines_8h     8h K 线            主键 (symbol, open_time)
  silver.premium_8h    8h 溢价指数         主键 (symbol, open_time)
  silver.funding       每次资金费结算       主键 (symbol, funding_time)
  silver.metrics_5m    5 分钟持仓与多空比   主键 (symbol, ts)
  silver.dim_symbol    合约维表：上市/最后可交易时间、僵尸 K 线数、是否已下架
  meta.etl_file_log    已入库文件（路径 + SHA-256）-> 增量与幂等
  meta.dq_results      数据质量检查结果（每次运行追加，可追溯）
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import time
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone

import duckdb
import pandas as pd

from src.etl.parse import PARSERS

DB = os.environ.get("WAREHOUSE", "data/warehouse.duckdb")   # 可用环境变量指向测试库
REPORT = os.path.join(os.path.dirname(DB) or ".", "dq_report.md")
RAW_PREFIX = "https://data.binance.vision/data/futures/um/"
FAPI = "https://fapi.binance.com"

DDL = """
CREATE SCHEMA IF NOT EXISTS silver;
CREATE SCHEMA IF NOT EXISTS meta;
CREATE TABLE IF NOT EXISTS silver.klines_8h (
    symbol VARCHAR, open_time TIMESTAMPTZ, open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE,
    volume DOUBLE, quote_volume DOUBLE, n_trades BIGINT, taker_buy_quote DOUBLE, is_tradable BOOLEAN,
    PRIMARY KEY (symbol, open_time));
CREATE TABLE IF NOT EXISTS silver.premium_8h (
    symbol VARCHAR, open_time TIMESTAMPTZ, prem_open DOUBLE, prem_high DOUBLE, prem_low DOUBLE, prem_close DOUBLE,
    PRIMARY KEY (symbol, open_time));
CREATE TABLE IF NOT EXISTS silver.funding (
    symbol VARCHAR, funding_time TIMESTAMPTZ, interval_h BIGINT, funding_rate DOUBLE, raw_calc_ms BIGINT,
    source VARCHAR, PRIMARY KEY (symbol, funding_time));
CREATE TABLE IF NOT EXISTS silver.metrics_5m (
    symbol VARCHAR, ts TIMESTAMPTZ, oi_contracts DOUBLE, oi_usd DOUBLE, top_acct_ls DOUBLE, top_pos_ls DOUBLE,
    global_acct_ls DOUBLE, taker_buy_sell DOUBLE, PRIMARY KEY (symbol, ts));
CREATE TABLE IF NOT EXISTS meta.etl_file_log (
    path VARCHAR PRIMARY KEY, sha256 VARCHAR, target VARCHAR, n_rows BIGINT, loaded_at TIMESTAMPTZ);
CREATE TABLE IF NOT EXISTS meta.etl_failures (
    run_at TIMESTAMPTZ, path VARCHAR, dtype VARCHAR, symbol VARCHAR, stage VARCHAR,
    error_type VARCHAR, error_msg VARCHAR);
CREATE TABLE IF NOT EXISTS meta.dq_results (
    run_at TIMESTAMPTZ, tbl VARCHAR, check_name VARCHAR, severity VARCHAR, n_bad BIGINT, n_total BIGINT,
    detail VARCHAR);
"""
COLS = {
    "klines_8h": ["symbol", "open_time", "open", "high", "low", "close", "volume", "quote_volume", "n_trades",
                  "taker_buy_quote", "is_tradable"],
    "premium_8h": ["symbol", "open_time", "prem_open", "prem_high", "prem_low", "prem_close"],
    "funding": ["symbol", "funding_time", "interval_h", "funding_rate", "raw_calc_ms", "source"],
    "metrics_5m": ["symbol", "ts", "oi_contracts", "oi_usd", "top_acct_ls", "top_pos_ls", "global_acct_ls",
                   "taker_buy_sell"],
}


def connect() -> duckdb.DuckDBPyConnection:
    os.makedirs(os.path.dirname(DB) or ".", exist_ok=True)
    con = duckdb.connect(DB)
    con.execute("SET TimeZone = 'UTC'")
    con.execute(DDL)
    return con


def upsert(con, table: str, df: pd.DataFrame):
    """INSERT OR REPLACE：同一主键以最新文件为准（按天文件覆盖同期按月文件也安全）。"""
    if df.empty:
        return
    con.register("_df", df[COLS[table]])
    con.execute(f"INSERT OR REPLACE INTO silver.{table} SELECT * FROM _df")
    con.unregister("_df")


def record_failure(con, path: str, dtype: str, symbol: str, stage: str, exc: Exception) -> None:
    """持久化解析或入库失败记录到 meta.etl_failures，便于后续排查与重试。"""
    con.execute(
        "INSERT INTO meta.etl_failures VALUES (?, ?, ?, ?, ?, ?, ?)",
        [datetime.now(timezone.utc), path, dtype, symbol, stage, type(exc).__name__, str(exc)[:500]],
    )


# ----------------------------------------------------------------------------- load
def pending_files(con) -> list[tuple[str, str, str, str]]:
    """manifest 中下载成功、且未入库或 SHA 变化的文件 -> (path, sha, dtype, symbol)"""
    done = dict(con.execute("SELECT path, sha256 FROM meta.etl_file_log").fetchall())
    out = []
    with open("data/manifest.csv", newline="") as f:
        for r in csv.DictReader(f):
            if r["status"] != "ok":
                continue
            rel = r["url"].replace(RAW_PREFIX, "")
            path = os.path.join("data/raw", rel)
            if done.get(path) == r["sha256"] or not os.path.exists(path):
                continue
            parts = rel.split("/")                    # daily|monthly / dtype / SYMBOL / ...
            if parts[1] in PARSERS:
                out.append((path, r["sha256"], parts[1], parts[2]))
    # 按月文件先入库，按天文件后入库 -> 当月按天数据覆盖（更新更及时）
    return sorted(out, key=lambda x: (x[2], x[3], 0 if "/monthly/" in x[0] else 1, x[0]))


def flush_batch_atomic(con, buf: dict, logbuf: list) -> None:
    """显式事务提交：保证 silver 业务表与 meta.etl_file_log 原子一致，失败时整体回滚。"""
    if not buf and not logbuf:
        return
    con.execute("BEGIN TRANSACTION")
    try:
        for table, dfs in buf.items():
            df = pd.concat(dfs, ignore_index=True)
            key = next(v[2] for v in PARSERS.values() if v[0] == table)
            upsert(con, table, df.drop_duplicates(key, keep="last"))
        if logbuf:
            con.executemany("INSERT OR REPLACE INTO meta.etl_file_log VALUES (?, ?, ?, ?, ?)", logbuf)
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise


def load(con, batch_files: int = 400):
    files = pending_files(con)
    print(f"待入库文件 {len(files):,} 个")
    groups = defaultdict(list)
    for f in files:
        groups[(f[2], f[3])].append(f)
    t0, done_n = time.time(), 0
    buf, logbuf = defaultdict(list), []
    now = datetime.now(timezone.utc)

    def flush():
        try:
            flush_batch_atomic(con, buf, logbuf)
        except Exception as e:
            for path, _, target, _, _ in logbuf:
                record_failure(con, path, target, "", "load_commit", e)
            raise
        finally:
            buf.clear()
            logbuf.clear()

    for (dtype, sym), fl in groups.items():
        table, parser, _ = PARSERS[dtype]
        for path, sha, _, _ in fl:
            try:
                df = parser(open(path, "rb").read(), sym)
            except Exception as e:                     # 坏文件不阻断整体，持久化失败记录
                print(f"  [解析失败] {path}: {e}")
                record_failure(con, path, dtype, sym, "parse", e)
                continue
            buf[table].append(df)
            logbuf.append((path, sha, table, len(df), now))
            done_n += 1
        if len(logbuf) >= batch_files:
            flush()
            rate = done_n / max(time.time() - t0, 1e-9)
            print(f"  {done_n:>8,}/{len(files):,}  剩余约 {(len(files) - done_n) / rate / 60:.1f} 分钟", flush=True)
    flush()
    build_dim_symbol(con)
    print(f"入库完成，用时 {(time.time() - t0) / 60:.1f} 分钟")


def build_dim_symbol(con):
    con.execute("""
    CREATE OR REPLACE TABLE silver.dim_symbol AS
    WITH k AS (
        SELECT symbol,
               MIN(open_time)                                   AS first_bar,
               MAX(open_time)                                   AS last_bar,
               MIN(open_time) FILTER (WHERE is_tradable)        AS first_tradable_bar,
               MAX(open_time) FILTER (WHERE is_tradable)        AS last_tradable_bar,
               COUNT(*)                                         AS n_bars,
               COUNT(*) FILTER (WHERE NOT is_tradable)          AS n_zombie_bars,
               SUM(quote_volume)                                AS total_quote_volume
        FROM silver.klines_8h GROUP BY symbol
    ), f AS (
        SELECT symbol, COUNT(DISTINCT interval_h) AS n_funding_intervals,
               arg_max(interval_h, funding_time) AS current_interval_h
        FROM silver.funding GROUP BY symbol
    )
    SELECT k.*, f.n_funding_intervals, f.current_interval_h,
           -- 最后一根有成交的 K 线早于全市场最新时间 3 天以上 -> 视为已下架/停止交易
           k.last_tradable_bar < (SELECT MAX(open_time) FROM silver.klines_8h) - INTERVAL 3 DAY AS is_delisted
    FROM k LEFT JOIN f USING (symbol)
    """)


# ----------------------------------------------------------------------------- data quality
DQ_CHECKS = [
    # (表, 检查名, 严重级别, 不合格行 SQL, 总行数 SQL, 说明)
    ("klines_8h", "ohlc_inconsistent", "error",
     "SELECT COUNT(*) FROM silver.klines_8h WHERE high < GREATEST(open, close) OR low > LEAST(open, close) OR low > high",
     "SELECT COUNT(*) FROM silver.klines_8h", "最高价低于开收盘 / 最低价高于开收盘"),
    ("klines_8h", "non_positive_price", "error",
     "SELECT COUNT(*) FROM silver.klines_8h WHERE LEAST(open, high, low, close) <= 0",
     "SELECT COUNT(*) FROM silver.klines_8h", "价格 <= 0"),
    ("klines_8h", "misaligned_time", "error",
     "SELECT COUNT(*) FROM silver.klines_8h WHERE epoch(open_time)::BIGINT % 28800 <> 0",
     "SELECT COUNT(*) FROM silver.klines_8h", "开盘时间不在 8h 网格上"),
    ("klines_8h", "gap_bars", "warn",
     """SELECT COALESCE(SUM(gap - 1), 0) FROM (
          SELECT (epoch(open_time) - epoch(LAG(open_time) OVER (PARTITION BY symbol ORDER BY open_time))) / 28800 AS gap
          FROM silver.klines_8h) WHERE gap > 1""",
     "SELECT COUNT(*) FROM silver.klines_8h", "合约存续期间缺失的 8h K 线根数"),
    ("klines_8h", "zombie_bars", "info",
     "SELECT COUNT(*) FROM silver.klines_8h WHERE NOT is_tradable",
     "SELECT COUNT(*) FROM silver.klines_8h", "零成交占位 K 线（停牌/下架），回测中不可交易"),
    ("klines_8h", "extreme_bar_move", "warn",
     """SELECT COUNT(*) FROM (SELECT close / LAG(close) OVER (PARTITION BY symbol ORDER BY open_time) - 1 AS r
          FROM silver.klines_8h WHERE is_tradable) WHERE ABS(r) > 0.5""",
     "SELECT COUNT(*) FROM silver.klines_8h WHERE is_tradable", "单根 8h 涨跌超过 50%（真实行情或数据错误，需人工抽查）"),
    ("klines_8h", "taker_gt_total", "error",
     "SELECT COUNT(*) FROM silver.klines_8h WHERE taker_buy_quote > quote_volume * 1.0001",
     "SELECT COUNT(*) FROM silver.klines_8h", "主动买入额大于总成交额"),
    ("premium_8h", "missing_vs_klines", "warn",
     """SELECT COUNT(*) FROM silver.klines_8h k LEFT JOIN silver.premium_8h p USING (symbol, open_time)
        WHERE k.is_tradable AND p.symbol IS NULL""",
     "SELECT COUNT(*) FROM silver.klines_8h WHERE is_tradable", "有成交的 K 线缺少对应溢价指数"),
    ("funding", "off_grid", "warn",
     "SELECT COUNT(*) FROM silver.funding WHERE epoch(funding_time)::BIGINT % (interval_h * 3600) <> 0",
     "SELECT COUNT(*) FROM silver.funding", "结算时间不在其结算间隔网格上（间隔切换当天可能出现）"),
    ("funding", "abs_rate_ge_1pct", "warn",
     "SELECT COUNT(*) FROM silver.funding WHERE ABS(funding_rate) >= 0.01",
     "SELECT COUNT(*) FROM silver.funding", "单次资金费率绝对值 >= 1%（极端行情或触及上限）"),
    ("funding", "while_untradable", "warn",
     """SELECT COUNT(*) FROM silver.funding f JOIN silver.klines_8h k
          ON f.symbol = k.symbol AND f.funding_time > k.open_time AND f.funding_time <= k.open_time + INTERVAL 8 HOUR
        WHERE NOT k.is_tradable""",
     "SELECT COUNT(*) FROM silver.funding", "停止交易期间仍在结算的资金费（回测必须剔除）"),
    ("funding", "interval_changes", "info",
     """SELECT COUNT(*) FROM (SELECT interval_h, LAG(interval_h) OVER (PARTITION BY symbol ORDER BY funding_time) AS prev
          FROM silver.funding) WHERE prev IS NOT NULL AND prev <> interval_h""",
     "SELECT COUNT(DISTINCT symbol) FROM silver.funding", "结算间隔发生切换的次数（8h <-> 4h <-> 1h）"),
    ("metrics_5m", "gap_5m", "warn",
     """SELECT COALESCE(SUM(gap - 1), 0) FROM (
          SELECT (epoch(ts) - epoch(LAG(ts) OVER (PARTITION BY symbol ORDER BY ts))) / 300 AS gap
          FROM silver.metrics_5m) WHERE gap > 1 AND gap < 288 * 3""",
     "SELECT COUNT(*) FROM silver.metrics_5m", "5 分钟序列中缺失的点数（不含整天缺失）"),
    ("metrics_5m", "non_positive", "error",
     "SELECT COUNT(*) FROM silver.metrics_5m WHERE oi_usd <= 0 OR top_acct_ls <= 0 OR global_acct_ls <= 0",
     "SELECT COUNT(*) FROM silver.metrics_5m", "持仓或多空比 <= 0"),
]


def run_dq(con):
    now = datetime.now(timezone.utc)
    rows = []
    for tbl, name, sev, bad_sql, tot_sql, desc in DQ_CHECKS:
        n_bad = con.execute(bad_sql).fetchone()[0] or 0
        n_tot = con.execute(tot_sql).fetchone()[0] or 0
        rows.append((now, tbl, name, sev, int(n_bad), int(n_tot), desc))
    con.executemany("INSERT INTO meta.dq_results VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
    lines = [f"# 数据质量报告（{now:%Y-%m-%d %H:%M} UTC）", "",
             "| 表 | 检查 | 级别 | 异常数 | 总数 | 占比 | 说明 |", "|---|---|---|---|---|---|---|"]
    for _, tbl, name, sev, n_bad, n_tot, desc in rows:
        pct = f"{n_bad / n_tot:.3%}" if n_tot else "—"
        flag = {"error": "❌" if n_bad else "✅", "warn": "⚠️" if n_bad else "✅", "info": "ℹ️"}[sev]
        lines.append(f"| {tbl} | {name} | {flag} {sev} | {n_bad:,} | {n_tot:,} | {pct} | {desc} |")
    summ = con.execute("""SELECT COUNT(*), COUNT(*) FILTER (WHERE is_delisted),
                                 SUM(n_zombie_bars), COUNT(*) FILTER (WHERE n_funding_intervals > 1)
                          FROM silver.dim_symbol""").fetchone()
    lines += ["", f"合约 {summ[0]} 个，其中已下架/停止交易 {summ[1]} 个；僵尸 K 线 {int(summ[2] or 0):,} 根；"
                  f"资金费结算间隔发生过切换的合约 {summ[3]} 个。"]
    for t in COLS:
        n, lo, hi = con.execute(
            f"SELECT COUNT(*), MIN({'ts' if t == 'metrics_5m' else 'funding_time' if t == 'funding' else 'open_time'}),"
            f" MAX({'ts' if t == 'metrics_5m' else 'funding_time' if t == 'funding' else 'open_time'}) FROM silver.{t}"
        ).fetchone()
        lines.append(f"- `silver.{t}`：{n:,} 行，{lo} → {hi}")
    open(REPORT, "w").write("\n".join(lines) + "\n")
    print("\n".join(lines))


# ----------------------------------------------------------------------------- network helpers (run on Mac)
def api(path: str, **params):
    q = "&".join(f"{k}={v}" for k, v in params.items())
    with urllib.request.urlopen(urllib.request.Request(f"{FAPI}{path}?{q}", headers={"User-Agent": "Mozilla/5.0"}),
                                timeout=20) as r:
        return json.loads(r.read())


def backfill_funding(con):
    """仓库只有按月资金费率文件；当月（截至现在）用官方 API 补齐，source='api' 以便区分。"""
    start = con.execute("SELECT date_trunc('month', MAX(open_time)) FROM silver.klines_8h").fetchone()[0]
    start_ms = int(pd.Timestamp(start).timestamp() * 1000)
    syms = [r[0] for r in con.execute("SELECT symbol FROM silver.dim_symbol WHERE NOT is_delisted").fetchall()]
    print(f"补齐 {pd.Timestamp(start):%Y-%m} 以来的资金费率：{len(syms)} 个在交易合约")
    total = 0
    for i, s in enumerate(syms, 1):
        try:
            rows = api("/fapi/v1/fundingRate", symbol=s, startTime=start_ms, limit=1000)
        except Exception as e:
            print(f"  {s} 失败：{e}")
            continue
        if not rows:
            continue
        df = pd.DataFrame(rows)
        raw = df.fundingTime.astype("int64")
        df = pd.DataFrame({
            "symbol": s,
            "funding_time": pd.to_datetime((raw + 30_000) // 60_000 * 60_000, unit="ms", utc=True),
            "funding_rate": df.fundingRate.astype(float), "raw_calc_ms": raw, "source": "api"})
        # API 不返回结算间隔：用相邻两次结算的时间差推断；第一条沿用该合约最近一次已知间隔
        prev = con.execute("SELECT current_interval_h FROM silver.dim_symbol WHERE symbol = ?", [s]).fetchone()
        gap_h = (df.funding_time.diff().dt.total_seconds() / 3600).round()
        df["interval_h"] = gap_h.fillna(prev[0] if prev and prev[0] else 8).astype("int64")
        # 不覆盖已经由官方文件提供的记录
        have = {r[0] for r in con.execute(
            "SELECT funding_time FROM silver.funding WHERE symbol = ? AND funding_time >= ?", [s, start]).fetchall()}
        df = df[~df.funding_time.isin(have)]
        upsert(con, "funding", df)
        total += len(df)
        time.sleep(0.12)
        if i % 50 == 0:
            print(f"  {i}/{len(syms)}  新增 {total:,} 条")
    print(f"完成，新增资金费记录 {total:,} 条")


def verify_metrics(con, symbol: str = "BTCUSDT"):
    """把仓库 metrics 文件里的字段，与 API 中含义明确的 5 个接口逐点比对，确认字段映射。"""
    lo = con.execute("SELECT MAX(ts) - INTERVAL 2 DAY FROM silver.metrics_5m WHERE symbol = ?", [symbol]).fetchone()[0]
    if lo is None:
        print("metrics 表里还没有该合约数据，请等持仓文件下载入库后再运行")
        return
    st = int(pd.Timestamp(lo).timestamp() * 1000)
    ep = {
        "top_acct_ls": ("/futures/data/topLongShortAccountRatio", "longShortRatio"),
        "top_pos_ls": ("/futures/data/topLongShortPositionRatio", "longShortRatio"),
        "global_acct_ls": ("/futures/data/globalLongShortAccountRatio", "longShortRatio"),
        "taker_buy_sell": ("/futures/data/takerlongshortRatio", "buySellRatio"),
        "oi_usd": ("/futures/data/openInterestHist", "sumOpenInterestValue"),
    }
    local = con.execute("SELECT * FROM silver.metrics_5m WHERE symbol = ? AND ts >= ?", [symbol, lo]).df()
    local["ms"] = local.ts.astype("int64") // 10 ** 6 if local.ts.dtype.kind == "M" else \
        pd.to_datetime(local.ts).astype("int64") // 10 ** 6
    print(f"核验 {symbol}，本地 {len(local)} 个 5 分钟点")
    for col, (path, field) in ep.items():
        try:
            r = pd.DataFrame(api(path, symbol=symbol, period="5m", startTime=st, limit=500))
        except Exception as e:
            print(f"  {col:16s} API 失败：{e}")
            continue
        r["ms"] = r.timestamp.astype("int64")
        m = local.merge(r[["ms", field]], on="ms")
        if m.empty:
            print(f"  {col:16s} 时间对不上（本地与 API 无重叠时间点）")
            continue
        rel = (m[col] - m[field].astype(float)).abs() / m[field].astype(float).abs()
        verdict = "✅ 一致" if rel.median() < 1e-6 else "❌ 不一致，字段映射需要调整"
        print(f"  {col:16s} 对齐 {len(m):4d} 点 · 相对误差中位数 {rel.median():.2e} · {verdict}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["load", "dq", "backfill-funding", "verify-metrics"])
    a = ap.parse_args()
    con = connect()
    if a.cmd == "load":
        load(con)
        run_dq(con)
    elif a.cmd == "dq":
        build_dim_symbol(con)
        run_dq(con)
    elif a.cmd == "backfill-funding":
        backfill_funding(con)
        build_dim_symbol(con)
    else:
        verify_metrics(con)
    con.close()


if __name__ == "__main__":
    sys.exit(main())
