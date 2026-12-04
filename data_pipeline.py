"""
1m download -> clean -> resample to 5m/15m/1h/4h/1D/1W/1M/1Y with session alignment.

Setup:
    pip install pandas pyarrow requests

Usage:
    python data_pipeline.py binance            # download Binance 1m monthly zips
    python data_pipeline.py dukascopy          # download Dukascopy 1m daily blocks
    python data_pipeline.py resample           # clean + resample everything found in data/raw
    python data_pipeline.py all

Output:
    data/raw/<source>/...              raw downloads
    data/clean/<SYMBOL>_1m.parquet     cleaned 1m master
    data/out/<SYMBOL>_<TF>.csv         resampled bars (timestamps = bar OPEN time)
"""
import io
import lzma
import sys
import time
import zipfile
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import numpy as np
import pandas as pd
import requests

ROOT = Path("data")
RAW, CLEAN, OUT = ROOT / "raw", ROOT / "clean", ROOT / "out"

# ---------------------------------------------------------------- config
BINANCE_SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT"]
BINANCE_MARKET = "spot"            # "spot" (2017+) or "futures/um" (2019+)
BINANCE_START = date(2017, 8, 1)   # script skips months that 404

DUKA_INSTRUMENTS = {               # dukascopy datafeed id -> our symbol
    "XAUUSD": "XAUUSD",
    "GBPUSD": "GBPUSD",
    "USDJPY": "USDJPY",
    "USA500IDXUSD": "SPX500",
}
DUKA_FROM = "2003-05-01"
DUKA_START = {"SPX500": "2011-09-01"}   # the index feed is empty before this; skips ~3 000 dead requests
DUKA_POINT = {"XAUUSD": 3, "GBPUSD": 5, "USDJPY": 3, "SPX500": 3}   # decimals in the feed's integer prices
DUKA_DELAY = 1.5                   # seconds between daily requests; the feed answers bursts with HTTP 429
DUKA_STREAK = 3                    # consecutive unreachable days before the host is considered down

# Session alignment per symbol: (timezone for bar boundaries, hour the trading day starts, weekly anchor)
# Forex/metals/CFD: day opens 17:00 New York, week opens Sunday.  Crypto: UTC midnight, week opens Monday.
FX = ("America/New_York", 17, "W-SUN")
CRYPTO = ("UTC", 0, "W-MON")
SESSION = {s: CRYPTO for s in BINANCE_SYMBOLS}
SESSION.update({s: FX for s in DUKA_INSTRUMENTS.values()})

TIMEFRAMES = {"5m": "5min", "15m": "15min", "1h": "1h", "4h": "4h",
              "1D": "1D", "1W": None, "1M": "MS", "1Y": "YS"}
AGG = {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}


# ---------------------------------------------------------------- binance
def _binance_read(content: bytes) -> pd.DataFrame:
    with zipfile.ZipFile(io.BytesIO(content)) as z:
        raw = pd.read_csv(z.open(z.namelist()[0]), header=None, usecols=range(6),
                          names=["t", "open", "high", "low", "close", "volume"])
    # Binance spot switched to microsecond timestamps in 2025
    unit = "us" if raw["t"].iloc[0] > 1e14 else "ms"
    raw.index = pd.to_datetime(raw.pop("t"), unit=unit, utc=True)
    return raw.astype(float)


def download_binance():
    today = date.today()
    for sym in BINANCE_SYMBOLS:
        out_dir = RAW / "binance" / sym
        out_dir.mkdir(parents=True, exist_ok=True)
        y, m = BINANCE_START.year, BINANCE_START.month
        while (y, m) <= (today.year, today.month):
            tag = f"{y}-{m:02d}"
            dest = out_dir / f"{sym}-1m-{tag}.parquet"
            current = (y, m) == (today.year, today.month)
            if not dest.exists() or current:
                url = (f"https://data.binance.vision/data/{BINANCE_MARKET}/monthly/klines/"
                       f"{sym}/1m/{sym}-1m-{tag}.zip")
                r = requests.get(url, timeout=120)
                if r.status_code == 200:
                    _binance_read(r.content).to_parquet(dest)
                    print(f"ok   {sym} {tag}")
                elif r.status_code != 404: # skip 404s, they are expected for months with no trades
                    print(f"FAIL {sym} {tag} HTTP {r.status_code}")
                # current month has no monthly zip yet; re-run later or add daily zips
            y, m = (y + 1, 1) if m == 12 else (y, m + 1)


# ---------------------------------------------------------------- dukascopy
# One file per UTC day: LZMA-compressed 24-byte big-endian records of
# (seconds into the day, open, close, low, high, volume), prices as scaled integers.
DUKA_URL = ("https://datafeed.dukascopy.com/datafeed/{feed}/{y}/{m0:02d}/{d:02d}/"
            "BID_candles_min_1.bi5")
