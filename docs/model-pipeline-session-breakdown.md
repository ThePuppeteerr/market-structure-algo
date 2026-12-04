# Market-Structure Model Pipeline: Session Breakdown

## Summary

This session added and exercised a supervised-learning pipeline on top of the repository's cleaned,
session-aligned OHLCV data. The 15-minute model uses candle/structure features, completed higher-timeframe
context, and (in the newer artifact) 1-minute and 5-minute patterns aggregated into each 15-minute bar.
It compares two classifiers, evaluates them with chronological validation, saves a model artifact, and
serves predictions through FastAPI.

The target and swing definitions remain a baseline approximation. The model is not a validated trading
system, and the added 1m/5m inputs did not improve the classification holdout scores.

## Files and outputs

| Resource | Purpose |
| --- | --- |
| [`market_structure_model.py`](../market_structure_model.py) | Data loading, validation, feature engineering, labels, model selection, evaluation, and training CLI |
| [`model_api.py`](../model_api.py) | FastAPI health and inference endpoints; supports selecting the model directory with `MODEL_DIR` |
| [`requirements-ml.txt`](../requirements-ml.txt) | Optional scikit-learn, joblib, FastAPI, and Uvicorn dependencies |
| [`tests/test_market_structure_model.py`](../tests/test_market_structure_model.py) | Focused tests for labels, time alignment, overlap aggregation, persistence, and inference |
| `models/BTCUSDT_15m.joblib` | Earlier 15m baseline, using higher-timeframe context but not 1m/5m overlap |
| `models/overlap_1m_5m/BTCUSDT_15m.joblib` | New 15m artifact using 1m/5m overlap and higher-timeframe context |

Model files are ignored by Git via `.gitignore`; they are local training outputs, not source-controlled
dependencies.

## Input data and normalization

The training pipeline consumes the OHLCV outputs already produced by the data pipeline:

- Base and resampled bars come from `data/out/<SYMBOL>_<TIMEFRAME>.csv`.
- The 1-minute master comes from `data/clean/<SYMBOL>_1m.parquet`.

CSV timestamps may be UTC or session-local (`time_<timezone>`). They are converted to UTC before features
are calculated. Parquet inputs use their datetime index. Bars are sorted and deduplicated; non-finite or
missing OHLCV values are removed, while impossible OHLC relationships, non-positive prices, or negative
volume raise an error rather than being silently accepted.

Training and API inference exclude bars that have not fully closed. The feature builders use completed
values only; future prices are used solely to construct training labels.

## Feature engineering

### Base-timeframe features

The base frame (15m in the trained examples) includes:

- Log returns over 1, 3, 12, and 48 bars.
- ATR as a fraction of price, 24-bar realized volatility, and candle range/body/wicks normalized by ATR.
- A 12/48 EMA gap and a 48-bar volume z-score.
- Confirmed fractal swing-high/low distances, close-based breaks of the prior confirmed levels, and a
  carried-forward structure-bias state.

Fractals use configurable left/right confirmation widths. A candidate pivot is exposed only after the
right-side bars needed to confirm it have closed, avoiding the common error of treating a future-confirmed
pivot as if it were known at the pivot candle.

### Higher-timeframe context

By default, the trainer includes up to three available timeframes above the base timeframe. For the BTC
15m run these were 1h, 4h, and 1D. Each higher-timeframe feature row becomes available only at that bar's
close and is joined to a base decision timestamp with a backward as-of join. An unfinished 1h, 4h, or 1D
bar is therefore not exposed early.

### 1m/5m overlap features

When available, 1m and 5m bars are summarized inside each parent bar rather than forward-filled as a
single lower-timeframe snapshot. For every lower bar, the pipeline computes causal returns, range/body
fractions, candle direction, volume z-score, confirmed swing distances, structure breaks, and structure
bias. It assigns a lower bar to a parent interval only when the lower bar closes by the parent bar's close.

The resulting overlap features include:

- Return sum, standard deviation, maximum, and minimum within the parent interval.
- Mean/max sub-bar range and summed body, scaled by the parent ATR.
- Up-candle fraction and mean lower-timeframe volume z-score.
- Counts of confirmed lower-timeframe break-up and break-down events.
- The last confirmed lower-timeframe bias and swing distances, normalized by parent ATR.
- Coverage: the observed complete sub-bars divided by the expected number for that interval.

This preserves 1m/5m sequence information in compact parent-bar features without giving the model future
sub-bars. The default 15m context set is `1m`, `5m`, plus up to three higher timeframes.

## Training labels and model selection

The current target is a configurable, three-class ATR barrier label:

1. At each base-bar close, establish upper and lower barriers 1.5 ATR away (default ATR window: 14 bars).
2. Examine the next 24 base bars (default horizon).
3. Label bullish if only the upper barrier is reached, bearish if only the lower barrier is reached, and
   neutral if neither or both are reached.
