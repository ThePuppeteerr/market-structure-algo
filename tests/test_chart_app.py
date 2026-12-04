import tempfile
import unittest
from pathlib import Path

import pandas as pd

from chart_app import discover_datasets, load_bars, load_minute_bars, minute_date_bounds


class ChartAppTests(unittest.TestCase):
    def test_discovers_only_supported_symbol_timeframe_files(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            directory = Path(temp_dir)
            clean_directory = directory / "clean"
            clean_directory.mkdir()
            (directory / "BTCUSDT_1h.csv").touch()
            (directory / "BTCUSDT_2h.csv").touch()
            (directory / "GBP_USD_1D.csv").touch()
            (clean_directory / "BTCUSDT_1m.parquet").touch()

            self.assertEqual(
                discover_datasets(directory, clean_directory),
                {"BTCUSDT": ["1m", "1h"], "GBP_USD": ["1D"]},
            )

    def test_loads_session_time_as_utc_for_charting(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "XAUUSD_1h.csv"
            pd.DataFrame(
                {
                    "time_America/New_York": ["2024-01-02 17:00:00"],
                    "open": [2000],
                    "high": [2002],
                    "low": [1999],
                    "close": [2001],
                    "volume": [12],
                }
            ).to_csv(path, index=False)

            bars, timezone = load_bars(path)

            self.assertEqual(timezone, "America/New_York")
            self.assertEqual(
                pd.to_datetime(bars.loc[0, "timestamp"], unit="s", utc=True),
                pd.Timestamp("2024-01-02 22:00:00", tz="UTC"),
            )
            self.assertEqual(bars.loc[0, "close"], 2001)

    def test_rejects_missing_ohlcv_columns(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "BTCUSDT_1D.csv"
            pd.DataFrame(
                {"time_UTC": ["2024-01-01"], "open": [10], "close": [11]}
            ).to_csv(path, index=False)

            with self.assertRaisesRegex(ValueError, "missing columns"):
                load_bars(path)

    def test_loads_minute_bars_only_within_the_local_session_date_range(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "XAUUSD_1m.parquet"
            index = pd.DatetimeIndex(
                [
                    "2024-01-02 22:00:00+00:00",
                    "2024-01-03 04:59:00+00:00",
                    "2024-01-03 05:00:00+00:00",
                ],
                name="t",
            )
            frame = pd.DataFrame(
                {
                    "open": [1, 2, 3],
                    "high": [1, 2, 3],
                    "low": [1, 2, 3],
                    "close": [1, 2, 3],
                    "volume": [1, 2, 3],
                },
                index=index,
            )
            frame.to_parquet(path)

            bounds = minute_date_bounds(path, "America/New_York")
            bars = load_minute_bars(
                path, "America/New_York", pd.Timestamp("2024-01-02").date(),
                pd.Timestamp("2024-01-02").date(),
            )

            self.assertEqual(bounds, (pd.Timestamp("2024-01-02").date(), pd.Timestamp("2024-01-03").date()))
            self.assertEqual(len(bars), 2)
            self.assertEqual(bars.loc[0, "timestamp"], 1704232800)
            self.assertEqual(bars.loc[0, "local_time"], pd.Timestamp("2024-01-02 17:00:00"))


if __name__ == "__main__":
    unittest.main()
