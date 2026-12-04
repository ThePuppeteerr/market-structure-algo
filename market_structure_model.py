"""Train and serve a causal multi-timeframe market-structure baseline."""

import argparse
import json
from pathlib import Path
from typing import Dict, Mapping, Optional, Sequence, Tuple

import joblib
import numpy as np
import pandas as pd


OHLCV = ("open", "high", "low", "close", "volume")
TIMEFRAME_MINUTES = {
    "1m": 1,
    "5m": 5,
    "15m": 15,
    "1h": 60,
    "4h": 240,
    "1D": 1440,
    "1W": 10080,
    "1M": 43200,
    "1Y": 525600,
}
LABEL_NAMES = {-1: "bearish", 0: "neutral", 1: "bullish"}
DEFAULT_MODEL_DIR = Path("models")


def timeframe_delta(timeframe: str) -> pd.Timedelta:
    try:
        return pd.Timedelta(minutes=TIMEFRAME_MINUTES[timeframe])
    except KeyError as exc:
        raise ValueError(f"unsupported timeframe: {timeframe}") from exc


def normalize_bars(frame: pd.DataFrame) -> pd.DataFrame:
    """Return validated OHLCV bars indexed by unique, increasing UTC timestamps."""
    data = frame.copy()
    if not isinstance(data.index, pd.DatetimeIndex):
        if "timestamp" not in data.columns:
            raise ValueError("bars need a DatetimeIndex or timestamp column")
        data.index = pd.to_datetime(data.pop("timestamp"), utc=True, errors="coerce")
    elif data.index.tz is None:
        data.index = data.index.tz_localize("UTC")
    else:
        data.index = data.index.tz_convert("UTC")

    missing = [column for column in OHLCV if column not in data.columns]
    if missing:
        raise ValueError(f"missing OHLCV columns: {', '.join(missing)}")
    data = data.loc[:, OHLCV].apply(pd.to_numeric, errors="coerce")
    data = data.replace([np.inf, -np.inf], np.nan).dropna(subset=list(OHLCV))
    data = data[~data.index.isna()].sort_index()
    data = data[~data.index.duplicated(keep="last")]

    invalid = (
        (data["low"] > data[["open", "close"]].min(axis=1))
        | (data["high"] < data[["open", "close"]].max(axis=1))
        | (data[["open", "high", "low", "close"]] <= 0).any(axis=1)
        | (data["volume"] < 0)
    )
    if invalid.any():
        raise ValueError(f"found {int(invalid.sum())} invalid OHLCV bars")
    if data.empty:
        raise ValueError("no valid OHLCV bars")
    return data


def load_bars(path: Path, timeframe: Optional[str] = None) -> pd.DataFrame:
    """Load pipeline CSV or Parquet bars and convert their timestamps to UTC."""
    path = Path(path)
    if path.suffix.lower() in (".parquet", ".pq"):
        frame = pd.read_parquet(path)
        if not isinstance(frame.index, pd.DatetimeIndex):
            raise ValueError(f"{path} must have a datetime Parquet index")
        return normalize_bars(frame)

    frame = pd.read_csv(path)
    time_columns = [column for column in frame if column.startswith("time_")]
    if "timestamp" in frame.columns:
        frame["timestamp"] = pd.to_datetime(frame["timestamp"], utc=True, errors="coerce")
    elif len(time_columns) == 1:
        time_column = time_columns[0]
        timezone = time_column[len("time_"):]
        parsed = pd.to_datetime(frame.pop(time_column), errors="coerce")
        if parsed.dt.tz is None:
            parsed = parsed.dt.tz_localize(timezone, ambiguous="NaT", nonexistent="NaT")
        frame["timestamp"] = parsed.dt.tz_convert("UTC")
    else:
        raise ValueError(f"{path} must contain timestamp or one time_<timezone> column")
    return normalize_bars(frame)


