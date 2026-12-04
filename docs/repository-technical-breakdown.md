# Repository Technical Breakdown

This document describes the implementation, data flow, configuration, failure behavior, and extension
points of the Market Structure Algorithm repository. It is based on the current source and generated-data
layout in the workspace, not only on the public-facing summary in the README.

## 1. Purpose and scope

The repository converts one-minute market-data feeds into:

- A deduplicated, sorted, cleaned one-minute parquet master per symbol.
- Eight consistently resampled OHLCV timeframes:
  `5m`, `15m`, `1h`, `4h`, `1D`, `1W`, `1M`, and `1Y`.
- CSV files whose timestamps represent the opening time of each bar.
- Auditable download and cleaning behavior that preserves raw source data.

The repository is currently a data preparation pipeline, not a market-structure, indicator, backtesting,
or order-block implementation. The phrase "market-structure analysis" describes the intended consumer of
the output; no swing, pivot, BOS, CHoCH, liquidity, or order-block logic exists in the source.

The implementation is concentrated in a single script:
[data_pipeline.py](../data_pipeline.py). Dependencies are pinned in
[requirements.txt](../requirements.txt), while historical and generated data are excluded by
[.gitignore](../.gitignore).

## 2. Repository map

```text
market-structure-algo/
├── data_pipeline.py                 Entry point and complete pipeline implementation
├── requirements.txt                 Pinned runtime dependencies
├── README.md                        User-facing overview and quick start
├── .gitignore                       Excludes data, virtualenv, and bytecode
└── docs/
    ├── repository-technical-breakdown.md  This technical reference
    ├── dukascopy-migration.md       Historical Dukascopy migration record
    ├── session-log.md               Documentation-generation record
    └── assets/                      SVG diagrams
```

There are no test files, package metadata, application modules, notebooks, config files, or framework
entry points in the tracked repository. `.venv/` is present locally but is ignored and is not part of the
repository.

The runtime creates this generated layout:

```text
data/
├── raw/
│   ├── binance/<SYMBOL>/<SYMBOL>-1m-YYYY-MM.parquet
│   └── dukascopy/<SYMBOL>/<SYMBOL>-1m-YYYY-MM.parquet
├── clean/<SYMBOL>_1m.parquet
└── out/<SYMBOL>_<TIMEFRAME>.csv
```

The `raw` area is source material. It is not edited by cleaning or resampling. Cleaning creates a separate
master under `clean`, and resampling creates derived files under `out`.

## 3. Entry point and command dispatch

[data_pipeline.py](../data_pipeline.py) is executed directly, as documented in the module docstring.
The command is read from `sys.argv[1]`; if it is omitted, the command is `"all"`.

| Command | Function | Data effect |
| --- | --- | --- |
| `binance` | `download_binance()` | Downloads Binance monthly archives |
| `dukascopy` | `download_dukascopy()` | Downloads Dukascopy daily `.bi5` blocks |
| `resample` | `run_resample()` | Loads raw files, cleans, writes clean masters, then resamples |
| `all` | Runs the three stages in order | Download, clean, and resample |

Dispatch is sequential: the `all` command first downloads Binance, then Dukascopy, and finally resamples
all symbols configured in `SESSION`. There is no daemon mode, scheduling, database, queue, or API server.

## 4. Configuration model

There is no external configuration system. Nearly all options are module constants near the top of
`data_pipeline.py`.

### Binance

| Constant | Current value | Meaning |
| --- | --- | --- |
| `BINANCE_SYMBOLS` | `BTCUSDT`, `ETHUSDT`, `SOLUSDT` | Symbols downloaded and processed |
| `BINANCE_MARKET` | `spot` | URL market family; can conceptually be `futures/um` |
| `BINANCE_START` | `2017-08-01` | First requested month |

Binance downloads are expected under:

```text
https://data.binance.vision/data/<MARKET>/monthly/klines/<SYMBOL>/1m/
<SYMBOL>-1m-YYYY-MM.zip
```

### Dukascopy

| Constant | Current value | Meaning |
| --- | --- | --- |
| `DUKA_INSTRUMENTS` | Four feed-to-output mappings | Binary archive feed IDs and symbol names |
| `DUKA_FROM` | `2003-05-01` | Default earliest possible download date |
| `DUKA_START` | `SPX500: 2011-09-01` | Symbol-specific later start |
| `DUKA_POINT` | Per-symbol integer decimal scale | Divisor used to decode integer prices |
| `DUKA_DELAY` | `1.5` seconds | Requested pacing between daily requests |
| `DUKA_STREAK` | `3` | Consecutive failures that trigger the host-down circuit breaker |

