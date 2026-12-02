# Build log — Dukascopy source migration

A point-in-time record of how the Dukascopy download stage was rebuilt after its upstream API started
refusing requests, so the failure modes and the numbers below can be re-checked later.

- **Date:** 2026-12-02
- **Scope:** code + docs. [data_pipeline.py](../data_pipeline.py) and [README.md](../README.md) changed.
- **Symptom:** `python data_pipeline.py all` exited with `FileNotFoundError: [WinError 2]`

Companion to [session-log.md](session-log.md), which covers the README and illustration pass.

---

## 1. Request

> The `python data_pipeline.py all` command I just ran on my terminal ended with an error

followed by, after the first fix:

> dukascopy.com/swiss/english/marketwatch/historical/ — There's no trading data found available here.
> It just redirects to the home page.

## 2. Diagnosing the crash

The traceback pointed at `download_dukascopy`:

```
FileNotFoundError: [WinError 2] The system cannot find the file specified
  File "...\data_pipeline.py", line 100, in download_dukascopy
    subprocess.run(cmd, check=False)
```

| Step | Command | Finding |
| --- | --- | --- |
| Isolate the stage | `python data_pipeline.py resample` | Succeeded for all three crypto symbols — clean/resample were innocent |
| Check the environment | `node --version`, `npx --version` | Node 24.17.0 present |
| Test the tool directly | `npx --yes dukascopy-node -i xauusd -from 2024-01-01 -to 2024-01-03 …` | Ran, then **HTTP 403** from `jetta.dukascopy.com` |
| Reproduce | `python data_pipeline.py all` | `FileNotFoundError` before any download started |
| Inventory | `data/raw`, `data/out` | Raw held BTC/ETH/SOL; `out/` held only BTC — the run died before resampling ETH/SOL |

**Root cause:** `subprocess.run(["npx", …])` cannot work on Windows. The launcher is `npx.cmd`, and
`CreateProcess` does not apply `PATHEXT`, so a bare `"npx"` is never found. `check=False` is irrelevant —
the failure happens before a process exists.

**Fix:** resolve the executable with `shutil.which("npx")`, guard for `None`, and report a non-zero exit
code instead of swallowing it. Verified: the logged command became
`C:\Program Files\nodejs\npx.CMD …` and failures printed `FAIL XAUUSD: dukascopy-node exited with code
3221226505` rather than killing the run.

That fixed the crash but exposed the real problem: the downloader's upstream API was dead.

## 3. Finding a live source

`dukascopy-node` queries a JSON API. Dukascopy's original binary archive is a separate host and was still
serving data:

| Endpoint | Used by | Result |
| --- | --- | --- |
| `jetta.dukascopy.com/v1/candles/minute/…` | `dukascopy-node` | **403**, WAF token recovery not applicable |
| `datafeed.dukascopy.com/datafeed/<SYM>/<Y>/<M-1>/<D>/BID_candles_min_1.bi5` | original archive | **200**, `Content-Length: 15221` |

The month in the URL is **zero-based** (`2024/00/02` is 2 January 2024). The HTML export page being dead
is unrelated to the archive being reachable.

## 4. Reverse-engineering the `.bi5` format

| Step | Result |
| --- | --- |
| `curl -v` on one file | `application/octet-stream`, 15 221 bytes |
| `lzma.decompress` | 34 560 bytes → `34560 / 24 = 1440` records per day |
| `struct.unpack(">Iiiiif")` | `(seconds into day, open, close, low, high, volume)` |

Field order is **O, C, L, H** — deliberately not alphabetical — and prices are scaled integers. The order
was confirmed by checking OHLC consistency, and the scale per instrument by decoding four feeds:

| Symbol | Raw | Scale | Decoded |
| --- | --- | --- | --- |
| `XAUUSD` | 2063625 | 1e-3 | 2063.625 |
| `GBPUSD` | 110366 | 1e-5 | 1.10366 |
| `USDJPY` | 141110 | 1e-3 | 141.110 |
| `SPX500` | 4774361 | 1e-3 | 4774.361 |

Two properties of the feed shaped the design beyond parsing:

1. **Zero-volume padding.** Closed periods are filled with flat bars; `SPX500` on 2024-01-02 had 201 of
   them. They are not trades and are dropped.
2. **Aggressive throttling.** A burst of probes returned **HTTP 429**, and longer ones caused connection
   timeouts. Requests must be serialised and paced.

## 5. Implementation

The Node shell-out was removed entirely. New pieces in [data_pipeline.py](../data_pipeline.py):

| Piece | Purpose |
| --- | --- |
| `DUKA_URL` | Archive URL template |
| `DUKA_REC` | `numpy` structured dtype for the 24-byte big-endian record |
| `DUKA_POINT` | Per-instrument decimal scale |
| `DUKA_DELAY` | Pacing between daily requests |
| `DUKA_START` | Per-symbol later start (`SPX500` has no history before 2011) |
| `DUKA_STREAK` | Consecutive failures before the host is declared down |
| `FeedDown` | Distinguishes "host unreachable" from "this day has no data" |
| `_duka_day` | Fetch one UTC day; 404 → no data, 429 → honour `Retry-After`, retry with backoff |
| `_duka_month` | Loop days, skip Saturday, return `(bars, failed_days)` |
| `download_dukascopy` | Monthly parquet blocks written via `.tmp` + `replace` |
| `load_raw` | Simplified to read `*.parquet` from both `raw/binance` and `raw/dukascopy` |