def _past_features(frame: pd.DataFrame, config: Mapping[str, int]) -> pd.DataFrame:
    """Features only use the current and earlier bars; swings appear on confirmation."""
    bars = frame
    close, high, low = bars["close"], bars["high"], bars["low"]
    previous_close = close.shift(1)
    true_range = pd.concat(
        [high - low, (high - previous_close).abs(), (low - previous_close).abs()],
        axis=1,
    ).max(axis=1)
    atr_period = config["atr_period"]
    atr = true_range.rolling(atr_period, min_periods=atr_period).mean()
    returns = np.log(close).diff()
    features = pd.DataFrame(index=bars.index)

    for period in (1, 3, 12, 48):
        features[f"return_{period}"] = np.log(close).diff(period)
    features["atr_pct"] = atr / close
    features["realized_vol_24"] = returns.rolling(24, min_periods=24).std()
    features["range_atr"] = (high - low) / atr
    features["body_atr"] = (close - bars["open"]) / atr
    features["upper_wick_atr"] = (high - bars[["open", "close"]].max(axis=1)) / atr
    features["lower_wick_atr"] = (bars[["open", "close"]].min(axis=1) - low) / atr

    ema_fast = close.ewm(span=12, adjust=False, min_periods=12).mean()
    ema_slow = close.ewm(span=48, adjust=False, min_periods=48).mean()
    features["ema_gap"] = (ema_fast - ema_slow) / close
    volume_mean = bars["volume"].rolling(48, min_periods=24).mean()
    volume_std = bars["volume"].rolling(48, min_periods=24).std()
    features["volume_z_48"] = (bars["volume"] - volume_mean) / volume_std.replace(0, np.nan)

    left, right = config["pivot_left"], config["pivot_right"]
    candidate_high = high.shift(right)
    candidate_low = low.shift(right)
    pivot_high = candidate_high.notna()
    pivot_low = candidate_low.notna()
    for offset in range(1, left + 1):
        pivot_high &= candidate_high >= high.shift(right + offset)
        pivot_low &= candidate_low <= low.shift(right + offset)
    for offset in range(right):
        pivot_high &= candidate_high > high.shift(offset)
        pivot_low &= candidate_low < low.shift(offset)

    confirmed_high = candidate_high.where(pivot_high)
    confirmed_low = candidate_low.where(pivot_low)
    last_high = confirmed_high.ffill()
    last_low = confirmed_low.ffill()
    prior_high, prior_low = last_high.shift(1), last_low.shift(1)
    features["swing_high_distance_atr"] = (close - last_high) / atr
    features["swing_low_distance_atr"] = (close - last_low) / atr
    features["break_up"] = (close > prior_high).astype(float).where(prior_high.notna(), 0.0)
    features["break_down"] = (close < prior_low).astype(float).where(prior_low.notna(), 0.0)
    bias = pd.Series(
        np.select([features["break_up"].eq(1), features["break_down"].eq(1)], [1, -1], default=np.nan),
        index=bars.index,
    )
    features["structure_bias"] = bias.ffill().fillna(0.0)
    return features


def _lower_timeframe_features(frame: pd.DataFrame, config: Mapping[str, int]) -> pd.DataFrame:
    """Small causal feature set for aggregating intrabar patterns into parent bars."""
    bars = frame
    close, high, low = bars["close"], bars["high"], bars["low"]
    features = pd.DataFrame(index=bars.index)
    features["return_1"] = np.log(close).diff()
    features["range_pct"] = (high - low) / close
    features["body_pct"] = (close - bars["open"]) / close
    features["up_bar"] = (close > bars["open"]).astype(float)

    volume_mean = bars["volume"].rolling(48, min_periods=24).mean()
    volume_std = bars["volume"].rolling(48, min_periods=24).std()
    features["volume_z_48"] = (bars["volume"] - volume_mean) / volume_std.replace(0, np.nan)

    left, right = config["pivot_left"], config["pivot_right"]
    candidate_high = high.shift(right)
    candidate_low = low.shift(right)
    pivot_high = candidate_high.notna()
    pivot_low = candidate_low.notna()
    for offset in range(1, left + 1):
        pivot_high &= candidate_high >= high.shift(right + offset)
        pivot_low &= candidate_low <= low.shift(right + offset)
    for offset in range(right):
        pivot_high &= candidate_high > high.shift(offset)
        pivot_low &= candidate_low < low.shift(offset)

    last_high = candidate_high.where(pivot_high).ffill()
    last_low = candidate_low.where(pivot_low).ffill()
    prior_high, prior_low = last_high.shift(1), last_low.shift(1)
    features["break_up"] = (close > prior_high).astype(float).where(prior_high.notna(), 0.0)
    features["break_down"] = (close < prior_low).astype(float).where(prior_low.notna(), 0.0)
    bias = pd.Series(
        np.select([features["break_up"].eq(1), features["break_down"].eq(1)], [1, -1], default=np.nan),
        index=bars.index,
    )
    features["structure_bias"] = bias.ffill().fillna(0.0)
    features["swing_high_distance_pct"] = (close - last_high) / close
    features["swing_low_distance_pct"] = (close - last_low) / close
    return features.astype("float32")


