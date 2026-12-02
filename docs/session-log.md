# Build log — README and illustration pass

A point-in-time record of how the README and its diagrams in [docs/assets/](assets) were produced, so the
numbers, charts and claims can be re-verified or regenerated later.

- **Date:** 2026-12-02
- **Scope:** documentation only. No changes to [data_pipeline.py](../data_pipeline.py).
- **Deliverables:** [README.md](../README.md), six SVGs in [docs/assets/](assets), [.gitignore](../.gitignore)

---

## 1. Request

> Create a descriptive README for this repo with explaining illustrations and images.

The repository had two tracked files (`data_pipeline.py`, `requirements.txt`), a single commit, and no
documentation of any kind, so the README had to carry the full explanation.

## 2. Audit before writing

Ground truth was established from the code and the environment rather than assumed:

| Check | Command | Result that shaped the work |
| --- | --- | --- |
| Pipeline behavior | read `data_pipeline.py` | Download → clean → session-aware resample, 8 timeframes |
| File inventory | recursive listing, filtered | No tests, no docs, no notebooks, no config files |
| Dependencies | `requirements.txt` | pandas 3.1.2, pyarrow 26.0.1, numpy, requests — **no plotting library** |
| Git state | `git log`, `git ls-files` | One commit, two tracked files |
| Data present | directory walk + `read_parquet` | Only `data/raw` existed; no `clean/` or `out/` |
| Interpreter | `.venv\Scripts\python.exe --version` | Python 3.14.6, pandas/pyarrow importable, matplotlib absent |

**Consequences:**

1. No matplotlib → diagrams authored as **SVG** (crisp on GitHub, no build step, text-diffable).
2. No existing outputs → every statistic in the README had to be generated first, not guessed.
3. A user-initiated `python data_pipeline.py all` was already running, so the snapshot reflects real
   downloaded history (2017→2026) rather than whatever was on disk at the start.

## 3. Producing verified numbers

The real code path was executed by importing the module, never reimplemented:

```python
spec = importlib.util.spec_from_file_location("dp", "data_pipeline.py")
dp = importlib.util.module_from_spec(spec); spec.loader.exec_module(dp)

df = dp.load_raw("BTCUSDT")
clean = dp.clean(df, "BTCUSDT")
dp.resample_all(clean, "BTCUSDT")
```

Console output quoted verbatim in the README:

```
BTCUSDT: 4 833 919 -> 4 831 584 rows | removed 0 invalid, 2 335 spikes | 8 gaps >6h (weekends included)
BTCUSDT: wrote 5m, 15m, 1h, 4h, 1D, 1W, 1M, 1Y
```

A second pass over `data/clean` and `data/out` produced the snapshot table (rows per symbol, first/last bar,
bar count per timeframe) and the disk figures in Requirements.

On Windows there is no heredoc, so Python was piped in as a single-quoted here-string:

```powershell
@'
import pandas as pd
print(pd.__version__)
'@ | .\.venv\Scripts\python.exe -
```

## 4. Illustrations

| File | Content | Origin |
| --- | --- | --- |
| `pipeline-overview.svg` | 4-stage flow (download → clean → resample → use) plus the timeframe ladder | Hand-authored SVG |
| `data-quality.svg` | The four cleaning filters, each with a miniature visual | Generated SVG |
| `session-alignment.svg` | UTC vs 17:00-New York daily bars, weekend gap, the shift trick | Generated SVG |
| `resample-ohlcv.svg` | Five 1m bars → one 5m bar with the OHLC mapping | Generated SVG |
| `btc-daily.svg` | Real BTCUSDT daily candles, 2017→2026, log scale | Computed from `data/clean` |
| `timeframe-zoom.svg` | Same 41 days at 1D / 4h / 1h | Computed from `data/clean` |

Conventions used throughout:

- `role="img"` with `<title>` and `<desc>` on every diagram for accessibility.
- Diagram content mirrors the code — the session tuples `("UTC", 0, "W-MON")` and
  `("America/New_York", 17, "W-SUN")` and the `AGG` mapping are shown exactly as written in the pipeline.
- Charts read the cleaned frame directly; annotations such as the ATH use `d.high.idxmax()`, and all captions
  are formatted from the data (`f"{d.index.min():%Y-%m-%d}"`), so nothing goes stale silently.
- Font stacks list Windows, macOS and Linux fallbacks so substitution cannot break the layout.

The declarative SVGs are the source of truth and can be edited directly. The two data charts were rendered
once from `data/clean` (resample → map price to pixel → emit `<rect>` bodies and `<line>` wicks). If the data
is refreshed and the charts must follow, the same recipe applies: resample with the pipeline's own `AGG`
mapping, plot on a log scale, and re-emit the SVG.

## 5. Visual verification

Every diagram was rendered and inspected before being committed. The built-in browser page proved
unreliable, so headless Chrome was used as a renderer:

```powershell
& chrome --headless=new --disable-gpu --hide-scrollbars `
    --window-size=1440,880 --screenshot=out.png file:///.../docs/assets/<name>.svg
```

Defects found and fixed by eye:

| Defect | Fix |
| --- | --- |
| Log-axis label printed `0.1` as `0` | Explicit tick list `0.01 … 100000` |
| The ✕ in "Invalid OHLC rows" floated above the candle | Cross repositioned onto the body |
| "Absurd wicks" showed no trend, so the spike read as noise | Rebuilt as a rising ladder with one wick crossing the 10× median |
| Hardcoded ATH month could go stale | Derived with `f"{ath_i:%Y-%m}"` |
| Stat card repeated `2017-08-17` as both value and note | Note changed to "history starts here" |
| Diagram console line showed older row counts | Replaced with the verified counts |
| 1h candles in the zoom panel were hairline-thin | Bar width clamp raised to `max(2, min(step*0.72, 24))` |

## 6. README verification

1. Extracted every markdown link and checked each target with `Test-Path` — all six images,
   `data_pipeline.py` and `requirements.txt` resolve, and every `#anchor` matches a heading.
2. Rendered the file with `npx marked` into styled HTML and screenshotted it, confirming the hero chart,
   tables and table of contents lay out correctly.
3. A first render exposed broken image paths; re-running with the correct `docs/` structure verified all six
   `<img src>` targets exist.

## 7. Observations left unchanged

| Observation | Decision |
| --- | --- |
| `data_pipeline.py` shows as modified (a `shutil.which("npx")` Windows fix) | Pre-existing and unrelated to this task; the README's Dukascopy description already matches that behavior |
| `data/` was untracked with no `.gitignore` | Added [.gitignore](../.gitignore) covering `data/`, `__pycache__/`, virtualenvs and OS clutter |
| Dukascopy produced no files during the observed run | The README says those four symbols are produced "once the Node downloader has run" instead of claiming they exist |
| `__pycache__/` reappears whenever `data_pipeline.py` is imported | Now ignored by [.gitignore](../.gitignore) |

## 8. Files added

```
README.md                     documentation entry point
.gitignore                    excludes generated data, bytecode, virtualenvs
docs/session-log.md           this record
docs/assets/pipeline-overview.svg
docs/assets/data-quality.svg
docs/assets/resample-ohlcv.svg
docs/assets/session-alignment.svg
docs/assets/timeframe-zoom.svg
docs/assets/btc-daily.svg
```
