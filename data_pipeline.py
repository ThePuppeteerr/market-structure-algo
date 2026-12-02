"""
1m download -> clean -> resample to 5m/15m/1h/4h/1D/1W/1M/1Y with session alignment.

Setup:
    pip install pandas pyarrow requests
    Node.js installed (for Dukascopy via npx dukascopy-node)

Usage:
    python data_pipeline.py binance            # download Binance 1m monthly zips
    python data_pipeline.py dukascopy          # download Dukascopy 1m via npx
    python data_pipeline.py resample           # clean + resample everything found in data/raw
    python data_pipeline.py all

Output:
    data/raw/<source>/...              raw downloads
    data/clean/<SYMBOL>_1m.parquet     cleaned 1m master
    data/out/<SYMBOL>_<TF>.csv         resampled bars (timestamps = bar OPEN time)
"""
import io
import subprocess
import sys
import zipfile
from datetime import date
from pathlib import Path

import pandas as pd
import requests

ROOT = Path("data")
RAW, CLEAN, OUT = ROOT / "raw", ROOT / "clean", ROOT / "out"

# ---------------------------------------------------------------- config
BINANCE_SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT"]
BINANCE_MARKET = "spot"            # "spot" (2017+) or "futures/um" (2019+)
BINANCE_START = date(2017, 8, 1)   # script skips months that 404

DUKA_INSTRUMENTS = {               # dukascopy-node id -> our symbol
    "xauusd": "XAUUSD",
    "gbpusd": "GBPUSD",
    "usdjpy": "USDJPY",
    "usa500idxusd": "SPX500",
}
DUKA_FROM = "2003-05-01"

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
                elif r.status_code != 404:
                    print(f"FAIL {sym} {tag} HTTP {r.status_code}")
                # current month has no monthly zip yet; re-run later or add daily zips
            y, m = (y + 1, 1) if m == 12 else (y, m + 1)


# ---------------------------------------------------------------- dukascopy
def download_dukascopy():
    for inst, sym in DUKA_INSTRUMENTS.items():
        out_dir = RAW / "dukascopy" / sym
        out_dir.mkdir(parents=True, exist_ok=True)
        cmd = ["npx", "--yes", "dukascopy-node", "-i", inst, "-from", DUKA_FROM,
               "-to", date.today().isoformat(), "-t", "m1", "-f", "csv",
               "-dir", str(out_dir), "-fn", f"{sym}_1m"]
        print(" ".join(cmd))
        subprocess.run(cmd, check=False)


# ---------------------------------------------------------------- load + clean
def load_raw(sym: str) -> pd.DataFrame:
    parts = []
    for p in sorted((RAW / "binance" / sym).glob("*.parquet")):
        parts.append(pd.read_parquet(p))
    for p in sorted((RAW / "dukascopy" / sym).glob("*.csv")):
        d = pd.read_csv(p)
        d.index = pd.to_datetime(d.pop("timestamp"), unit="ms", utc=True)
        parts.append(d[["open", "high", "low", "close", "volume"]].astype(float))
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