def _aggregate_lower_timeframe(
    base: pd.DataFrame,
    base_features: pd.DataFrame,
    context_bars: pd.DataFrame,
    base_timeframe: str,
    context_timeframe: str,
    config: Mapping[str, int],
) -> pd.DataFrame:
    """Aggregate only completed sub-bars falling inside each parent bar."""
    lower_delta = timeframe_delta(context_timeframe)
    base_delta = timeframe_delta(base_timeframe)
    if lower_delta >= base_delta:
        raise ValueError(f"context timeframe {context_timeframe} must be lower than {base_timeframe}")

    lower = normalize_bars(context_bars)
    lower_features = _lower_timeframe_features(lower, config)
    base_ns = base.index.asi8
    lower_ns = lower.index.asi8
    positions = np.searchsorted(base_ns, lower_ns, side="right") - 1
    within_base = positions >= 0
    safe_positions = np.maximum(positions, 0)
    interval_start = base_ns[safe_positions]
    interval_end = interval_start + base_delta.value
    lower_end = lower_ns + lower_delta.value
    complete_in_parent = (
        within_base
        & (lower_ns >= interval_start)
        & (lower_end <= interval_end)
    )
    if not complete_in_parent.any():
        return pd.DataFrame(index=base.index)

    selected = lower_features.iloc[np.flatnonzero(complete_in_parent)].copy()
    selected["_base_position"] = positions[complete_in_parent]
    grouped = selected.groupby("_base_position", sort=True).agg({
        "return_1": ["sum", "std", "max", "min"],
        "range_pct": ["mean", "max"],
        "body_pct": ["sum"],
        "up_bar": ["mean"],
        "volume_z_48": ["mean"],
        "break_up": ["sum"],
        "break_down": ["sum"],
        "structure_bias": ["last"],
        "swing_high_distance_pct": ["last"],
        "swing_low_distance_pct": ["last"],
    })
    grouped.columns = [f"micro_{context_timeframe}_{name}_{agg}" for name, agg in grouped.columns]
    grouped = grouped.reindex(range(len(base)))
    grouped.index = base.index

    atr_pct = base_features["atr_pct"].replace(0, np.nan)
    grouped[f"micro_{context_timeframe}_range_atr_mean"] = (
        grouped[f"micro_{context_timeframe}_range_pct_mean"] / atr_pct
    )
    grouped[f"micro_{context_timeframe}_range_atr_max"] = (
        grouped[f"micro_{context_timeframe}_range_pct_max"] / atr_pct
    )
    grouped[f"micro_{context_timeframe}_body_atr_sum"] = (
        grouped[f"micro_{context_timeframe}_body_pct_sum"] / atr_pct
    )
    for side in ("high", "low"):
        distance = f"micro_{context_timeframe}_swing_{side}_distance_pct_last"
        grouped[f"micro_{context_timeframe}_swing_{side}_distance_atr"] = grouped[distance] / atr_pct

    expected_bars = base_delta / lower_delta
    counts = np.bincount(positions[complete_in_parent], minlength=len(base))
    grouped[f"micro_{context_timeframe}_coverage"] = counts / expected_bars
    return grouped


