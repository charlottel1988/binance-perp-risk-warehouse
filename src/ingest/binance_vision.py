"""
Binance 历史数据仓库 (data.binance.vision) 下载器 —— USDⓈ-M 永续合约

数据类型（全部为官方原始文件）：
  klines             8h K 线（OHLCV + 主动买入量）            按月
  premiumIndexKlines 8h 溢价指数 K 线（永续相对现货指数的基差）  按月
  fundingRate        每次资金费结算（含结算间隔小时数）          按月
  metrics            5 分钟：持仓量、大户多空比、主动买卖量比      按天

设计要点（对应真实数据工程要求）：
  - 幂等 + 断点续传：已下载且校验通过的文件不会重复下载
  - 完整性校验：逐个文件比对官方 .CHECKSUM (SHA-256)
  - 404 记入清单：合约未上线 / 已下架的月份不会反复重试
  - 并发 + 指数退避重试；所有结果写入 data/manifest.csv 便于审计

用法（在 perp-funding-factors 目录下）：
  python -m src.ingest.binance_vision probe                     # 先探测：BTCUSDT 每类数据各取 1 个文件看格式
  python -m src.ingest.binance_vision download --start 2023-01  # 全量下载
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone

BASE = "https://data.binance.vision/"
S3_LIST = "https://s3-ap-northeast-1.amazonaws.com/data.binance.vision"
FAPI = "https://fapi.binance.com"
RAW_DIR = "data/raw"
MANIFEST = "data/manifest.csv"
UA = {"User-Agent": "Mozilla/5.0 (research downloader)"}

# 数据类型 -> (周期粒度, 是否带 interval 子目录)
TYPES = {
    "klines": ("monthly", True),
    "premiumIndexKlines": ("monthly", True),
    "fundingRate": ("monthly", False),
    "metrics": ("daily", False),
}
INTERVAL = "8h"


class RateLimitError(RuntimeError):
    """HTTP 418/429 限流重试耗尽，明确区别于 404 缺失。"""


class GeoBlockedError(RuntimeError):
    """HTTP 451 地区合规拦截。"""


# ----------------------------------------------------------------------------- http
def http_get(url: str, timeout: int = 30, retries: int = 4) -> bytes | None:
    """返回内容；404 返回 None；418/429 限流与 451 地区拦截抛出明确异常类型。"""
    for i in range(retries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if e.code == 451:
                raise GeoBlockedError(f"HTTP 451 geo-blocked: {url}") from e
            if e.code in (418, 429):          # 被限流：多等一会，耗尽后抛出 RateLimitError
                if i == retries - 1:
                    raise RateLimitError(f"HTTP {e.code} rate-limited after {retries} retries: {url}") from e
                time.sleep(30 * (i + 1))
                continue
            if i == retries - 1:
                raise
        except Exception:
            if i == retries - 1:
                raise
        time.sleep(2 ** i)
    return None


# ----------------------------------------------------------------------------- paths
def file_url(dtype: str, symbol: str, period: str) -> str:
    """period: 'YYYY-MM'（按月）或 'YYYY-MM-DD'（按天）"""
    gran, has_interval = TYPES[dtype]
    sub = f"{INTERVAL}/" if has_interval else ""
    name = f"{symbol}-{INTERVAL}-{period}.zip" if has_interval else f"{symbol}-{dtype}-{period}.zip"
    return f"{BASE}data/futures/um/{gran}/{dtype}/{symbol}/{sub}{name}"


def local_path(url: str) -> str:
    rel = url.replace(BASE + "data/futures/um/", "")
    return os.path.join(RAW_DIR, rel)


def periods(dtype: str, start: str, end: date) -> list[str]:
    gran, _ = TYPES[dtype]
    y, m = map(int, start.split("-")[:2])
    d = date(y, m, 1)
    out = []
    if gran == "monthly":
        # 只取已经结束的月份；当月数据由日文件补齐（见 current_month_daily）
        while (d.year, d.month) < (end.year, end.month):
            out.append(f"{d:%Y-%m}")
            d = (d.replace(day=28) + timedelta(days=4)).replace(day=1)
    else:
        while d < end:
            out.append(f"{d:%Y-%m-%d}")
            d += timedelta(days=1)
    return out


def current_month_daily(dtype: str, end: date) -> list[str]:
    """按月文件只覆盖到上个月；当月 1 号到昨天用按天文件补齐。"""
    if TYPES[dtype][0] != "monthly" or dtype == "fundingRate":
        # 仓库没有按天的资金费率文件；当月资金费率在清洗阶段用 API /fapi/v1/fundingRate 补齐
        return []
    d = end.replace(day=1)
    out = []
    while d < end:
        out.append(f"{d:%Y-%m-%d}")
        d += timedelta(days=1)
    return out


def daily_url(dtype: str, symbol: str, day: str) -> str:
    _, has_interval = TYPES[dtype]
    sub = f"{INTERVAL}/" if has_interval else ""
    name = f"{symbol}-{INTERVAL}-{day}.zip" if has_interval else f"{symbol}-{dtype}-{day}.zip"
    return f"{BASE}data/futures/um/daily/{dtype}/{symbol}/{sub}{name}"


# ----------------------------------------------------------------------------- manifest
_lock = threading.Lock()


MANIFEST_FIELDS = ["url", "status", "sha256", "bytes", "fetched_at", "checksum_status"]


def load_manifest() -> dict[str, dict]:
    """按 URL 保留最新一条状态记录，兼容旧版 5 列 manifest.csv。"""
    if not os.path.exists(MANIFEST):
        return {}
    out = {}
    with open(MANIFEST, newline="") as f:
        for r in csv.DictReader(f):
            if not r.get("checksum_status"):
                r["checksum_status"] = "legacy_unspecified"
            out[r["url"]] = r
    return out


def append_manifest(row: dict):
    with _lock:
        new = not os.path.exists(MANIFEST)
        os.makedirs(os.path.dirname(MANIFEST), exist_ok=True)
        row.setdefault("checksum_status", "unknown")
        with open(MANIFEST, "a", newline="") as f:
            w = csv.DictWriter(f, fieldnames=MANIFEST_FIELDS, extrasaction="ignore")
            if new:
                w.writeheader()
            w.writerow(row)


# ----------------------------------------------------------------------------- download one
PERIOD_RE = re.compile(r"-(\d{4}-\d{2}(?:-\d{2})?)\.zip$")


def url_period(url: str) -> str:
    return PERIOD_RE.search(url).group(1)


def is_recent(url: str, days: int = 7) -> bool:
    """T+1 发布：最近几天“不存在”的文件可能只是还没上传，需要重试。"""
    p = url_period(url)
    d = date.fromisoformat(p if len(p) == 10 else p + "-28")
    return d >= date.today() - timedelta(days=days)


def verify_local_file(path: str, expected_sha256: str) -> bool:
    """复核本地文件 SHA-256 完整性，防止磁盘损坏或半截文件。"""
    if not os.path.exists(path) or not expected_sha256:
        return False
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest() == expected_sha256


def fetch(url: str, manifest: dict, reverify_local: bool = False) -> str:
    """返回状态：ok / cached / missing / bad_checksum / rate_limited / error"""
    prev = manifest.get(url)
    path = local_path(url)
    if prev and prev["status"] == "ok" and os.path.exists(path):
        if not reverify_local or verify_local_file(path, prev.get("sha256", "")):
            return "cached"
    if prev and prev["status"] == "missing" and not is_recent(url):
        return "missing"
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        blob = http_get(url)
        if blob is None:
            append_manifest(dict(url=url, status="missing", sha256="", bytes=0,
                                 fetched_at=now, checksum_status="not_applicable"))
            return "missing"
        digest = hashlib.sha256(blob).hexdigest()
        chk = http_get(url + ".CHECKSUM")
        if chk is None:
            chk_status = "unverified_no_checksum"
        elif chk.split()[0].decode() != digest:
            append_manifest(dict(url=url, status="bad_checksum", sha256=digest, bytes=len(blob),
                                 fetched_at=now, checksum_status="mismatch"))
            return "bad_checksum"
        else:
            chk_status = "verified"
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".part"
        with open(tmp, "wb") as f:
            f.write(blob)
        os.replace(tmp, path)                     # 原子写入：中断不会留下半个文件
        append_manifest(dict(url=url, status="ok", sha256=digest, bytes=len(blob),
                             fetched_at=now, checksum_status=chk_status))
        return "ok"
    except RateLimitError:
        append_manifest(dict(url=url, status="error:RateLimitError", sha256="", bytes=0,
                             fetched_at=now, checksum_status="error"))
        return "rate_limited"
    except Exception as e:
        append_manifest(dict(url=url, status=f"error:{type(e).__name__}", sha256="", bytes=0,
                             fetched_at=now, checksum_status="error"))
        return "error"


# ----------------------------------------------------------------------------- universe
def list_s3_dirs(prefix: str) -> list[str]:
    """列出仓库某目录下的子目录（用于发现已下架的合约）。"""
    out, marker = [], ""
    ns = "{http://s3.amazonaws.com/doc/2006-03-01/}"
    while True:
        url = f"{S3_LIST}?delimiter=/&prefix={prefix}" + (f"&marker={marker}" if marker else "")
        root = ET.fromstring(http_get(url))
        names = [p.find(f"{ns}Prefix").text for p in root.findall(f"{ns}CommonPrefixes")]
        out += [n[len(prefix):].strip("/") for n in names]
        if root.findtext(f"{ns}IsTruncated") != "true" or not names:
            return out
        marker = names[-1]


def universe(top: int, quote: str = "USDT") -> list[str]:
    """
    当前成交额前 top 的永续合约 + 仓库里存在、但已不在交易的合约（已下架）。
    只用当前在交易的合约做回测会产生幸存者偏差：下架的往往是暴跌的币。
    """
    info = json.loads(http_get(f"{FAPI}/fapi/v1/exchangeInfo"))
    perps = {s["symbol"]: s["status"] for s in info["symbols"]
             if s["contractType"] == "PERPETUAL" and s["quoteAsset"] == quote}
    tick = json.loads(http_get(f"{FAPI}/fapi/v1/ticker/24hr"))
    vol = {t["symbol"]: float(t["quoteVolume"]) for t in tick if t["symbol"] in perps and perps[t["symbol"]] == "TRADING"}
    active = sorted(vol, key=vol.get, reverse=True)[:top]
    try:
        listed = list_s3_dirs("data/futures/um/monthly/klines/")
        delisted = [s for s in listed if s.endswith(quote) and (s not in perps or perps[s] != "TRADING")]
        delisted = [s for s in delisted if re.fullmatch(r"[A-Z0-9]+USDT", s)]
    except Exception as e:
        print(f"  [warn] 无法列出仓库目录（{e}），仅使用当前在交易合约 —— 报告中需注明幸存者偏差")
        delisted = []
    return active + sorted(set(delisted) - set(active))


# ----------------------------------------------------------------------------- probe
def peek_zip(blob: bytes, n: int = 3) -> tuple[str, list[str]]:
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        name = z.namelist()[0]
        lines = z.read(name).decode().splitlines()
    return name, lines[:n] + [f"... 共 {len(lines)} 行"]


def probe():
    sym = "BTCUSDT"
    last_month = (date.today().replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
    yday = (date.today() - timedelta(days=2)).strftime("%Y-%m-%d")
    checks = [(dt, file_url(dt, sym, yday if TYPES[dt][0] == "daily" else last_month)) for dt in TYPES]
    checks.append(("klines(旧格式 2021)", file_url("klines", sym, "2021-06")))
    checks.append(("fundingRate(旧格式 2021)", file_url("fundingRate", sym, "2021-06")))
    for name, url in checks:
        print(f"\n=== {name}\n{url}")
        blob = http_get(url)
        if blob is None:
            print("  404 不存在")
            continue
        chk = http_get(url + ".CHECKSUM")
        ok = chk is not None and chk.split()[0].decode() == hashlib.sha256(blob).hexdigest()
        fname, lines = peek_zip(blob)
        print(f"  大小 {len(blob) / 1024:.0f} KB · 校验 {'通过' if ok else '失败/无校验文件'} · 包内文件 {fname}")
        for ln in lines:
            print("  | " + ln)
    print("\n=== 仓库目录列举（用于发现已下架合约）")
    try:
        syms = list_s3_dirs("data/futures/um/monthly/klines/")
        print(f"  仓库共有 {len(syms)} 个 USDⓈ-M 合约目录，例如 {syms[:5]}")
    except Exception as e:
        print(f"  失败：{e}")
    print("\n=== Binance API（获取当前合约列表）")
    try:
        info = json.loads(http_get(f"{FAPI}/fapi/v1/exchangeInfo"))
        perps = [s for s in info["symbols"] if s["contractType"] == "PERPETUAL" and s["quoteAsset"] == "USDT"]
        print(f"  当前 USDT 永续合约 {len(perps)} 个，状态分布 "
              f"{dict((st, sum(s['status'] == st for s in perps)) for st in {s['status'] for s in perps})}")
    except Exception as e:
        print(f"  失败：{e}")


# ----------------------------------------------------------------------------- download all
def run_jobs(jobs: list[str], workers: int, label: str) -> dict:
    manifest = load_manifest()
    print(f"[{label}] 文件 {len(jobs):,} 个 · 并发 {workers}")
    stats, t0 = {}, time.time()
    with ThreadPoolExecutor(workers) as ex:
        futs = [ex.submit(fetch, u, manifest) for u in jobs]
        for i, fu in enumerate(as_completed(futs), 1):
            st = fu.result()
            stats[st] = stats.get(st, 0) + 1
            if i % 1000 == 0 or i == len(jobs):
                rate = i / max(time.time() - t0, 1e-9)
                eta = (len(jobs) - i) / max(rate, 1e-9)
                print(f"  {i:>8,}/{len(jobs):,}  {stats}  剩余约 {eta / 60:.0f} 分钟", flush=True)
    return stats


def listing_ranges() -> dict[str, tuple[str, str]]:
    """从已下载的 K 线文件推出每个合约实际有数据的日期区间（上市 -> 下架）。"""
    rng = {}
    for url, r in load_manifest().items():
        if r["status"] != "ok" or "/klines/" not in url:
            continue
        sym = url.split("/klines/")[1].split("/")[0]
        p = url_period(url)
        first = p + "-01" if len(p) == 7 else p
        last = (date.fromisoformat(p + "-28") + timedelta(days=4)).replace(day=1) - timedelta(days=1) if len(p) == 7 \
            else date.fromisoformat(p)
        lo, hi = rng.get(sym, (first, str(last)))
        rng[sym] = (min(lo, first), max(hi, str(last)))
    return rng


def download(start: str, top: int, workers: int, types: list[str], reuse_universe: bool = False):
    end = date.today() - timedelta(days=1)       # 仓库文件通常 T+1 发布
    uni_path = "data/universe.json"
    if reuse_universe and os.path.exists(uni_path):
        syms = json.load(open(uni_path))["symbols"]
        print(f"[info] 复用本地标的池 {uni_path}（{len(syms)} 个合约）")
    else:
        try:
            syms = universe(top)
            os.makedirs(RAW_DIR, exist_ok=True)
            with open(uni_path, "w") as f:
                json.dump(dict(generated_at=datetime.now(timezone.utc).isoformat(), symbols=syms), f, indent=1)
        except Exception as e:
            if os.path.exists(uni_path):
                syms = json.load(open(uni_path))["symbols"]
                print(f"[warn] Binance API 获取标的池失败（{e}），自动回退使用本地 {uni_path}（{len(syms)} 个合约）")
            else:
                raise
    os.makedirs(RAW_DIR, exist_ok=True)
    print(f"合约 {len(syms)} 个（含已下架）· 数据类型 {types} · 起始 {start}")

    # 第一阶段：按月文件（数量少），顺便确定每个合约的上市区间
    monthly = [t for t in types if TYPES[t][0] == "monthly"]
    jobs = []
    for s in syms:
        for dt in monthly:
            jobs += [file_url(dt, s, p) for p in periods(dt, start, end)]
            jobs += [daily_url(dt, s, d) for d in current_month_daily(dt, end)]
    stats = run_jobs(jobs, workers, "按月文件")

    # 第二阶段：按天文件，只请求合约实际存续的日期
    daily = [t for t in types if TYPES[t][0] == "daily"]
    if daily:
        rng = listing_ranges() if "klines" in types else {}
        jobs = []
        for s in syms:
            lo, hi = rng.get(s, (None, None))
            if "klines" in types and lo is None:
                continue                          # 起始日之后从未交易过
            for dt in daily:
                for p in periods(dt, start, end):
                    if lo is None or lo <= p <= hi:
                        jobs.append(file_url(dt, s, p))
        st2 = run_jobs(jobs, workers, "按天文件")
        for k, v in st2.items():
            stats[k] = stats.get(k, 0) + v
    bad = stats.get("error", 0) + stats.get("bad_checksum", 0)
    print("完成。" + (f"有 {bad} 个文件失败，重新运行同一命令即可只重试失败的文件。" if bad else "全部成功。"))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("probe")
    d = sub.add_parser("download")
    d.add_argument("--start", default="2023-01", help="起始月份 YYYY-MM")
    d.add_argument("--top", type=int, default=80, help="当前成交额前 N 的在交易合约（另加全部已下架合约）")
    d.add_argument("--workers", type=int, default=8)
    d.add_argument("--types", default=",".join(TYPES), help="逗号分隔，默认全部")
    a = ap.parse_args()
    if a.cmd == "probe":
        probe()
    else:
        # 失败的文件重新运行时要重试：从清单里去掉 error / bad_checksum 记录
        if os.path.exists(MANIFEST):
            rows = [r for r in load_manifest().values() if r["status"] in ("ok", "missing")]
            with open(MANIFEST, "w", newline="") as f:
                w = csv.DictWriter(f, fieldnames=["url", "status", "sha256", "bytes", "fetched_at"])
                w.writeheader()
                w.writerows(rows)
        download(a.start, a.top, a.workers, [t for t in a.types.split(",") if t])


if __name__ == "__main__":
    sys.exit(main())