The current feed map is:

| Dukascopy feed ID | Output symbol | Decimal scale |
| --- | --- | --- |
| `XAUUSD` | `XAUUSD` | `10^3` |
| `GBPUSD` | `GBPUSD` | `10^5` |
| `USDJPY` | `USDJPY` | `10^3` |
| `USA500IDXUSD` | `SPX500` | `10^3` |

### Sessions and timeframes

`SESSION` is built from the symbol lists:

```python
CRYPTO = ("UTC", 0, "W-MON")
FX = ("America/New_York", 17, "W-SUN")
```

Crypto symbols use UTC midnight and a Monday weekly anchor. Dukascopy symbols use New York 17:00 session
boundaries and a Sunday weekly anchor.

`TIMEFRAMES` maps output names to pandas resampling rules:

| Output name | pandas rule | Special behavior |
| --- | --- | --- |
| `5m` | `5min` | Fixed interval |
| `15m` | `15min` | Fixed interval |
| `1h` | `1h` | Fixed interval |
| `4h` | `4h` | Fixed interval |
| `1D` | `1D` | Session-aligned by shifting wall-clock time |
| `1W` | `W-SUN` for FX or `W-MON` for crypto | Uses the per-session weekly anchor |
| `1M` | `MS` | Month-start bins |
| `1Y` | `YS` | Year-start bins |

`AGG` defines every OHLCV transformation:

```text
open   = first bar's open
high   = maximum high
low    = minimum low
close  = last bar's close
volume = sum of volumes
```

## 5. Canonical data model

Both download formats are normalized into pandas DataFrames with:

- A timezone-aware pandas `DatetimeIndex`.
- Columns: `open`, `high`, `low`, `close`, `volume`.
- All OHLC and volume values converted to floating point where necessary.
- One row per minute in the source's UTC coordinate system.

The canonical column order in Binance and Dukascopy frames is conceptually the same; only the parser,
timestamp source, and raw storage layout differ.

All downstream code should treat the index as the timestamp and the five named columns as the OHLCV record.

## 6. Binance download flow

`download_binance()` iterates each configured symbol and month from `BINANCE_START` through the current
month.

The function:

1. Creates `data/raw/binance/<SYMBOL>`.
2. Builds the monthly ZIP URL.
3. Skips the download if a destination parquet exists, except for the current month.
4. Issues an HTTP GET with a 120-second timeout.
5. Parses HTTP 200, 404, and other-status responses differently.
6. Writes downloaded data directly to `<SYMBOL>-1m-YYYY-MM.parquet`.

### Binance parsing

`_binance_read()` opens the first file in the returned ZIP and reads six unnamed columns:

```text
t, open, high, low, close, volume
```

The timestamp column is interpreted dynamically:

- Values above `1e14` are microseconds.
- Values at or below `1e14` are milliseconds.

This matters because Binance spot klines switched timestamp precision in 2025. The detector uses the first
timestamp rather than assuming a permanent unit.

The timestamp is converted to a UTC-aware pandas index, the original `t` column is removed, and all OHLCV
values are cast to `float`.

### Binance failure and retry behavior

- HTTP `404` means the symbol was not listed yet or the archive month is not available; it is skipped.
- Any status other than `200` or `404` prints `FAIL` but does not abort the overall loop.
- An existing completed month is skipped.
- The current month is always re-requested because Binance's monthly archive may not yet exist or may still
  be incomplete.
- A failed download never creates the destination from a partial response.

The downloader does not write a temporary `.tmp` file for Binance monthly data. A 200 response is fully
loaded into memory and parsed before `to_parquet()` writes the destination.

## 7. Dukascopy download flow

`download_dukascopy()` uses a `requests.Session` and iterates month-first, visiting each configured symbol
before moving to the next month. This prevents the first symbol from consuming the whole run before the
remaining symbols begin.

For each instrument, it chooses the later of:

```text
DUKA_FROM
DUKA_START[symbol], if present
```

