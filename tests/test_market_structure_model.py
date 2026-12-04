import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
import pandas as pd
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

from market_structure_model import (
    _context_timeframes,
    build_features,
    load_bars,
    make_dataset,
    normalize_bars,
    predict_latest,
    train_model,
)
import market_structure_model
from model_api import Bar, PredictionRequest, create_app


CONFIG = {
    "atr_period": 5,
    "barrier_atr": 0.5,
    "horizon_bars": 3,
    "pivot_left": 1,
    "pivot_right": 2,
}


def make_bars(count=320, start="2024-01-01", frequency="15min"):
    index = pd.date_range(start, periods=count, freq=frequency, tz="UTC")
    steps = np.arange(count)
    close = 100 + steps * 0.01 + np.sin(steps / 5)
    return pd.DataFrame(
        {
            "open": close + np.sin(steps / 3) * 0.1,
            "high": close + 0.6 + np.sin(steps / 7) * 0.05,
            "low": close - 0.6 - np.sin(steps / 7) * 0.05,
            "close": close,
            "volume": 10 + steps % 17,
        },
        index=index,
    )


class MarketStructureModelTests(unittest.TestCase):
    def test_normalize_bars_rejects_impossible_ohlc(self):
        bars = make_bars(3)
        bars.loc[bars.index[1], "high"] = 1

        with self.assertRaisesRegex(ValueError, "invalid OHLCV bars"):
            normalize_bars(bars)

    def test_higher_timeframe_features_are_not_available_before_close(self):
        base = make_bars(80)
        hourly = make_bars(20, frequency="1h")
        features = build_features({"15m": base, "1h": hourly}, "15m", CONFIG)

        self.assertTrue(pd.isna(features.loc[base.index[6], "1h_return_1"]))
        self.assertTrue(np.isfinite(features.loc[base.index[7], "1h_return_1"]))

    def test_lower_timeframe_patterns_are_aggregated_into_parent_bars(self):
        base = make_bars(80)
        five_minute = make_bars(80 * 3, frequency="5min")
        one_minute = make_bars(80 * 15, frequency="1min")
        bars = {"15m": base, "5m": five_minute, "1m": one_minute}
        features = build_features(bars, "15m", CONFIG)

        self.assertIn("micro_1m_return_1_std", features.columns)
        self.assertIn("micro_5m_break_up_sum", features.columns)
        self.assertEqual(features.loc[base.index[-1], "micro_1m_coverage"], 1.0)
        self.assertEqual(features.loc[base.index[-1], "micro_5m_coverage"], 1.0)

        changed = one_minute.copy()
        changed.loc[base.index[40]:, ["open", "high", "low", "close"]] *= 2
        recomputed = build_features(
            {"15m": base, "5m": five_minute, "1m": changed}, "15m", CONFIG
        )
        pd.testing.assert_frame_equal(features.iloc[:40], recomputed.iloc[:40])

    def test_default_contexts_include_one_and_five_minute(self):
        self.assertEqual(
            _context_timeframes("15m", ["1D", "5m", "1m", "1h", "4h"]),
            ["1m", "5m", "1h", "4h", "1D"],
        )

    def test_future_changes_do_not_change_past_features(self):
        bars = make_bars(100)
        original = build_features({"15m": bars}, "15m", CONFIG)
        changed = bars.copy()
        changed.loc[changed.index[80]:, ["open", "high", "low", "close"]] *= 2
        recomputed = build_features({"15m": changed}, "15m", CONFIG)

        pd.testing.assert_frame_equal(original.iloc[:80], recomputed.iloc[:80])

    def test_labels_use_future_barriers_and_drop_ambiguous_tail(self):
        bars = make_bars(100)
        bars.loc[bars.index[70], "high"] = bars.loc[bars.index[70], "close"] + 3
        bars.loc[bars.index[70], "low"] = bars.loc[bars.index[70], "close"] - 3
        features, labels = make_dataset({"15m": bars}, "15m", CONFIG)

        self.assertEqual(labels.loc[bars.index[67]], 0)
        self.assertNotIn(bars.index[-1], labels.index)
        pd.testing.assert_index_equal(features.index, labels.index)

        bars.loc[bars.index[70], "low"] = bars.loc[bars.index[70], "close"] - 0.2
        _, bullish_labels = make_dataset({"15m": bars}, "15m", CONFIG)
        self.assertEqual(bullish_labels.loc[bars.index[67]], 1)

    def test_training_saves_evaluated_artifact_that_can_predict(self):
        bars = make_bars()
        bars_by_timeframe = {
            "15m": bars,
            "5m": make_bars(len(bars) * 3, frequency="5min"),
            "1m": make_bars(len(bars) * 15, frequency="1min"),
        }
        features, _ = make_dataset(bars_by_timeframe, "15m", CONFIG)
        labels = pd.Series(
            np.resize(np.array([-1, 0, 1], dtype="int8"), len(features)),
            index=features.index,
            name="label",
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            artifact_path = Path(temp_dir) / "BTCUSDT_15m.joblib"
            with mock.patch.object(
                market_structure_model,
                "_model_candidates",
                return_value={
                    "logistic_regression": make_pipeline(
                        StandardScaler(), LogisticRegression(max_iter=200)
                    )
                },
            ):
                artifact = train_model(
                    features, labels, artifact_path, "15m", CONFIG, symbol="BTCUSDT"
                )
            loaded = load_bars_from_artifact(artifact_path)
            prediction = predict_latest(loaded, bars_by_timeframe)
            app = create_app(Path(temp_dir))
            prediction_route = next(
                route for route in app.routes if route.path == "/predict/{symbol}/{timeframe}"
            )
            request = PredictionRequest(
                bars={
                    timeframe: [
                        Bar(
                            timestamp=timestamp.isoformat(),
                            **{column: float(row[column]) for column in frame.columns},
                        )
                        for timestamp, row in frame.iterrows()
                    ]
                    for timeframe, frame in bars_by_timeframe.items()
                }
            )
            api_prediction = prediction_route.endpoint("BTCUSDT", "15m", request)

        self.assertIn(artifact["selected_model"], {"logistic_regression", "random_forest"})
        self.assertEqual(
            artifact["holdout_metrics"]["rows"], len(features) - int(len(features) * 0.85)
        )
        self.assertEqual(artifact["context_timeframes"], ["1m", "5m"])
        self.assertAlmostEqual(sum(prediction["probabilities"].values()), 1.0, places=6)
        self.assertEqual(prediction["symbol"], "BTCUSDT")
        self.assertEqual(api_prediction, prediction)

    def test_pipeline_csv_timezone_is_converted_to_utc(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "XAUUSD_1h.csv"
            pd.DataFrame(
                {
                    "time_America/New_York": ["2024-01-02 17:00:00"],
                    "open": [10],
                    "high": [11],
                    "low": [9],
                    "close": [10],
                    "volume": [1],
                }
            ).to_csv(path, index=False)

            bars = load_bars(path)

        self.assertEqual(bars.index[0], pd.Timestamp("2024-01-02 22:00:00", tz="UTC"))


def load_bars_from_artifact(path):
    import joblib

    return joblib.load(path)


if __name__ == "__main__":
    unittest.main()