DUKA_REC = np.dtype([("t", ">u4"), ("open", ">i4"), ("close", ">i4"),
                     ("low", ">i4"), ("high", ">i4"), ("volume", ">f4")])


def _duka_day(session, feed: str, day: date, scale: int):
    url = DUKA_URL.format(feed=feed, y=day.year, m0=day.month - 1, d=day.day)
    for attempt in range(3):
        try:
            r = session.get(url, timeout=60)
            if r.status_code == 404:
                return None
            if r.status_code == 429:
                raise requests.HTTPError("HTTP 429", response=r)
            r.raise_for_status()
            break
        except requests.RequestException as e:
            if attempt == 2:
                raise
            resp = e.response
            retry_after = resp.headers.get("Retry-After") if resp is not None else None
            try:
                wait = int(retry_after or 0)
            except ValueError:
                try:
                    retry_at = parsedate_to_datetime(retry_after)
                    if retry_at.tzinfo is None:
                        retry_at = retry_at.replace(tzinfo=timezone.utc)
                    wait = max(0, int((retry_at - datetime.now(timezone.utc)).total_seconds()))
                except (TypeError, ValueError, OverflowError):
                    wait = 0
            time.sleep(max(wait, 2 ** attempt * 2))
        finally:
            time.sleep(DUKA_DELAY)
    if not r.content:
        return None
    data = lzma.decompress(r.content)
    if len(data) % DUKA_REC.itemsize:
        raise ValueError(f"truncated Dukascopy record payload for {day}")
    rec = np.frombuffer(data, dtype=DUKA_REC)
    if not rec.size:
        return None
    if (rec["t"] >= 86400).any() or (np.diff(rec["t"].astype(np.int64)) <= 0).any():
        raise ValueError(f"invalid or unordered Dukascopy timestamps for {day}")
    div = float(10 ** scale)
    df = pd.DataFrame({k: rec[k] / div for k in ("open", "high", "low", "close")})
    df["volume"] = rec["volume"].astype(float)
    df.index = pd.Timestamp(day.year, day.month, day.day, tz="UTC") + pd.to_timedelta(rec["t"], unit="s")
    df = df[df["volume"] > 0]      # the feed pads closed minutes with flats; those are not trades
    return df if len(df) else None


def _duka_month(session, feed: str, sym: str, y: int, m: int, staging_dir: Path):
    """Return (bars, failed days), checkpointing successful days until the month is complete.

    Raises FeedDown when consecutive days fail, which means the host is down rather than a day being odd.
    """
    start = date(y, m, 1)
    month_end = date(y + 1, 1, 1) if m == 12 else date(y, m + 1, 1)
    today = datetime.now(timezone.utc).date()
    end = min(month_end, today + timedelta(days=1))
    staging_dir.mkdir(parents=True, exist_ok=True)
    parts, failed, streak = [], [], 0
    for i in range((end - start).days):
        day = start + timedelta(i)
        if day.weekday() == 5:     # nothing trades on Saturday
            continue
        is_today = day == today
        day_path = staging_dir / f"{day.isoformat()}.parquet"
        done_path = staging_dir / f"{day.isoformat()}.done"
        current_path = staging_dir / f"{day.isoformat()}.current"
        if not is_today and done_path.exists():
            if day_path.exists():
                parts.append(pd.read_parquet(day_path))
            continue
        try:
            part = _duka_day(session, feed, day, DUKA_POINT[sym])
        except (requests.RequestException, lzma.LZMAError, ValueError) as e:
            failed.append(f"{day} ({type(e).__name__})")
            streak += 1
            if streak >= DUKA_STREAK:
                raise FeedDown(f"{DUKA_STREAK} consecutive days unreachable, last: {failed[-1]}") from e
            continue
        streak = 0
        if part is not None:
            parts.append(part)
        if not is_today:
            if part is not None:
                tmp = day_path.with_name(day_path.name + ".tmp")
                part.to_parquet(tmp)
                tmp.replace(day_path)
            done_path.touch()
            if current_path.exists():
                current_path.unlink()
        else:
            if part is not None:
                tmp = day_path.with_name(day_path.name + ".tmp")
                part.to_parquet(tmp)
                tmp.replace(day_path)
            elif day_path.exists():
                day_path.unlink()
            current_path.touch()
    df = pd.concat(parts) if parts else pd.DataFrame()
    return df, failed