It then requests nonsaturday days in that month, stopping at the current UTC day for the current month.
Saturdays are skipped without requests because the feed is not expected to produce trading records. The
current UTC day is provisional and is fetched again until it becomes a completed day.

### `.bi5` record format

Each UTC-day file is LZMA-compressed. After decompression, the payload consists of 24-byte records:

| Offset | NumPy dtype | Meaning |
| --- | --- | --- |
| 0 | `>u4` | Seconds after UTC midnight |
| 4 | `>i4` | Open scaled integer |
| 8 | `>i4` | Close scaled integer |
| 12 | `>i4` | Low scaled integer |
| 16 | `>i4` | High scaled integer |
| 20 | `>f4` | Volume |

The function `DUKA_REC` defines this exact packed, big-endian format. Prices are divided by
`10 ** DUKA_POINT[symbol]`. For example, a GBPUSD value of `110366` with scale 5 becomes `1.10366`.

The minute timestamp is calculated as:

```text
UTC midnight on the requested day + seconds-after-midnight
```

### Zero-volume padding

Dukascopy may include flat bars during closed periods. The parser removes every row with `volume <= 0`.
This does not invent a return or fill a gap; it simply treats padding as non-trading data and discards it.

### Dukascopy transport behavior

`_duka_day()` performs up to three attempts:

- HTTP `404` returns no data.
- HTTP `429` becomes `requests.HTTPError`.
- Other HTTP failures call `raise_for_status()`.
- `Retry-After`, when present, is honored as a wait floor.
- Backoff uses `2 ** attempt * 2` seconds.
- Every attempt ends with `DUKA_DELAY` sleeping outside the parsing path.
- A timeout is 60 seconds.

`lzma.decompress()` is used directly. A decompressed payload that is not a whole multiple of 24 bytes is
rejected as a failed day rather than silently trimmed. Empty payloads and payloads containing no records
return no data. Record timestamps must be within the UTC day and strictly increasing.

### Monthly atomicity and host-down detection

`_duka_month()` returns bars and a failed-day list. Successful completed days are checkpointed under
`data/raw/dukascopy/<SYMBOL>/.partial/YYYY-MM/`: nonempty days use a Parquet file and every successful day
gets a `.done` marker (including 404/no-data days). A failed month therefore retries only days without a
completion marker. The current day is stored provisionally and requested again on the next run; when it is
no longer current, it is fetched again and promoted to a completed checkpoint.

A month is written only when `failed` is empty:

1. The month DataFrame is written through a temporary file.
2. `dest.replace(tmp)` performs the final rename.
3. If a day was unreachable, the destination is not updated and the successful-day checkpoints are kept.
4. After a successful write, completed checkpoints are removed; the current-day provisional checkpoint is
   retained until that day is finalized.

Three consecutive request, decompression, or payload-validation errors raise `FeedDown`. Since all symbols
share the same archive host, `download_dukascopy()` stops the run on `FeedDown`; a later run resumes from the
saved day checkpoints.

This classifies an outage differently from an ordinary missing holiday:

- `404` / no payload means no data for that day.
- A request exception, LZMA error, or malformed record payload means the day was not successfully obtained.
- `FeedDown` means the host appears unavailable, not simply that one calendar day is missing.

## 8. Raw loading

`load_raw(symbol)` searches both:

```text
data/raw/binance/<SYMBOL>/*.parquet
data/raw/dukascopy/<SYMBOL>/*.parquet
```

Files are sorted by path, read with `pd.read_parquet()`, and concatenated. This design allows both sources
to coexist in the clean master. It also means each source contributes to the same symbol namespace only
when its output symbol matches `SESSION`.

If no files exist, `load_raw()` returns an empty DataFrame. `run_resample()` prints a skip message and
continues to the next configured symbol.

## 9. Cleaning pipeline

`clean()` receives the concatenated raw frame and applies filters in this exact order:

### A. Deduplicate and sort

```python
df[~df.index.duplicated(keep="last")].sort_index()
```

The last record wins if multiple source files contain the same timestamp. The index is then sorted.
Duplicate removal happens before structural checks and rolling calculations.

### B. Invalid OHLC

A row is dropped if:

- `high < max(open, close, low)`; or
- `low > min(open, close, high)`; or
- any of `open`, `high`, `low`, or `close` is non-positive.

The expression also treats a bar with inconsistent OHLC relations as invalid. It is not intended to repair
bad data; it removes the entire row.

