import tempfile
import unittest
from pathlib import Path

import numpy as np
import pandas as pd

from market_structure_model import (
    build_features,
    load_bars,
    make_dataset,
    normalize_bars,
    predict_latest,
    train_model,
)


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
        self.assertEqual(features.index, labels.index)

        bars.loc[bars.index[70], "low"] = bars.loc[bars.index[70], "close"] - 0.2
        _, bullish_labels = make_dataset({"15m": bars}, "15m", CONFIG)
        self.assertEqual(bullish_labels.loc[bars.index[67]], 1)

    def test_training_saves_evaluated_artifact_that_can_predict(self):
        bars = make_bars()
        features, _ = make_dataset({"15m": bars}, "15m", CONFIG)
        labels = pd.Series(
            np.resize(np.array([-1, 0, 1], dtype="int8"), len(features)),
            index=features.index,
            name="label",
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            artifact_path = Path(temp_dir) / "BTCUSDT_15m.joblib"
            artifact = train_model(
                features, labels, artifact_path, "15m", CONFIG, symbol="BTCUSDT"
            )
            loaded = load_bars_from_artifact(artifact_path)
            prediction = predict_latest(loaded, {"15m": bars})

        self.assertIn(artifact["selected_model"], {"logistic_regression", "random_forest"})
        self.assertEqual(
            artifact["holdout_metrics"]["rows"], len(features) - int(len(features) * 0.85)
        )
        self.assertAlmostEqual(sum(prediction["probabilities"].values()), 1.0, places=6)
        self.assertEqual(prediction["symbol"], "BTCUSDT")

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
