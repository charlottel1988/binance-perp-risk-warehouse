"""
原始文件解析（纯 pandas，不依赖数据库，便于单元测试）。

每个函数输入一个 zip 的字节，输出清洗层（silver）统一格式的 DataFrame。
处理的真实数据问题：
  1. 旧文件无表头 / 新文件有表头                      -> 按首字符自动判断
  2. 时间戳单位（毫秒；仓库 2025 年起部分数据改为微秒） -> 统一为毫秒
  3. 资金费结算时间有毫秒级抖动（...001、...007）        -> 取整到分钟
  4. 指标文件时间不连续、可能乱序                      -> 排序去重，缺口在质量检查中统计
  5. 已下架合约的“僵尸 K 线”（成交量 0、价格不动）       -> is_tradable = False
"""
from __future__ import annotations

import io
import zipfile

import numpy as np
import pandas as pd

KLINE_COLS = ["open_time", "open", "high", "low", "close", "volume", "close_time", "quote_volume",
              "n_trades", "taker_buy_volume", "taker_buy_quote_volume", "ignore"]
FUNDING_COLS = ["calc_time", "funding_interval_hours", "last_funding_rate"]
METRICS_COLS = ["create_time", "symbol", "sum_open_interest", "sum_open_interest_value",
                "count_toptrader_long_short_ratio", "sum_toptrader_long_short_ratio",
                "count_long_short_ratio", "sum_taker_long_short_vol_ratio"]
# 字段含义（需用 API 核验，见 verify-metrics 子命令）
METRICS_RENAME = {
    "sum_open_interest": "oi_contracts",                    # 持仓量（币本位张数/数量）
    "sum_open_interest_value": "oi_usd",                    # 持仓价值（USDT）
    "count_toptrader_long_short_ratio": "top_acct_ls",      # 大户账户数多空比
    "sum_toptrader_long_short_ratio": "top_pos_ls",         # 大户持仓量多空比
    "count_long_short_ratio": "global_acct_ls",             # 全市场账户数多空比
    "sum_taker_long_short_vol_ratio": "taker_buy_sell",     # 主动买入量 / 主动卖出量
}


def _read_csv(blob: bytes, cols: list[str]) -> pd.DataFrame:
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        raw = z.read(z.namelist()[0])
    if not raw.strip():
        return pd.DataFrame(columns=cols)
    first = raw.lstrip()[:1]
    has_header = not (first.isdigit() or first == b"-")
    df = pd.read_csv(io.BytesIO(raw), header=0 if has_header else None)
    if not has_header:
        df.columns = cols[: df.shape[1]]
    return df


def _to_ms(x: pd.Series) -> pd.Series:
    """毫秒 13 位；微秒 16 位 -> 除以 1000。"""
    x = pd.to_numeric(x, errors="coerce").astype("int64")
    return np.where(x > 10 ** 14, x // 1000, x)


def parse_klines(blob: bytes, symbol: str) -> pd.DataFrame:
    df = _read_csv(blob, KLINE_COLS)
    if df.empty:
        return df
    df = df.rename(columns={"count": "n_trades"})
    out = pd.DataFrame({
        "symbol": symbol,
        "open_time": pd.to_datetime(_to_ms(df["open_time"]), unit="ms", utc=True),
        "open": df["open"].astype(float), "high": df["high"].astype(float),
        "low": df["low"].astype(float), "close": df["close"].astype(float),
        "volume": df["volume"].astype(float), "quote_volume": df["quote_volume"].astype(float),
        "n_trades": df["n_trades"].astype("int64"),
        "taker_buy_quote": df["taker_buy_quote_volume"].astype(float),
    })
    # 僵尸 K 线：没有任何成交（已下架/停牌后仓库仍按时间生成占位行）
    out["is_tradable"] = out["n_trades"] > 0
    return out.drop_duplicates(["symbol", "open_time"], keep="last")


def parse_premium(blob: bytes, symbol: str) -> pd.DataFrame:
    df = _read_csv(blob, KLINE_COLS)
    if df.empty:
        return df
    out = pd.DataFrame({
        "symbol": symbol,
        "open_time": pd.to_datetime(_to_ms(df["open_time"]), unit="ms", utc=True),
        "prem_open": df["open"].astype(float), "prem_high": df["high"].astype(float),
        "prem_low": df["low"].astype(float), "prem_close": df["close"].astype(float),
    })
    return out.drop_duplicates(["symbol", "open_time"], keep="last")


def parse_funding(blob: bytes, symbol: str) -> pd.DataFrame:
    df = _read_csv(blob, FUNDING_COLS)
    if df.empty:
        return df
    raw_ms = _to_ms(df["calc_time"])
    rounded = (raw_ms + 30_000) // 60_000 * 60_000              # 抖动取整到分钟
    out = pd.DataFrame({
        "symbol": symbol,
        "funding_time": pd.to_datetime(rounded, unit="ms", utc=True),
        "interval_h": df["funding_interval_hours"].astype("int64"),
        "funding_rate": df["last_funding_rate"].astype(float),
        "raw_calc_ms": raw_ms.astype("int64"),
        "source": "vision",
    })
    return out.drop_duplicates(["symbol", "funding_time"], keep="last")


def parse_metrics(blob: bytes, symbol: str) -> pd.DataFrame:
    df = _read_csv(blob, METRICS_COLS)
    if df.empty:
        return df
    out = pd.DataFrame({"symbol": symbol,
                        "ts": pd.to_datetime(df["create_time"], utc=True, errors="coerce")})
    for src, dst in METRICS_RENAME.items():
        out[dst] = pd.to_numeric(df[src], errors="coerce") if src in df else np.nan
    out = out.dropna(subset=["ts"]).sort_values("ts")
    return out.drop_duplicates(["symbol", "ts"], keep="last")


PARSERS = {
    "klines": ("klines_8h", parse_klines, ["symbol", "open_time"]),
    "premiumIndexKlines": ("premium_8h", parse_premium, ["symbol", "open_time"]),
    "fundingRate": ("funding", parse_funding, ["symbol", "funding_time"]),
    "metrics": ("metrics_5m", parse_metrics, ["symbol", "ts"]),
}