The low and high can never be outside the open/close in a structurally valid bar.

### C. Absurd-wick filter

For each remaining bar:

```text
range = high - low
rolling median range = median of trailing 60 bars
                      minimum 20 observations
spike = (range > 10 * rolling median)
        AND (range / close > 1%)
```

The filter catches a combination of unusually large range and unusually large relative move. A volatile bar
is not automatically removed if it does not exceed both thresholds.

The rolling median uses the bar currently under evaluation as part of the window, but it only becomes
eligible when at least 20 observations exist. There is no separate prefilled lookback or warmup label.

### D. Gap reporting

The cleaning stage computes timestamp differences from the cleaned, sorted index. If a difference exceeds
six hours, it prints a gap count.

It does not fill, interpolate, or synthesize missing rows. Weekend gaps and feed outages therefore remain
visible rather than turning into invented candles.

### Cleaning audit output

The console reports:

- The number of input rows.
- The number of remaining rows.
- Invalid-row count.
- Spike count.
- Number of gaps longer than six hours.

This print is the audit trail. The only persisted cleaning artifact is the cleaned 1-minute parquet master.
Per-row reasons are not written to an audit table or CSV.

## 10. Clean master

After cleaning, `run_resample()` writes:

```text
data/clean/<SYMBOL>_1m.parquet
```

The cleaned master is also timezone-aware according to the raw feed: Binance timestamps are UTC and
Dukascopy timestamps are UTC. Pandas stores the timezone metadata separately from the numeric OHLCV
values.

This is the only input to all derived timeframe resampling.

## 11. Session-aligned resampling

`resample_all()` converts the cleaned UTC frame to the symbol's session timezone:

```python
local = df.tz_convert(tz).tz_localize(None)
```

It then removes the session's start hour:

```python
local.index = local.index - pd.Timedelta(hours=hour)
```

This is the key mechanism behind session alignment:

1. Convert UTC timestamps to session wall-clock time.
2. Remove the timezone.
3. Shift the session-opening hour to the zero hour of a virtual day.
4. Resample in that shifted naive coordinate system.
5. Add the opening hour back to output labels.

### Why this matters

For FX, a trading day and week begin at 17:00 New York rather than 00:00. The code therefore:

- Converts a 17:00 New York timestamp to shifted 00:00.
- Groups by ordinary 1-day, 4-hour, week, month, or year bins.
- Moves shifted labels back to 17:00 New York.

For crypto, the hour shift is zero, so UTC calendar boundaries are used naturally.

Time-zone conversion occurs before the fixed-hour arithmetic. The implementation relies on pandas timezone
rules for DST-aware wall-clock conversion rather than hardcoding UTC offsets.

The output labels are left-side bar-open labels because all resampling calls use:

```text
closed="left"
label="left"
```

For fixed periods, `closed="left"` and `label="left"` preserve the convention that a five-minute bin
beginning at 09:30 includes `[09:30, 09:35)`. For sessions and weeks, the same left-label convention is
used after the session shift.

### Per-timeframe independent derivation

Each timeframe is derived directly from `local`, which itself is derived from the cleaned 1-minute master.
There is no call such as `5m -> 15m -> 1h`.

This prevents chained rounding or extrema drift: a 1-hour bar and a 4-hour or daily bar are both generated
from the same underlying 1-minute bars.

## 12. Output contract

Each resampled frame is written to:

```text
data/out/<SYMBOL>_<TIMEFRAME>.csv
```

For a crypto symbol:

```text
time_UTC,open,high,low,close,volume
2017-08-17,4261.48,4485.39,4200.74,4285.08,772.830357
```

For an FX/session symbol:

```text
time_America/New_York,open,high,low,close,volume
```

The timestamp column name is derived from the session timezone and the index is set to:

```text
time_<timezone>
```

It is therefore a named CSV column, not necessarily a column carrying timezone-aware pandas objects.
The values are session-local wall-clock timestamps, and the index name records the timezone convention.

Before CSV export, bins with no `open` value are dropped. This prevents wholly empty bins from appearing
as OHLC rows with `NaN`.

## 13. Complete end-to-end data flow