def _feature_timeframe(column: str) -> Optional[str]:
    if column.startswith("micro_"):
        timeframe = column.split("_", 2)[1]
    else:
        timeframe = column.split("_", 1)[0]
    return timeframe if timeframe in TIMEFRAME_MINUTES else None


def build_features(
    bars_by_timeframe: Mapping[str, pd.DataFrame],
    base_timeframe: str,
    config: Mapping[str, int],
) -> pd.DataFrame:
    """Build causal higher-timeframe snapshots and lower-timeframe overlap features."""
    if base_timeframe not in bars_by_timeframe:
        raise ValueError(f"missing base timeframe {base_timeframe}")
    base = normalize_bars(bars_by_timeframe[base_timeframe])
    features = _past_features(base, config)
    decision_time = base.index + timeframe_delta(base_timeframe)

    for timeframe, context_bars in bars_by_timeframe.items():
        if timeframe == base_timeframe:
            continue
        if timeframe_delta(timeframe) < timeframe_delta(base_timeframe):
            overlap = _aggregate_lower_timeframe(
                base, features, context_bars, base_timeframe, timeframe, config
            )
            features = features.join(overlap)
        else:
            context = normalize_bars(context_bars)
            context_features = _past_features(context, config)
            available = context_features.copy()
            available.insert(0, "available_at", context.index + timeframe_delta(timeframe))
            available = available.rename(
                columns={column: f"{timeframe}_{column}" for column in context_features.columns}
            )
            aligned = pd.merge_asof(
                pd.DataFrame({"decision_at": decision_time}, index=base.index).sort_values("decision_at"),
                available.sort_values("available_at"),
                left_on="decision_at",
                right_on="available_at",
                direction="backward",
                allow_exact_matches=True,
            )
            features = features.join(aligned.drop(columns=["decision_at", "available_at"]).set_axis(base.index))

    features = features.replace([np.inf, -np.inf], np.nan)
    features.index.name = "timestamp"
    return features.astype("float32")


def make_dataset(
    bars_by_timeframe: Mapping[str, pd.DataFrame],
    base_timeframe: str,
    config: Mapping[str, int],
) -> Tuple[pd.DataFrame, pd.Series]:
    """Label first-direction barrier outcomes; ambiguous or untouched barriers are neutral."""
    base = normalize_bars(bars_by_timeframe[base_timeframe])
    features = build_features(bars_by_timeframe, base_timeframe, config)
    delta = timeframe_delta(base_timeframe)
    atr = (
        pd.concat(
            [
                base["high"] - base["low"],
                (base["high"] - base["close"].shift(1)).abs(),
                (base["low"] - base["close"].shift(1)).abs(),
            ],
            axis=1,
        )
        .max(axis=1)
        .rolling(config["atr_period"], min_periods=config["atr_period"])
        .mean()
    )
    horizon = config["horizon_bars"]
    future_high = base["high"].shift(-1).iloc[::-1].rolling(horizon, min_periods=horizon).max().iloc[::-1]
    future_low = base["low"].shift(-1).iloc[::-1].rolling(horizon, min_periods=horizon).min().iloc[::-1]
    up_hit = future_high >= base["close"] + config["barrier_atr"] * atr
    down_hit = future_low <= base["close"] - config["barrier_atr"] * atr
    labels = pd.Series(
        np.select([up_hit & ~down_hit, down_hit & ~up_hit], [1, -1], default=0),
        index=base.index,
        name="label",
        dtype="int8",
    )
    valid = (
        features.notna().all(axis=1)
        & future_high.notna()
        & future_low.notna()
        & atr.notna()
    )
    labels = labels.loc[valid].astype("int8")
    labels.index.name = features.index.name
    return features.loc[valid], labels