4. Exclude rows without a complete future horizon or sufficient feature history.

If both barriers are reached somewhere in the horizon, this label does not try to infer which was touched
first; it treats the outcome as neutral. This is intentionally a simple, reproducible starter target, not a
formal label for a primary swing or a market leg ending.

The training script compares:

- Scaled, class-balanced logistic regression.
- A class-balanced random forest (120 trees, maximum depth 8, minimum leaf size 20).

Model selection uses three expanding-window `TimeSeriesSplit` folds. The folds have a gap equal to the
label horizon so a training label's forward window does not overlap the following validation segment.
The final 15% of the timeline is held out chronologically, with the same horizon-sized gap before it.
Candidates are selected by mean cross-validation macro-F1. The selected candidate is fitted on the
pre-holdout training segment and evaluated on the holdout before being refitted on all labeled history for
the deployable artifact.

Reported holdout metrics are accuracy, balanced accuracy, macro-F1, log loss, multiclass Brier score, and
a confusion matrix. The artifact records its feature names, context timeframes, label/configuration
settings, cross-validation results, holdout metrics, and date ranges.

## BTC 15m training runs

Both runs selected the random forest. The first artifact used 1h/4h/1D context. The newer artifact added
1m/5m overlap features while keeping the same base timeframe, target defaults, and higher-timeframe
contexts.

| Holdout metric | Earlier 15m baseline | 15m + 1m/5m overlap |
| --- | ---: | ---: |
| Holdout rows | 47,639 | 47,637 |
| Accuracy | 0.3815 | 0.3817 |
| Balanced accuracy | 0.3708 | 0.3707 |
| Macro-F1 | 0.3552 | 0.3539 |
| Log loss | 1.0925 | 1.0919 |
| Multiclass Brier score | 0.6626 | 0.6621 |

The newer holdout begins 30 minutes later because the extra lower-timeframe warm-up removed two early
samples; the end date is the same. The classification metrics are effectively unchanged, with macro-F1
slightly lower. Log loss and Brier score are slightly lower, but there are no confidence intervals here,
so these small differences should not be treated as evidence of a meaningful improvement.

The newer holdout covered 2025-06-22 12:45 UTC through 2026-10-31 17:45 UTC. Its training data ended at
2026-10-31; it does not include subsequent market data. The artifact is refitted on all available labeled
history after the holdout metrics are calculated, so the recorded holdout metrics describe the
pre-refit evaluation model, not an untouched evaluation of the final refitted artifact.

## Serving predictions

Install the optional dependencies with `pip install -r requirements-ml.txt`. Train a separate overlap
artifact without overwriting the earlier model:

```powershell
python market_structure_model.py train BTCUSDT 15m --model-dir models\overlap_1m_5m
```

Select that artifact directory when starting the API:

```powershell
$env:MODEL_DIR = "models\overlap_1m_5m"
uvicorn model_api:app --host 127.0.0.1 --port 8000
```

The API provides `GET /health` and `POST /predict/{symbol}/{timeframe}`. The prediction request contains
closed OHLCV bars keyed by timeframe, including enough history for the trained feature windows. For the
new BTC model that means 15m base bars, 1m and 5m bars, and 1h/4h/1D context bars. Timestamps must be
UTC ISO-8601. The response includes the latest decision time, predicted class, and the model's three
class scores.

The service was smoke-tested with the new artifact: health returned HTTP 200 and a real-data prediction
returned HTTP 200. One example response was a neutral prediction with scores around 0.277 bearish, 0.412
neutral, and 0.311 bullish. Those scores are uncalibrated classifier probabilities, not established
real-world odds.

## Validation and limitations

The complete unit-test suite passed: 15 tests, including checks that:

- Future bars do not alter earlier features.
- Higher-timeframe values are unavailable until their bar closes.
- 1m/5m features are aggregated into their parent intervals with correct coverage and no future leakage.
- Barrier labels handle ambiguous outcomes and incomplete horizons.
- Saved artifacts can be loaded for direct and API-route inference.
- Pipeline session-local CSV timestamps convert to UTC.

No reinforcement-learning agent, execution simulator, transaction-cost model, or trade backtest was added.
The model also does not yet label the user's full primary-swing/leg-termination concept, liquidity sweeps,
or retracement-and-expansion patterns. Those definitions need explicit, testable rules before they can be
trained as targets.

The current holdout scores are weak, and this run did not report a naive or persistence baseline, so it
does not establish that the models outperform simple alternatives. Treat the output as a research
prototype, not a live indicator or trading recommendation. Further work should define the structure events
precisely, compare against simple baselines, run feature ablations on identical walk-forward windows,
assess probability calibration and uncertainty, and evaluate any eventual strategy after realistic costs on
a later untouched period.