```text
Binance ZIP or Dukascopy .bi5
        |
        v
Format-specific parser
        |
        v
Raw UTC-aware minute DataFrame
        |
        v
data/raw/<source>/<SYMBOL>/<SYMBOL>-1m-YYYY-MM.parquet
        |
        v
load_raw(): concatenate every source for symbol
        |
        v
clean(): deduplicate -> structural filter -> wick filter -> gap report
        |
        v
data/clean/<SYMBOL>_1m.parquet
        |
        v
tz_convert() -> naive wall-clock -> subtract session open
        |
        v
Eight independent pandas resample passes
        |
        v
add session open -> name index -> write CSV
        |
        v
data/out/<SYMBOL>_<TF>.csv
```

The raw and clean formats are one-minute data. The CSV outputs are one file per symbol/timeframe pair.

## 14. Current workspace data state

The generated-data directories currently contain:

- 111 Binance monthly parquet files for `BTCUSDT`.
- 111 for `ETHUSDT`.
- 75 for `SOLUSDT`.
- 12 XAUUSD Dukascopy monthly parquet files.
- No generated raw monthly files for GBPUSD, USDJPY, or SPX500.
- The XAUUSD raw files span May 2003 through May 2004, with February 2004 absent.

Clean masters exist for BTCUSDT, ETHUSDT, SOLUSDT, and XAUUSD. CSV outputs exist for the same four symbols,
for all eight timeframe names.

Representative file sizes:

| Artifact | Disk size |
| --- | --- |
| BTCUSDT clean master | about 161 MB |
| ETHUSDT clean master | about 130 MB |
| SOLUSDT clean master | about 70 MB |
| XAUUSD clean master | about 4.1 MB |

These numbers describe the current workspace snapshot. They are not committed to Git, because `data/` is
ignored.

The README contains a verified historical Binance row snapshot, but that snapshot should be re-run with
the current pipeline if the source data or cleaning rules are updated.

## 15. Operational characteristics

### Idempotency

- Binance completed months are skipped unless they are the current month.
- Dukascopy completed monthly parquet files are skipped unless the month is current or has a partial
  checkpoint directory to resume.
- Cleaning and resampling can be repeated because they overwrite their clean master and CSV destinations.
- There is no database migration or append-state tracking.

### Atomicity

- Dukascopy monthly downloads are atomic through a `.tmp` file and `replace`; successful historical days
  are separately checkpointed while a month is incomplete.
- Binance and generated clean/output files do not use temporary names.
- A Binance 200 response is parsed before writing, but a direct parquet write could leave a partial file
  if process I/O fails.

### Memory and disk

All raw monthly files for a symbol are loaded and concatenated during `load_raw()`. Cleaning and
resampling operate on that whole 1-minute DataFrame in memory. Large histories can require substantial RAM,
especially for crypto's millions of rows and the 5-minute CSV output.

Pandas and pyarrow handle the parquet I/O; NumPy is used for Dukascopy binary parsing and structured dtype
views.

### Network behavior

- Binance requests have no explicit retry loop.
- Dukascopy requests pace each day and retry failures, honor `Retry-After`, and stop on a host-down circuit
  breaker. A 429 response means the archive is throttling; another client will use the same endpoint.
- The current month is an intentionally unstable state for Binance and is refetched repeatedly.
- Dukascopy 404 is a normal no-data result, while connection, timeout, status, or decompression failures are
  tracked for monthly completeness.

## 16. Limitations and risks

These are implementation observations, not necessarily defects demanded to be solved:

1. **Limited automated tests.** Focused Dukascopy tests cover day checkpoint retries, provisional current-day
   refresh, and truncated-record rejection; there is not a full regression suite for cleaning, DST, or
   resampling.
2. **No Parquet schema validation.** Column names and dtypes are assumed after reading existing Parquet
   files; malformed files could raise downstream exceptions.
3. **No Binance HTTP retry loop.** A transient non-404 status is reported but the month may remain absent.
4. **Existing Dukascopy month files are not audited retroactively.** Missing month files and partial
   checkpoint directories resume, but files already present are skipped unless their month is current.
5. **The Dukascopy streak resets after any successful day.** A host that intermittently fails one day at a
   time can take much longer to reach the circuit breaker.
6. **Cleaning counts do not expose per-row reasons.** Console totals make the operation auditable in
   aggregate but not row-by-row.
7. **Duplicate timestamps keep the last raw row.** If source precedence changes, this rule silently favors
   the concatenation order and row position.
