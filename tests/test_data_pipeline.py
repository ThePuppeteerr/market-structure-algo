import lzma
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from unittest import mock

import numpy as np
import pandas as pd
import requests

import data_pipeline


class DukascopyTests(unittest.TestCase):
    def test_month_retry_reuses_successful_day_checkpoints(self):
        retried_day = date(2024, 1, 3)
        with tempfile.TemporaryDirectory() as temp_dir:
            staging_dir = Path(temp_dir)
            first_attempts = []

            def first_attempt(session, feed, day, scale):
                first_attempts.append(day)
                if day == retried_day:
                    raise requests.Timeout("temporary outage")
                return self._day_frame(day)

            with mock.patch.object(data_pipeline, "_duka_day", side_effect=first_attempt):
                first_df, failed = data_pipeline._duka_month(
                    None, "XAUUSD", "XAUUSD", 2024, 1, staging_dir
                )

            self.assertEqual(len(failed), 1)
            self.assertEqual(len(first_df), 26)
            self.assertIn(retried_day, first_attempts)

            retry_attempts = []

            def retry(session, feed, day, scale):
                retry_attempts.append(day)
                return self._day_frame(day)

            with mock.patch.object(data_pipeline, "_duka_day", side_effect=retry):
                complete_df, failed = data_pipeline._duka_month(
                    None, "XAUUSD", "XAUUSD", 2024, 1, staging_dir
                )

            self.assertEqual(failed, [])
            self.assertEqual(retry_attempts, [retried_day])
            self.assertEqual(len(complete_df), 27)

    def test_day_rejects_trailing_partial_record(self):
        record = np.zeros(1, dtype=data_pipeline.DUKA_REC).tobytes() + b"x"

        class Response:
            status_code = 200
            content = lzma.compress(record)

            @staticmethod
            def raise_for_status():
                pass

        class Session:
            @staticmethod
            def get(url, timeout):
                return Response()

        with mock.patch.object(data_pipeline.time, "sleep"):
            with self.assertRaisesRegex(ValueError, "truncated Dukascopy record"):
                data_pipeline._duka_day(Session(), "XAUUSD", date(2024, 1, 2), 3)

    def test_partial_current_day_is_refetched_after_utc_day_rollover(self):
        class DayOne(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2024, 1, 3, tzinfo=timezone.utc)

        class DayTwo(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2024, 1, 4, tzinfo=timezone.utc)

        with tempfile.TemporaryDirectory() as temp_dir:
            staging_dir = Path(temp_dir)
            day_one_calls = []
            with mock.patch.object(data_pipeline, "datetime", DayOne), mock.patch.object(
                data_pipeline, "_duka_day",
                side_effect=lambda session, feed, day, scale: (
                    day_one_calls.append(day) or self._day_frame(day)
                ),
            ):
                data_pipeline._duka_month(None, "XAUUSD", "XAUUSD", 2024, 1, staging_dir)

            self.assertTrue((staging_dir / "2024-01-03.current").exists())
            self.assertFalse((staging_dir / "2024-01-03.done").exists())

            day_two_calls = []
            with mock.patch.object(data_pipeline, "datetime", DayTwo), mock.patch.object(
                data_pipeline, "_duka_day",
                side_effect=lambda session, feed, day, scale: (
                    day_two_calls.append(day) or self._day_frame(day)
                ),
            ):
                data_pipeline._duka_month(None, "XAUUSD", "XAUUSD", 2024, 1, staging_dir)

            self.assertEqual(day_two_calls, [date(2024, 1, 3), date(2024, 1, 4)])
            self.assertTrue((staging_dir / "2024-01-03.done").exists())
            self.assertFalse((staging_dir / "2024-01-03.current").exists())

    @staticmethod
    def _day_frame(day):
        return pd.DataFrame(
            {"open": [1.0], "high": [1.0], "low": [1.0], "close": [1.0], "volume": [1.0]},
            index=pd.DatetimeIndex([pd.Timestamp(day, tz="UTC")]),
        )


if __name__ == "__main__":
    unittest.main()
