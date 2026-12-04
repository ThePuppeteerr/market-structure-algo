# Market Structure Algorithm

**One clean 1-minute master per instrument → eight session-aligned timeframes, ready for market-structure analysis.**

Most multi-timeframe work breaks in the same three places: the sources disagree, the bars are stamped with
the wrong edge time, and daily/weekly bars are cut at midnight even when the instrument never trades at
midnight. This repository fixes that at the data layer — before any indicator, swing detection or
order-block logic touches it.

![BTCUSDT daily candles rebuilt from one-minute data](docs/assets/btc-daily.svg)

---

## Table of contents

- [What this gives you](#what-this-gives-you)
- [How the pipeline works](#how-the-pipeline-works)
- [Step 1 · Download](#step-1--download)
- [Step 2 · Clean](#step-2--clean)
- [Step 3 · Resample with session alignment](#step-3--resample-with-session-alignment)
- [Aggregation rules](#aggregation-rules)
- [Outputs](#outputs)
- [Structure-model baseline](#structure-model-baseline)
- [Detailed model-pipeline breakdown](docs/model-pipeline-session-breakdown.md)
- [Repository layout](#repository-layout)
- [Quick start](#quick-start)
- [Testing](#testing)
- [Configuration](#configuration)
- [Design decisions](#design-decisions)
- [Documentation](#documentation)
- [Requirements](#requirements)

---

## What this gives you

| Problem with naive resampling | What the pipeline does instead |
| --- | --- |
| Bars stamped with the **close** time, so a 09:30 candle is labelled 09:34 | Every bar is stamped with its **open** time, and bins are left-closed `[start, end)` |
| `1D` means "midnight", which is wrong for FX, metals and index CFDs | Daily bars start at **17:00 New York** for FX-listed symbols, **00:00 UTC** for crypto |
| Timeframes aggregated from each other (`5m → 15m → 1h`) drift out of sync | Every timeframe is resampled **straight from the 1-minute master**, so extremes always agree |
| Duplicate months, impossible candles, exchange wick glitches silently corrupt swings | Four deterministic filters drop them and **print exactly what was removed** |
| Weekend gaps get forward-filled, inventing price action that never happened | Gaps are **counted and left empty** |

## How the pipeline works

![Data pipeline overview: download, clean, resample, use](docs/assets/pipeline-overview.svg)

Four stages, one entry point. `data/raw` is immutable download material, `data/clean` is the single
1-minute master per symbol, and `data/out` holds the resampled CSVs.

## Step 1 · Download

Two sources, both downloaded as raw monthly blocks so a failed run never leaves a half-written file:

| Source | Instruments | Granularity | History | Transport |
| --- | --- | --- | --- | --- |
| [Binance Vision](https://data.binance.vision) | `BTCUSDT` `ETHUSDT` `SOLUSDT` | monthly 1m klines (zip → parquet) | 2017-08 → present | HTTPS |
| [Dukascopy](https://www.dukascopy.com) | `XAUUSD` `GBPUSD` `USDJPY` `SPX500` | daily 1m blocks (`.bi5` → parquet) | 2003-05 → present | HTTPS |

- Binance months that 404 (before listing) are skipped without aborting the loop.
- The current month has no monthly zip yet, so it is always re-fetched on the next run.
- Binance switched spot klines from millisecond to microsecond timestamps in 2025; the reader detects the
  unit from the first row instead of assuming one.
- Dukascopy publishes one LZMA-compressed file per UTC day from its `datafeed` archive, which serves
  requests directly — no Node.js, no `npx`. Each record is a 24-byte big-endian tuple of
  `(seconds into day, open, close, low, high, volume)` with prices as scaled integers (`DUKA_POINT`).
  Files are grouped into monthly parquet blocks, so the layout mirrors Binance.
- Minutes with zero volume are the feed's flat padding for closed periods, not trades, and are dropped.
- The archive throttles bursts with HTTP 429, so days are requested serially with a delay and retried with
  backoff. A month is only written once every one of its days was fetched. Successful days are checkpointed
  while a month is incomplete, so re-running requests only missing days instead of downloading the whole
  month again. Symbols are processed month-by-month so a long run does not spend all its time on XAUUSD
  before beginning the other instruments. The current UTC day stays provisional and is refreshed until it
  becomes a completed day. A malformed or truncated record payload fails that day rather than silently
  accepting incomplete data.

## Step 2 · Clean

![Raw to clean: exactly what gets removed](docs/assets/data-quality.svg)

Applied in this order, on the concatenated 1-minute frame:

1. **Deduplicate** — keep the last row for a repeated timestamp, then sort the index.
2. **Invalid OHLC** — drop bars where `high < max(open, close)`, `low > min(open, close)`, or any price is `≤ 0`.
3. **Absurd wicks** — drop a bar when its range is more than `10×` the trailing 60-bar median range **and**
   larger than `1%` of price. This keeps real volatility and removes single-print glitches.
4. **Gaps** — every gap longer than 6 hours is counted and printed, never filled.

Nothing is interpolated, shifted or repaired silently: the console line is the audit trail.

## Step 3 · Resample with session alignment

This is the part that makes the output usable for structure work.

![Where does a 1D bar actually start: UTC for crypto, 17:00 New York for FX](docs/assets/session-alignment.svg)

Crypto trades 24/7, so its trading day *is* the UTC calendar day. FX, metals and index CFDs reopen at
**17:00 New York** — that is when the daily bar actually starts, and it is the boundary TradingView uses for
`4h` and `1D` FX bars. The pipeline encodes that as a per-symbol session tuple:

```python
# (timezone for bar boundaries, hour the trading day starts, weekly anchor)
CRYPTO = ("UTC", 0, "W-MON")               # day opens 00:00 UTC, week opens Monday
FX     = ("America/New_York", 17, "W-SUN") # day opens 17:00 NY,   week opens Sunday 17:00 NY
```

Binning then works in **naive local wall-clock time**, shifted so the session opens at 00:00, and the shift is
undone afterwards. Because the conversion happens before the shift, DST transitions are handled by
`tz_convert` instead of by hand — no hardcoded UTC offsets anywhere.

```
tz_convert(session_tz) → drop tz → subtract session hour → resample → add session hour back
```

## Aggregation rules

![Five one-minute bars become one five-minute bar](docs/assets/resample-ohlcv.svg)

| Column | Rule | Note |
| --- | --- | --- |
| `open` | first | open of the first 1m bar in the bin |
| `high` | max | highest high in the bin |
| `low` | min | lowest low in the bin |
| `close` | last | close of the last 1m bar in the bin |
| `volume` | sum | additive across the bin |

Every timeframe — `5m`, `15m`, `1h`, `4h`, `1D`, `1W`, `1M`, `1Y` — is produced by the same single pass over
the 1-minute master. There is no chained resampling, so a `1D` bar and its 24 constituent `1h` bars can never
contradict each other.

## Outputs

![Same 41 days of BTCUSDT at 1D, 4h and 1h](docs/assets/timeframe-zoom.svg)

`data/out/<SYMBOL>_<TF>.csv` — one file per symbol and timeframe, UTF-8, comma separated:

```csv
time_UTC,open,high,low,close,volume
2017-08-17,4261.48,4485.39,4200.74,4285.08,772.830357
2017-08-18,4285.08,4371.52,3938.77,4108.37,1132.853737
2017-08-19,4108.37,4184.69,3882.59,4139.98,357.397950
```

The index column is named `time_<TZ>` (`time_UTC` for crypto, `time_America/New_York` for FX), and the value
is always the **bar open** in that session's local wall-clock time.

### Dataset snapshot

Produced by an actual run of this repository:

| Symbol | 1m rows | First bar | Last bar | `5m` | `1h` | `1D` | `1W` |
| --- | ---: | --- | --- | ---: | ---: | ---: | ---: |
| `BTCUSDT` | 4 831 584 | 2017-08-17 | 2026-10-31 | 966 788 | 80 581 | 3 363 | 481 |
| `ETHUSDT` | 4 829 874 | 2017-08-17 | 2026-10-31 | 966 777 | 80 581 | 3 363 | 481 |
| `SOLUSDT` | 3 269 844 | 2020-08-11 | 2026-10-31 | 654 268 | 54 527 | 2 273 | 325 |

`XAUUSD`, `GBPUSD`, `USDJPY` and `SPX500` are produced the same way from the Dukascopy archive once the
download stage has run.

## Repository layout

```
market-structure-algo/
├─ data_pipeline.py          # the whole pipeline: download, clean, resample
├─ market_structure_model.py # causal features, labels, model selection and evaluation
├─ model_api.py              # optional FastAPI prediction service
├─ chart_app.py              # optional Streamlit OHLCV chart viewer
├─ requirements.txt          # pinned Python dependencies
├─ requirements-ml.txt       # optional model-training and serving dependencies
├─ requirements-charting.txt  # optional chart-viewer dependencies
├─ tests/
│  ├─ test_data_pipeline.py  # download/checkpoint and resampling edge cases
│  ├─ test_market_structure_model.py
│  └─ test_chart_app.py
├─ .gitignore                # excludes data/, bytecode and virtualenvs
├─ docs/
│  ├─ session-log.md         # how the README and diagrams were produced
│  ├─ dukascopy-migration.md # how the Dukascopy stage was rebuilt
│  ├─ troubleshooting-data-pipeline.md
│  ├─ repository-technical-breakdown.md
│  ├─ model-pipeline-session-breakdown.md
│  ├─ data-collection-investigation-2026-12-04.md
│  └─ assets/                # diagrams used by this README (SVG, no build step)
└─ data/                     # generated locally — never committed
   ├─ raw/binance/<SYM>/     #   <SYM>-1m-YYYY-MM.parquet
   ├─ raw/dukascopy/<SYM>/   #   <SYM>-1m-YYYY-MM.parquet
   ├─ clean/<SYM>_1m.parquet #   cleaned 1-minute master
   └─ out/<SYM>_<TF>.csv     #   resampled bars
```

## Quick start

```bash
# 1. Python environment (pandas 3.x needs Python 3.11+)
python -m venv .venv
.venv\Scripts\activate          # Windows
source .venv/bin/activate       # macOS / Linux
pip install -r requirements.txt

# 2. Crypto: monthly 1m klines from Binance Vision
python data_pipeline.py binance

# 3. FX / metals / index: 1m bars from the Dukascopy archive (network only)
python data_pipeline.py dukascopy

# 4. Clean everything found in data/raw and write all timeframes
python data_pipeline.py resample

# ...or all three in order
python data_pipeline.py all
```

Stages are independent and idempotent: `resample` only reads what is already on disk, and re-running a
download skips months that exist locally.

### Commands

| Command | What it does |
| --- | --- |
| `python data_pipeline.py binance` | Download Binance monthly 1m archives for `BINANCE_SYMBOLS` |
| `python data_pipeline.py dukascopy` | Download Dukascopy 1m daily blocks for `DUKA_INSTRUMENTS` |
| `python data_pipeline.py resample` | Clean `data/raw`, write `data/clean` and `data/out` |
| `python data_pipeline.py all` | All of the above (default when no argument is given) |

Example console output:

```
BTCUSDT: 4 833 919 -> 4 831 584 rows | removed 0 invalid, 2 335 spikes | 8 gaps >6h (weekends included)
BTCUSDT: wrote 5m, 15m, 1h, 4h, 1D, 1W, 1M, 1Y
```

### Interactive charting

The local Streamlit viewer reads the session-aligned CSVs in `data/out` and renders interactive candles
using TradingView's open-source Lightweight Charts. Install the optional charting dependency and launch it:

```bash
pip install -r requirements-charting.txt
streamlit run chart_app.py
```

Choose an available instrument and timeframe, switch between candles and a close-price line, toggle volume
and 20/50-bar moving averages, and select a date range. The chart library is loaded from jsDelivr, so the
viewer needs an internet connection when it opens. The cleaned `1m` master is read directly from Parquet
for the selected dates (defaulting to the latest week); resampled outputs cover `5m` through `1Y`. To keep
the browser responsive, each chart is limited to 100,000 bars.

## Structure-model baseline

The modeling starter turns session-aligned OHLCV bars into causal candle, volatility, confirmed-fractal,
structure-break, and multi-timeframe features. Higher-timeframe features are joined only after those bars
have closed. Available 1m and 5m patterns are summarized inside each base-timeframe bar (including 15m),
using only completed sub-bars; the 1m master is read from `data/clean/<SYMBOL>_1m.parquet`. It compares
logistic regression and a random forest using expanding-window cross-validation, reserves a chronological
holdout with a horizon-sized gap, reports classification and probability metrics, then saves a deployable
artifact.

Install the optional ML and API dependencies, then train a first model:

```bash
pip install -r requirements-ml.txt
python market_structure_model.py train BTCUSDT 15m --model-dir models/overlap_1m_5m
```

By default, the trainer includes 1m and 5m when available, plus up to three available higher timeframes. It
forecasts 24 bars ahead and labels an outcome bullish or bearish when only the corresponding 1.5-ATR
barrier is reached; no barrier or both barriers reached is neutral. These are explicit baseline assumptions,
not a finalized definition of a "primary swing" or a promise of profitable predictions. The horizon,
barrier, ATR window, and fractal confirmation widths are configurable. The holdout report is printed and
saved with the model; this command creates
`models/overlap_1m_5m/BTCUSDT_15m.joblib`, leaving any existing model artifact untouched. The final
artifact is refitted on all labeled history after the holdout evaluation.

In the recorded BTC 15m run, adding 1m/5m features did not improve classification holdout scores
(macro-F1 0.3539 versus 0.3552 for the earlier model). The detailed feature definitions, evaluation
metrics, artifact comparison, and limitations are in the
[model-pipeline session breakdown](docs/model-pipeline-session-breakdown.md).

Run the local prediction API with:

```powershell
$env:MODEL_DIR = "models\overlap_1m_5m"
uvicorn model_api:app --host 127.0.0.1 --port 8000
```

Check that the service is ready with `GET /health`, then call
`POST /predict/<SYMBOL>/<TIMEFRAME>`. The model directory defaults to `models/`, or can be selected with
the `MODEL_DIR` environment variable. The API verifies that the requested artifact matches the symbol and
timeframe, rejects unsupported timeframes or missing base bars, and refuses model entries that are not
fully closed for their timeframe.

`POST /predict/BTCUSDT/15m` accepts closed OHLCV bars as UTC ISO-8601 timestamps in a `bars` object keyed
by timeframe (including the model's base, 1m/5m, and higher-timeframe contexts). The response contains a
direction and class probabilities. Probabilities are model scores and should be calibrated and paper-tested
before interpretation as real-world odds or use in trading.

## Testing

Run the repository unit tests from the project root:

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

The suite covers data-pipeline retries and checkpoints, session-time CSV conversion, market-structure
features and labels, model loading and prediction, API routing, and chart dataset discovery/loading.

For a quicker syntax check:

```powershell
.\.venv\Scripts\python.exe -m py_compile data_pipeline.py market_structure_model.py model_api.py chart_app.py
```

## Configuration

Everything lives at the top of [data_pipeline.py](data_pipeline.py) — no config files, no environment variables.

| Constant | Purpose |
| --- | --- |
| `BINANCE_SYMBOLS` | Crypto symbols to download |
| `BINANCE_MARKET` | `"spot"` (2017+) or `"futures/um"` (2019+) |
| `BINANCE_START` | First month to request; earlier months simply 404 and are skipped |
| `DUKA_INSTRUMENTS` | Dukascopy `datafeed` id → output symbol |
| `DUKA_FROM` | First date requested from Dukascopy |
| `DUKA_START` | Per-symbol later start where the feed has no history (`SPX500` begins in 2011) |
| `DUKA_POINT` | Decimal places in each instrument's integer prices (`GBPUSD` 5, `USDJPY`/`XAUUSD`/`SPX500` 3) |
| `DUKA_DELAY` | Seconds between daily requests; the archive answers bursts with HTTP 429 |
| `DUKA_STREAK` | Consecutive unreachable days that trigger the host-down circuit breaker |
| `SESSION` | Per-symbol `(timezone, day-start hour, weekly anchor)` |
| `TIMEFRAMES` / `AGG` | Output ladder and the OHLCV aggregation mapping |

To add an instrument, extend `BINANCE_SYMBOLS` (it defaults to the crypto session) or add an entry to
`DUKA_INSTRUMENTS` (it defaults to the FX session), then re-run the relevant download and `resample`.

## Design decisions

- **Session alignment before resampling.** Bars are cut in the timezone the market actually trades in, so
  `4h` and `1D` boundaries match the platform the strategy is charted on.
- **Single source of truth.** Each timeframe is derived from 1m data, not from a coarser sibling.
- **Fail visible, not silent.** Cleaning counts are printed; gaps are reported instead of filled.
- **Raw stays raw.** Downloads are never modified in place, so any cleaning rule can be re-evaluated against
  the original files without re-downloading years of history.
- **Plain files.** Parquet for the master, CSV for the outputs — readable by pandas, DuckDB, a backtester or a
  charting tool with no adapter code.

## Documentation

- [Repository technical breakdown](docs/repository-technical-breakdown.md) — implementation, data flow,
  configuration and extension points
- [Model pipeline breakdown](docs/model-pipeline-session-breakdown.md) — feature definitions, evaluation
  details and baseline limitations
- [Dukascopy migration](docs/dukascopy-migration.md) — why the native binary archive replaced the Node
  downloader
- [Data collection investigation](docs/data-collection-investigation-2026-12-04.md) — latest collector
  checkpoints and endpoint observations
- [Pipeline troubleshooting](docs/troubleshooting-data-pipeline.md) — common download, cleanup and
  resampling failures
- [Session log](docs/session-log.md) — README and illustration build record

## Requirements

- **Python 3.11+** with `pandas`, `pyarrow`, `requests`, `numpy` (see [requirements.txt](requirements.txt))
- Network access to `data.binance.vision` and `datafeed.dukascopy.com`
- Disk: about 1 GB for the three crypto symbols including intermediates; Dukascopy history from 2003 adds several GB