def _model_candidates():
    from sklearn.ensemble import RandomForestClassifier
    from sklearn.linear_model import LogisticRegression
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler

    return {
        "logistic_regression": make_pipeline(
            StandardScaler(),
            LogisticRegression(class_weight="balanced", max_iter=1000, random_state=42),
        ),
        "random_forest": RandomForestClassifier(
            n_estimators=120,
            max_depth=8,
            min_samples_leaf=20,
            class_weight="balanced_subsample",
            n_jobs=-1,
            random_state=42,
        ),
    }


def _evaluate(estimator, features: pd.DataFrame, labels: pd.Series) -> dict:
    from sklearn.metrics import (
        accuracy_score,
        balanced_accuracy_score,
        confusion_matrix,
        f1_score,
        log_loss,
    )

    class_order = [-1, 0, 1]
    predicted = estimator.predict(features)
    probabilities = estimator.predict_proba(features)
    model_classes = list(estimator.classes_)
    probabilities = np.column_stack(
        [
            probabilities[:, model_classes.index(label)]
            if label in model_classes
            else np.zeros(len(features))
            for label in class_order
        ]
    )
    one_hot = np.column_stack([(labels.to_numpy() == label) for label in class_order])
    return {
        "rows": int(len(labels)),
        "accuracy": float(accuracy_score(labels, predicted)),
        "balanced_accuracy": float(balanced_accuracy_score(labels, predicted)),
        "macro_f1": float(f1_score(labels, predicted, labels=class_order, average="macro", zero_division=0)),
        "log_loss": float(log_loss(labels, probabilities, labels=class_order)),
        "multiclass_brier": float(np.mean(np.sum((probabilities - one_hot) ** 2, axis=1))),
        "confusion_matrix_labels": class_order,
        "confusion_matrix": confusion_matrix(labels, predicted, labels=class_order).tolist(),
    }


def train_model(
    features: pd.DataFrame,
    labels: pd.Series,
    artifact_path: Path,
    timeframe: str,
    config: Mapping[str, int],
    symbol: str = "UNKNOWN",
    test_fraction: float = 0.15,
) -> dict:
    """Select by expanding-window CV, evaluate a purged holdout, then refit for serving."""
    from sklearn.metrics import f1_score, make_scorer
    from sklearn.model_selection import TimeSeriesSplit, cross_val_score

    if not 0.05 <= test_fraction <= 0.4:
        raise ValueError("test_fraction must be between 0.05 and 0.4")
    if not features.index.is_monotonic_increasing or not features.index.equals(labels.index):
        raise ValueError("features and labels must have the same increasing time index")
    if len(features) < max(200, 8 * config["horizon_bars"]):
        raise ValueError("not enough labeled bars; provide at least 200 usable samples")
    class_order = {-1, 0, 1}
    if set(labels.unique()) != class_order:
        raise ValueError("training data must contain bearish, neutral, and bullish labels")

    test_start = int(len(features) * (1 - test_fraction))
    train_end = test_start - config["horizon_bars"]
    if train_end <= 0:
        raise ValueError("holdout is too small after applying the label-overlap gap")
    train_x, train_y = features.iloc[:train_end], labels.iloc[:train_end]
    test_x, test_y = features.iloc[test_start:], labels.iloc[test_start:]
    if set(train_y.unique()) != class_order or set(test_y.unique()) != class_order:
        raise ValueError("each chronological training and test segment must contain all three labels")

    splitter = TimeSeriesSplit(n_splits=3, gap=config["horizon_bars"])
    scorer = make_scorer(f1_score, average="macro", zero_division=0)
    candidates = _model_candidates()
    cv_scores = {}
    for name, estimator in candidates.items():
        scores = cross_val_score(estimator, train_x, train_y, cv=splitter, scoring=scorer, n_jobs=1)
        cv_scores[name] = [float(score) for score in scores]
    selected_name = max(cv_scores, key=lambda name: float(np.mean(cv_scores[name])))
    selected = candidates[selected_name]
    selected.fit(train_x, train_y)
    holdout_metrics = _evaluate(selected, test_x, test_y)

    # Keep holdout evaluation independent; refit only after scoring for the deployable artifact.
    selected.fit(features, labels)
    artifact = {
        "model": selected,
        "symbol": symbol,
        "timeframe": timeframe,
        "feature_columns": list(features.columns),
        "context_timeframes": sorted({
            context
            for column in features.columns
            if (context := _feature_timeframe(column)) is not None and context != timeframe
        }, key=lambda item: TIMEFRAME_MINUTES[item]),
        "config": dict(config),
        "labels": LABEL_NAMES,
        "selected_model": selected_name,
        "cv_macro_f1": {
            name: float(np.mean(scores)) for name, scores in cv_scores.items()
        },
        "holdout_metrics": holdout_metrics,
        "holdout_start": str(test_x.index[0]),
        "holdout_end": str(test_x.index[-1]),
        "fit_start": str(features.index[0]),
        "fit_end": str(features.index[-1]),
    }
    artifact_path = Path(artifact_path)
    artifact_path.parent.mkdir(parents=True, exist_ok=True)
    joblib.dump(artifact, artifact_path)
    return artifact