Behavioural rules:

- Index = UTC midnight of the file's day + the record's second offset.
- A `404` is "holiday / no data", **not** a failure.
- Saturday is skipped outright — nothing trades.
- Output is monthly parquet, so `raw/dukascopy` now mirrors the Binance layout instead of a single CSV.

## 6. Defects found in the first version, and fixed

The initial rewrite worked on a happy-path month but was wrong in six ways. Each was found by testing the
failure paths rather than the success path.

| Defect | Evidence | Fix |
| --- | --- | --- |
| **Silent holes.** A day that failed after retries was dropped, then the month written and never retried. | Jan 1 2024 dropped, month still printed `ok`. | Month written **only if every day succeeded**; otherwise `FAIL <SYM> <month>, N days unreachable: …` and nothing is stored. |
| **Outage grind.** A dead host cost ~35 s × ~26 days per month, × ~280 months. | Simulated total outage took 105 s for one month. | Circuit breaker: 3 consecutive failures raise `FeedDown` → `STOP <SYM>: … Re-run later to continue from <month>`, then move to the next symbol. Verified at 18 s. |
| **Timeout too tight.** The host stalls for 16–21 s intermittently, so a 20 s limit failed healthy days. | `curl`: Jan 1 = 200 in 16.2 s; Jan 2/3/8 = `000` at 21 s. | Raised to 60 s, 3 attempts, `2**n * 2` s backoff. |
| **`Retry-After` printed but ignored.** | Self-review of the patch. | `429` re-raised; sleep `max(Retry-After, backoff)`. |
| **Malformed payload could crash.** Empty, corrupt or truncated bodies raised outside the retry handling. | Targeted tests. | Empty → no bars; truncated → trailing partial record trimmed; garbage → `LZMAError` counted as a failed day. |
| **Pointless requests.** `SPX500` returns 404 back to 2003. | Decoded `USA500IDXUSD` for 2003. | `DUKA_START = {"SPX500": "2011-09-01"}`. |

## 7. Verification

Correctness against known history:

| Check | Result |
| --- | --- |
| `XAUUSD` June 2003 | 9 751 bars, $341.85–368.30 — correct for gold then |
| `GBPUSD` Jan 2024 | 31 698 bars, 1.25964–1.27841 — correct |
| `XAUUSD` Jan 2024 | 30 208 bars, 2 001.995–2 078.735 — correct |
| Weekdays present | Mon–Fri + Sun, no Saturday |
| `1D` boundary | 17:00 `America/New_York` on every bar |
| `4h` boundaries | 01:00 / 05:00 / 09:00 / 13:00 / 17:00 / 21:00 NY |
| `1W` boundary | Sunday 17:00 NY |
| Index name | `time_America/New_York`, unchanged |

Failure paths, using injected `requests.Session` objects:

| Scenario | Expected | Observed |
| --- | --- | --- |
| Total outage | `FeedDown` fast, nothing written | 18 s, `FeedDown` |
| One permanently dead day | counted, others kept, month refused | 26 bars, `failed=['2024-01-09']` |
| One transient failure | retry succeeds, no failure reported | 27 bars, `failed=[]` |
| All-404 month | no data, not a failure | bars=0, `failed=[]` |
| Empty / garbage / truncated body | no crash | handled |

End to end:

```
python data_pipeline.py all      # exit 0, no traceback
python data_pipeline.py resample # identical row counts to the original run
python -m py_compile data_pipeline.py
```

Currency of the crypto numbers was preserved: `BTCUSDT: 4833919 -> 4831584 rows | removed 0 invalid, 2335
spikes | 8 gaps >6h` matched the pre-existing console output exactly.

## 8. Documentation updated

[README.md](../README.md) was brought in line with the code:

- Transport column: `npx dukascopy-node` → HTTPS.
- Download notes: `.bi5` record layout, zero-volume padding, 429/backoff, atomic months.
- Layout path `<SYM>_1m.csv` → `<SYM>-1m-YYYY-MM.parquet`.
- Quick start, commands table, config table (`DUKA_POINT`, `DUKA_DELAY`, `DUKA_START`).
- Requirements: **Node.js removed**.

## 9. Current state

The archive throttles hard enough that testing got the machine temporarily refused, so Dukascopy history
is partial (`XAUUSD` 2003-06 and 2003-07 landed). This is the throttle path working, not a bug. Re-running
resumes, because completed months are skipped:

```powershell
python data_pipeline.py dukascopy   # or: all
```

At `DUKA_DELAY = 0.5` s per day, 2003 → present is roughly 8 500 requests per symbol.

## 10. Left unchanged

The Binance downloader, `clean()`, `resample_all()`, `SESSION` / `TIMEFRAMES` / `AGG`, and every output CSV
format. The goal was a working Dukascopy stage with no change to existing behaviour, so all regression
checks above compare against the previous run's numbers.