def download_dukascopy():
    today = datetime.now(timezone.utc).date()
    start_dates = {
        sym: max(date.fromisoformat(DUKA_FROM), date.fromisoformat(DUKA_START.get(sym, DUKA_FROM)))
        for sym in DUKA_INSTRUMENTS.values()
    }
    first_month = min(start_dates.values()).replace(day=1)
    month = first_month
    with requests.Session() as session:
        while month <= today.replace(day=1):
            for feed, sym in DUKA_INSTRUMENTS.items():
                if month < start_dates[sym].replace(day=1):
                    continue
                out_dir = RAW / "dukascopy" / sym
                out_dir.mkdir(parents=True, exist_ok=True)
                tag = f"{month.year}-{month.month:02d}"
                dest = out_dir / f"{sym}-1m-{tag}.parquet"
                current = month.year == today.year and month.month == today.month
                staging_dir = out_dir / ".partial" / tag
                if dest.exists() and not current and not staging_dir.exists():
                    continue
                try:
                    df, failed = _duka_month(
                        session, feed, sym, month.year, month.month, staging_dir
                    )
                except FeedDown as e:
                    print(f"STOP {sym}: {e}. Re-run later to continue from {tag}.")
                    return
                if failed:
                    # Preserve successful day checkpoints so the retry only requests missing days.
                    print(f"FAIL {sym} {tag}, {len(failed)} days unreachable: {', '.join(failed[:5])}"
                          + (f" (+{len(failed) - 5} more)" if len(failed) > 5 else ""))
                elif df.empty:
                    print(f"---  {sym} {tag}, no data")
                else:
                    tmp = dest.with_name(dest.name + ".tmp")
                    df.to_parquet(tmp)
                    tmp.replace(dest)
                    if not (staging_dir / f"{today.isoformat()}.current").exists():
                        for checkpoint in staging_dir.iterdir():
                            checkpoint.unlink()
                        staging_dir.rmdir()
                    print(f"ok   {sym} {tag}, {len(df)} bars")
            month = (month.replace(year=month.year + 1, month=1)
                     if month.month == 12 else month.replace(month=month.month + 1))


# ---------------------------------------------------------------- load + clean
def load_raw(sym: str) -> pd.DataFrame:
    parts = []
    for source in ("binance", "dukascopy"):
        for p in sorted((RAW / source / sym).glob("*.parquet")):
            parts.append(pd.read_parquet(p))
    if not parts:
        return pd.DataFrame()
    return pd.concat(parts)


def clean(df: pd.DataFrame, sym: str) -> pd.DataFrame:
    n0 = len(df)
    df = df[~df.index.duplicated(keep="last")].sort_index()
    # structural sanity
    bad = (df.high < df[["open", "close", "low"]].max(axis=1)) | \
          (df.low > df[["open", "close", "high"]].min(axis=1)) | (df[["open", "high", "low", "close"]] <= 0).any(axis=1)
    df = df[~bad]
    # absurd wicks: bar range > 10x its 1-hour rolling median range AND > 1% of price
    rng = (df.high - df.low)
    med = rng.rolling(60, min_periods=20).median()
    spike = (rng > 10 * med) & (rng / df.close > 0.01)
    df = df[~spike.fillna(False)]
    # report gaps (not filled: forex has weekend gaps by design)
    gaps = df.index.to_series().diff()
    big = gaps[gaps > pd.Timedelta(hours=6)]
    print(f"{sym}: {n0} -> {len(df)} rows | removed {bad.sum()} invalid, {int(spike.sum())} spikes | "
          f"{len(big)} gaps >6h (weekends included)")
    return df


# ---------------------------------------------------------------- resample
def resample_all(df: pd.DataFrame, sym: str):
    tz, hour, week_anchor = SESSION[sym]
    # Work in naive wall-clock time of the session timezone, shifted so the trading day starts at 00:00.
    # This makes 4h/1D/1W/1M/1Y bins line up with TradingView's session boundaries (DST-safe).
    local = df.tz_convert(tz).tz_localize(None)
    local.index = local.index - pd.Timedelta(hours=hour)
    for name, rule in TIMEFRAMES.items():
        if name == "1W":
            r = local.resample(week_anchor, closed="left", label="left").agg(AGG)
        else:
            r = local.resample(rule, closed="left", label="left").agg(AGG)
        r = r.dropna(subset=["open"])
        r.index = r.index + pd.Timedelta(hours=hour)   # back to real bar-open wall time
        r.index.name = f"time_{tz}"
        r.to_csv(OUT / f"{sym}_{name}.csv")
    print(f"{sym}: wrote {', '.join(TIMEFRAMES)}")


def run_resample():
    CLEAN.mkdir(parents=True, exist_ok=True)
    OUT.mkdir(parents=True, exist_ok=True)
    for sym in SESSION:
        df = load_raw(sym)
        if df.empty:
            print(f"{sym}: no raw data, skipping")
            continue
        df = clean(df, sym)
        df.to_parquet(CLEAN / f"{sym}_1m.parquet")
        resample_all(df, sym)


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "all"
    if cmd in ("binance", "all"):
        download_binance()
    if cmd in ("dukascopy", "all"):
        download_dukascopy()
    if cmd in ("resample", "all"):
        run_resample()