def predict_latest(artifact: Mapping, bars_by_timeframe: Mapping[str, pd.DataFrame]) -> dict:
    features = build_features(bars_by_timeframe, artifact["timeframe"], artifact["config"])
    missing_columns = set(artifact["feature_columns"]) - set(features.columns)
    if missing_columns:
        missing_contexts = sorted(
            context
            for column in missing_columns
            if (context := _feature_timeframe(column)) is not None
            and context != artifact["timeframe"]
        )
        if missing_contexts:
            raise ValueError(
                f"missing context timeframe bars: {', '.join(sorted(set(missing_contexts)))}"
            )
        raise ValueError(f"missing model features: {', '.join(sorted(missing_columns))}")
    features = features.dropna(subset=artifact["feature_columns"])
    if features.empty:
        raise ValueError("not enough closed bars to compute model features")
    latest = features.iloc[[-1]][artifact["feature_columns"]]
    model = artifact["model"]
    probabilities = model.predict_proba(latest)[0]
    class_probabilities = {
        LABEL_NAMES[int(label)]: float(probability)
        for label, probability in zip(model.classes_, probabilities)
    }
    predicted_label = int(model.predict(latest)[0])
    prediction_time = latest.index[0] + timeframe_delta(artifact["timeframe"])
    return {
        "symbol": artifact["symbol"],
        "timeframe": artifact["timeframe"],
        "as_of": prediction_time.isoformat(),
        "bias": LABEL_NAMES[predicted_label],
        "probabilities": class_probabilities,
    }


def _context_timeframes(base_timeframe: str, available: Sequence[str]) -> list:
    base_minutes = timeframe_delta(base_timeframe)
    available = set(available)
    lower = [
        timeframe
        for timeframe in ("1m", "5m")
        if timeframe in available and timeframe_delta(timeframe) < base_minutes
    ]
    higher = sorted(
        (
            timeframe
            for timeframe in available
            if timeframe in TIMEFRAME_MINUTES and timeframe_delta(timeframe) > base_minutes
        ),
        key=lambda item: TIMEFRAME_MINUTES[item],
    )[:3]
    return sorted(lower + higher, key=lambda item: TIMEFRAME_MINUTES[item])


def _load_closed_bars(path: Path, timeframe: str) -> pd.DataFrame:
    bars = load_bars(path)
    now = pd.Timestamp.now(tz="UTC")
    bars = bars.loc[bars.index + timeframe_delta(timeframe) <= now]
    if bars.empty:
        raise ValueError(f"{path} has no fully closed {timeframe} bars")
    return bars


def _bars_path(
    symbol: str,
    timeframe: str,
    data_dir: Path,
    minute_data_dir: Path,
) -> Path:
    candidates = []
    if timeframe == "1m":
        candidates.append(Path(minute_data_dir) / f"{symbol}_1m.parquet")
    candidates.append(Path(data_dir) / f"{symbol}_{timeframe}.csv")
    for path in candidates:
        if path.is_file():
            return path
    raise FileNotFoundError(
        f"no {timeframe} bars found for {symbol}; checked "
        + ", ".join(str(path) for path in candidates)
    )


