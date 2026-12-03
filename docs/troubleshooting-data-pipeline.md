# Data pipeline troubleshooting

## What happened

The reported failures came from separate stages of `data_pipeline.py`, rather
than from `requests/api.py`:

1. **Binance download interrupted:** The first traceback ends in
   `KeyboardInterrupt` while Requests is waiting for an HTTPS response. The
   script sets a 120-second timeout for each Binance request and processes
   historical monthly archives serially, so a slow request can make the
   command appear stuck. The traceback does not identify why the response was
   slow.
2. **Dukascopy requests throttled:** The second run reports consecutive
   `HTTPError`s and stops each instrument after three unreachable days. A
   separate check during troubleshooting received HTTP 429 from Dukascopy,
   consistent with the rate limit described in the script. The existing error
   message reports the exception type but not the HTTP status code.
3. **Parquet engine missing in the selected Python:** The `python` command in
   the traceback resolves to the global Python 3.14 installation, where
   `pyarrow` and `fastparquet` were not installed. Pandas therefore could not
   read existing Parquet files during resampling. The repository's `.venv`
   already has `pyarrow` installed.

## Verified recovery

Ran the resample stage with the repository virtual environment:

```powershell
.\.venv\Scripts\python.exe data_pipeline.py resample
```

It completed successfully for BTCUSDT, ETHUSDT, SOLUSDT, and XAUUSD. It skipped
GBPUSD, USDJPY, and SPX500 because no raw files for those symbols were present.
The installed `.venv` dependencies match `requirements.txt`, including
`pyarrow`.

To keep using the environment that has the project dependencies, invoke the
script with its interpreter explicitly:

```powershell
.\.venv\Scripts\python.exe data_pipeline.py resample
```

Download stages can be run separately and retried after rate limits subside:

```powershell
.\.venv\Scripts\python.exe data_pipeline.py binance
.\.venv\Scripts\python.exe data_pipeline.py dukascopy
.\.venv\Scripts\python.exe data_pipeline.py resample
```

The download stages request substantial historical data. In particular,
Dukascopy can reject requests when throttled; wait before retrying if HTTP 429
continues. Resampling can be run on whatever raw files are already available.

## Repository changes for this investigation

- No application code or dependency files were changed.
- The resample command generated or updated local data outputs; the repository
  `.gitignore` excludes `data/`.
- This troubleshooting note is the only file added for the follow-up.
- The pre-existing untracked `docs/repository-technical-breakdown.md` was left
  untouched.