8. **The 60-bar rolling median is trailing.** It may be contaminated by the first abnormal row in a short
   data cluster.
9. **Monthly and yearly resampling depend on pandas calendar semantics.** Left calendar labels are retained
   after session-hour shifting.
10. **Session DST behavior relies on pandas timezone conversion.** The fixed-hour arithmetic is only valid
    in wall-clock terms as implemented and should be tested around DST transitions.
11. **The pipeline is not a backtesting engine.** It provides data preparation and does not place trades or
    calculate signals.
12. **The generated assets are not perfectly current.** The overview SVG still contains an old
    `npx dukascopy-node → 1m CSV` label, while the current implementation downloads `.bi5` directly through
    HTTPS. The migration and README records document this source change.

## 17. Adding a symbol

### Binance symbol

1. Add the symbol to `BINANCE_SYMBOLS`.
2. Confirm it belongs in the crypto session.
3. Run `python data_pipeline.py binance`.
4. Run `python data_pipeline.py resample`.

The symbol will be added to `SESSION` automatically through the session dictionary comprehension.

### Dukascopy symbol

1. Add `DUKASCOPY_FEED_ID -> OUTPUT_SYMBOL` to `DUKA_INSTRUMENTS`.
2. Add `DUKA_POINT[OUTPUT_SYMBOL]` if its price uses a different scale.
3. Add `DUKA_START[OUTPUT_SYMBOL]` if the feed has no usable history before the default date.
4. Confirm whether it should use the FX session or a custom session.
5. Add or update the session entry in `SESSION`.
6. Run `python data_pipeline.py dukascopy`, then `python data_pipeline.py resample`.

No separate output-column or OHLC aggregation code is needed when following the existing canonical schema.

## 18. Dependencies

The pinned direct and transitive packages are:

| Package | Role |
| --- | --- |
| `pandas` | Frames, timezone conversion, rolling filters, resampling, CSV/parquet I/O |
| `pyarrow` | Parquet engine |
| `numpy` | Binary record dtype and numerical arrays |
| `requests` | HTTP downloads |
| `python-dateutil` | Date and timedelta support |
| `tzdata` | IANA timezone database |
| `certifi` / `charset-normalizer` / `idna` / `urllib3` | Requests/HTTPS support |

The requirements do not include a plotting library or test framework. SVG assets were authored as static
artifacts rather than generated at runtime.

## 19. Reproducing the pipeline

On Windows:

```powershell
python -m venv .venv
.\.venv\Scripts\activate
python -m pip install -r requirements.txt

python data_pipeline.py binance
python data_pipeline.py dukascopy
python data_pipeline.py resample
```

For a complete run:

```powershell
python data_pipeline.py all
```

Before interpreting Dukascopy output, allow the downloader to run long enough to populate complete months.
Partial monthly failures deliberately leave the destination untouched and preserve successful day
checkpoints for the next run. Do not repeatedly retry while the archive returns 429.

## 20. Verification checklist

Useful checks after changing a parser or cleaning rule:

- Verify every raw DataFrame index is timezone-aware UTC.
- Verify `open`, `high`, `low`, `close`, and `volume` are present and numeric.
- Verify duplicate timestamps are absent after cleaning.
- Verify no invalid OHLC remains.
- Verify every output timestamp is a left bin open.
- Verify one-minute inputs produce 5-minute, 15-minute, hourly, and daily bars directly.
- Verify 4-hour and 1-day FX boundaries at 17:00 New York.
- Verify Sunday 17:00 weekly boundaries for FX and Monday midnight boundaries for crypto.
- Verify DST transition weeks by comparing UTC instants and local labels.
- Verify volume is summed, not averaged or replaced.
- Verify first/last open and close semantics across bin boundaries.
- Verify a rerun does not change existing clean or output row counts unexpectedly.
- Run the focused suite with `python -m unittest discover -s tests -v`.

## 21. Related repository records

- [README.md](../README.md): condensed usage and design summary.
- [Dukascopy migration](dukascopy-migration.md): why the original Node/downloader approach was replaced
  by direct HTTPS and `.bi5` parsing.
- [Session log](session-log.md): how the README and SVG assets were generated and verified.
- [Data collection investigation](data-collection-investigation-2026-12-04.md): this session's collection
  fixes, endpoint checks, alternatives, and verification.