def train_from_files(
    symbol: str,
    timeframe: str,
    data_dir: Path,
    model_dir: Path,
    context_timeframes: Sequence[str],
    config: Mapping[str, int],
    minute_data_dir: Path = Path("data/clean"),
) -> dict:
    if timeframe not in TIMEFRAME_MINUTES:
        raise ValueError(f"unsupported timeframe: {timeframe}")
    bars = {
        timeframe: _load_closed_bars(
            _bars_path(symbol, timeframe, data_dir, minute_data_dir), timeframe
        )
    }
    for context_timeframe in context_timeframes:
        if context_timeframe == timeframe:
            raise ValueError(f"context timeframe must differ from base timeframe {timeframe}")
        bars[context_timeframe] = _load_closed_bars(
            _bars_path(symbol, context_timeframe, data_dir, minute_data_dir),
            context_timeframe,
        )
    features, labels = make_dataset(bars, timeframe, config)
    return train_model(
        features,
        labels,
        Path(model_dir) / f"{symbol}_{timeframe}.joblib",
        timeframe,
        config,
        symbol=symbol,
    )


def _default_config(args) -> dict:
    return {
        "atr_period": args.atr_period,
        "barrier_atr": args.barrier_atr,
        "horizon_bars": args.horizon_bars,
        "pivot_left": args.pivot_left,
        "pivot_right": args.pivot_right,
    }


def main(argv: Optional[Sequence[str]] = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    train_parser = subparsers.add_parser("train", help="train, evaluate, and save one model")
    train_parser.add_argument("symbol")
    train_parser.add_argument("timeframe", choices=TIMEFRAME_MINUTES)
    train_parser.add_argument("--data-dir", type=Path, default=Path("data/out"))
    train_parser.add_argument("--minute-data-dir", type=Path, default=Path("data/clean"))
    train_parser.add_argument("--model-dir", type=Path, default=DEFAULT_MODEL_DIR)
    train_parser.add_argument("--context-timeframes", nargs="*", default=None)
    train_parser.add_argument("--horizon-bars", type=int, default=24)
    train_parser.add_argument("--barrier-atr", type=float, default=1.5)
    train_parser.add_argument("--atr-period", type=int, default=14)
    train_parser.add_argument("--pivot-left", type=int, default=2)
    train_parser.add_argument("--pivot-right", type=int, default=2)
    args = parser.parse_args(argv)

    if args.horizon_bars <= 0 or args.atr_period <= 0:
        parser.error("horizon-bars and atr-period must be positive")
    if args.barrier_atr <= 0 or args.pivot_left <= 0 or args.pivot_right <= 0:
        parser.error("barrier-atr, pivot-left, and pivot-right must be positive")

    available = [
        path.stem.rsplit("_", 1)[-1]
        for path in Path(args.data_dir).glob(f"{args.symbol}_*.csv")
    ]
    if (args.minute_data_dir / f"{args.symbol}_1m.parquet").is_file():
        available.append("1m")
    contexts = (
        args.context_timeframes
        if args.context_timeframes is not None
        else _context_timeframes(args.timeframe, available)
    )
    artifact = train_from_files(
        args.symbol,
        args.timeframe,
        args.data_dir,
        args.model_dir,
        contexts,
        _default_config(args),
        minute_data_dir=args.minute_data_dir,
    )
    print(json.dumps({
        "artifact": str(Path(args.model_dir) / f"{args.symbol}_{args.timeframe}.joblib"),
        "selected_model": artifact["selected_model"],
        "cv_macro_f1": artifact["cv_macro_f1"],
        "holdout_metrics": artifact["holdout_metrics"],
        "holdout_period": [artifact["holdout_start"], artifact["holdout_end"]],
    }, indent=2))


if __name__ == "__main__":
    main()
