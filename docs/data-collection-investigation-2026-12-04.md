# Data Collection Investigation — 2026-12-04

## Summary

The Dukascopy collection run had produced raw monthly data only for XAUUSD. The local raw directory
contained 12 XAUUSD months from May 2003 through May 2004, with February 2004 missing; GBPUSD, USDJPY,
and SPX500 had no monthly files. No live historical download was started during this investigation.

## Collector changes

`data_pipeline.py` was updated to:

- Process all configured symbols month-by-month, instead of completing XAUUSD's full history first.
- Save successful day data and completion markers beneath
  `data/raw/dukascopy/<SYMBOL>/.partial/YYYY-MM/`. A retry can reuse completed days and request only
  unresolved days.
- Keep the current UTC day provisional and fetch it again after the date rolls over, so partial daily data
  is not treated as finalized.
- Reject decompressed payloads that end with a partial 24-byte record, and reject invalid or unordered
  intraday timestamps.
- Parse both numeric and HTTP-date `Retry-After` values.
- Stop the run when the shared Dukascopy host trips the consecutive-failure circuit breaker; saved
  checkpoints remain available for a later run.

The existing user edits in `data_pipeline.py` were preserved. The README and
[repository technical breakdown](repository-technical-breakdown.md) were updated to reflect the collector.

## Verification

Ran:

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\.venv\Scripts\python.exe -m py_compile data_pipeline.py tests\test_data_pipeline.py
git diff --check
```

All three focused tests passed. They cover retrying only failed days, refreshing the provisional day after
UTC date rollover, and rejecting a trailing partial record. Compilation and whitespace checks passed.

## Endpoint observations

During this session, a request to the Dukascopy website returned HTTP 200, while a request to the separate
archive endpoint used by the collector returned HTTP 429. These observations are time- and
network-specific; they do not prove that either endpoint is always available or unavailable. The 429
response did not have its `Retry-After` header recorded, so no exact cooldown duration was established.

The collector uses daily archive files such as:

```text
https://datafeed.dukascopy.com/datafeed/XAUUSD/2024/00/02/BID_candles_min_1.bi5
```

The month component is zero-based (`00` is January). Files are compressed `.bi5`, not CSV. Manual
downloads use the same archive endpoint and therefore do not bypass its throttling. A practical suggestion
was to wait 30–60 minutes before a single probe, then wait longer if it still returns 429; this is a
cautious retry interval, not a confirmed provider cooldown.

## Alternative data sources reviewed

- [HistData generic M1 downloads](https://www.histdata.com/download-free-forex-data/) list GBP/USD and
  USD/JPY from May 2000 and XAU/USD from March 2009. This provides downloadable CSVs, but not the
  earlier XAUUSD history or a confirmed equivalent for the SPX500 CFD.
- [FirstRate Data FX Majors](https://firstratedata.com/b/20/fx-majors) lists 1-minute FX data from 2010.
  Its [SPX index data](https://firstratedata.com/i/index/SPX) has 1-minute history from 2008, and its
  [GC gold futures data](https://firstratedata.com/i/futures/GC) also has 1-minute history from 2008.
  These are paid products and the index/futures instruments are not identical to Dukascopy's CFD/spot
  feeds.

## Follow-up and limits

The updated collector was not run against the full historical archive because the endpoint was returning
HTTP 429 and the requested history entails many daily requests. Once the archive accepts requests again,
resume with:

```powershell
.\.venv\Scripts\python.exe data_pipeline.py dukascopy
```

Existing monthly files are skipped unless the month is current or has a partial checkpoint directory.
Consequently, the collector can fill the observed missing month and continue other symbols, but it does not
retroactively re-download or audit completed monthly files.
