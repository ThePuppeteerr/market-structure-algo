"""Local interactive chart viewer for the resampled cleaned price data."""

import json
from datetime import date, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import pandas as pd
import pyarrow.parquet as parquet
import streamlit as st
import streamlit.components.v1 as components

from data_pipeline import SESSION

ROOT = Path(__file__).resolve().parent
OUT_DIR = ROOT / "data" / "out"
CLEAN_DIR = ROOT / "data" / "clean"
TIMEFRAMES = ("1m", "5m", "15m", "1h", "4h", "1D", "1W", "1M", "1Y")
PRICE_COLUMNS = ("open", "high", "low", "close", "volume")
MAX_CHART_BARS = 100_000


def discover_datasets(
    directory: Path = OUT_DIR, clean_directory: Path = CLEAN_DIR
) -> dict[str, list[str]]:
    datasets: dict[str, list[str]] = {}
    if directory.is_dir():
        for path in directory.glob("*.csv"):
            symbol, separator, timeframe = path.stem.rpartition("_")
            if separator and symbol and timeframe in TIMEFRAMES:
                datasets.setdefault(symbol, []).append(timeframe)
    if clean_directory.is_dir():
        for path in clean_directory.glob("*_1m.parquet"):
            symbol = path.name[:-len("_1m.parquet")]
            if symbol and "1m" not in datasets.setdefault(symbol, []):
                datasets[symbol].append("1m")

    return {
        symbol: [timeframe for timeframe in TIMEFRAMES if timeframe in timeframes]
        for symbol, timeframes in sorted(datasets.items())
    }


def load_bars(path: Path) -> tuple[pd.DataFrame, str]:
    frame = pd.read_csv(path)
    if frame.empty or not frame.columns[0].startswith("time_"):
        raise ValueError(f"{path.name} must start with a time_<timezone> column.")

    missing_columns = set(PRICE_COLUMNS).difference(frame.columns)
    if missing_columns:
        raise ValueError(f"{path.name} is missing columns: {', '.join(sorted(missing_columns))}.")

    timezone = frame.columns[0][len("time_"):]
    local_times = pd.to_datetime(frame.iloc[:, 0], errors="coerce")
    if local_times.isna().any():
        raise ValueError(f"{path.name} contains invalid timestamps.")
    try:
        utc_times = local_times.dt.tz_localize(
            ZoneInfo(timezone), ambiguous=True, nonexistent="shift_forward"
        ).dt.tz_convert("UTC")
    except (TypeError, ValueError, ZoneInfoNotFoundError) as error:
        raise ValueError(f"{path.name} uses an unsupported timezone: {timezone}.") from error

    bars = frame.loc[:, PRICE_COLUMNS].apply(pd.to_numeric, errors="coerce")
    if bars.isna().any().any():
        raise ValueError(f"{path.name} contains missing or non-numeric price data.")

    bars.insert(0, "local_time", local_times)
    bars.insert(
        1, "timestamp",
        utc_times.astype("datetime64[ns, UTC]").astype("int64") // 1_000_000_000,
    )
    return bars.sort_values("timestamp").reset_index(drop=True), timezone


def _parquet_index_column(path: Path) -> tuple[parquet.ParquetFile, str]:
    parquet_file = parquet.ParquetFile(path)
    metadata = parquet_file.metadata.metadata or {}
    pandas_metadata = metadata.get(b"pandas")
    if pandas_metadata is None:
        raise ValueError(f"{path.name} does not contain a pandas timestamp index.")

    index_columns = json.loads(pandas_metadata).get("index_columns", [])
    timestamp_columns = [column for column in index_columns if isinstance(column, str)]
    if len(timestamp_columns) != 1:
        raise ValueError(f"{path.name} must contain one timestamp index.")
    return parquet_file, timestamp_columns[0]


def minute_date_bounds(path: Path, timezone: str) -> tuple[date, date]:
    parquet_file, index_column = _parquet_index_column(path)
    column_index = parquet_file.schema.names.index(index_column)
    minimum = None
    maximum = None
    for row_group_index in range(parquet_file.metadata.num_row_groups):
        statistics = parquet_file.metadata.row_group(row_group_index).column(column_index).statistics
        if statistics is None or not statistics.has_min_max:
            raise ValueError(f"{path.name} is missing timestamp statistics.")
        group_min = pd.Timestamp(statistics.min)
        group_max = pd.Timestamp(statistics.max)
        if group_min.tzinfo is None:
            group_min = group_min.tz_localize("UTC")
        if group_max.tzinfo is None:
            group_max = group_max.tz_localize("UTC")
        minimum = group_min if minimum is None else min(minimum, group_min)
        maximum = group_max if maximum is None else max(maximum, group_max)

    if minimum is None or maximum is None:
        raise ValueError(f"{path.name} contains no minute bars.")
    return minimum.tz_convert(timezone).date(), maximum.tz_convert(timezone).date()


def load_minute_bars(
    path: Path, timezone: str, start_date: date, end_date: date
) -> pd.DataFrame:
    _, index_column = _parquet_index_column(path)
    zone = ZoneInfo(timezone)
    start_utc = pd.Timestamp(start_date).tz_localize(zone).tz_convert("UTC")
    end_utc = (
        pd.Timestamp(end_date) + pd.Timedelta(days=1)
    ).tz_localize(zone).tz_convert("UTC")
    frame = pd.read_parquet(
        path,
        filters=[(index_column, ">=", start_utc), (index_column, "<", end_utc)],
    )
    if not isinstance(frame.index, pd.DatetimeIndex) or frame.index.tz is None:
        raise ValueError(f"{path.name} must have a timezone-aware timestamp index.")

    missing_columns = set(PRICE_COLUMNS).difference(frame.columns)
    if missing_columns:
        raise ValueError(f"{path.name} is missing columns: {', '.join(sorted(missing_columns))}.")
    bars = frame.loc[:, PRICE_COLUMNS].apply(pd.to_numeric, errors="coerce")
    if bars.isna().any().any():
        raise ValueError(f"{path.name} contains missing or non-numeric price data.")

    local_times = frame.index.tz_convert(timezone).tz_localize(None)
    utc_times = frame.index.tz_convert("UTC")
    bars.insert(0, "local_time", local_times)
    bars.insert(
        1, "timestamp",
        utc_times.astype("datetime64[ns, UTC]").astype("int64") // 1_000_000_000,
    )
    return bars.sort_values("timestamp").reset_index(drop=True)


@st.cache_data(show_spinner="Loading price history...")
def cached_load_bars(path: str, modified_ns: int) -> tuple[pd.DataFrame, str]:
    del modified_ns
    return load_bars(Path(path))


@st.cache_data(show_spinner="Loading minute date range...")
def cached_minute_date_bounds(
    path: str, modified_ns: int, timezone: str
) -> tuple[date, date]:
    del modified_ns
    return minute_date_bounds(Path(path), timezone)


@st.cache_data(show_spinner="Loading selected minute bars...")
def cached_load_minute_bars(
    path: str,
    modified_ns: int,
    timezone: str,
    start_date: date,
    end_date: date,
) -> pd.DataFrame:
    del modified_ns
    return load_minute_bars(Path(path), timezone, start_date, end_date)


def build_chart_html(
    bars: pd.DataFrame,
    timezone: str,
    timeframe: str,
    display: str,
    show_volume: bool,
    show_sma20: bool,
    show_sma50: bool,
) -> str:
    payload = json.dumps(
        bars[["timestamp", *PRICE_COLUMNS]].rename(columns={"timestamp": "time"})
        .to_dict(orient="records"),
        separators=(",", ":"),
        allow_nan=False,
    )
    template = r"""<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <script src="https://cdn.jsdelivr.net/npm/lightweight-charts@4.2.3/dist/lightweight-charts.standalone.production.js"></script>
  <style>
    * { box-sizing: border-box; }
    html, body { margin: 0; background: #0b1017; color: #cbd5e1; font: 12px -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; }
    #chart { width: 100%; height: 570px; }
    #legend { height: 28px; padding: 6px 12px 0; color: #8290a3; font-variant-numeric: tabular-nums; }
    #credit { text-align: right; padding: 5px 12px 0; color: #64748b; font-size: 10px; }
    #credit a { color: #94a3b8; text-decoration: none; }
  </style>
</head>
<body>
  <div id="legend"></div>
  <div id="chart"></div>
  <div id="credit">Interactive charts by <a href="https://www.tradingview.com/" target="_blank" rel="noreferrer">TradingView</a></div>
  <script>
    const bars = __DATA__;
    const barsByTime = new Map(bars.map((bar) => [bar.time, bar]));
    const chartHost = document.getElementById("chart");
    const legend = document.getElementById("legend");
    const zone = __TIMEZONE__;
    const intraday = __INTRADAY__;
    const showVolume = __SHOW_VOLUME__;
    const display = "__DISPLAY__";
    const showSma20 = __SMA20__;
    const showSma50 = __SMA50__;
    const green = "#22c55e";
    const red = "#ef5350";
    const number = (value) => Number(value).toLocaleString(undefined, { maximumFractionDigits: 8 });
    const dateFormatter = new Intl.DateTimeFormat(undefined, {
      timeZone: zone, year: "numeric", month: "short", day: "2-digit"
    });
    const intradayFormatter = new Intl.DateTimeFormat(undefined, {
      timeZone: zone, month: "short", day: "2-digit", hour: "2-digit", minute: "2-digit",
      hour12: false
    });
    const formatTime = (time) => {
      const date = new Date(Number(time) * 1000);
      return intraday ? intradayFormatter.format(date) : dateFormatter.format(date);
    };
    const chart = LightweightCharts.createChart(chartHost, {
      width: chartHost.clientWidth,
      height: chartHost.clientHeight,
      layout: { background: { type: "solid", color: "#0b1017" }, textColor: "#8290a3", fontSize: 11 },
      grid: { vertLines: { color: "#17212d" }, horzLines: { color: "#17212d" } },
      rightPriceScale: { borderColor: "#253142" },
      timeScale: {
        borderColor: "#253142", timeVisible: intraday, secondsVisible: false,
        tickMarkFormatter: (time) => formatTime(time)
      },
      localization: { timeFormatter: (time) => formatTime(time) },
      crosshair: { mode: LightweightCharts.CrosshairMode.Normal }
    });
    let priceSeries;
    if (display === "Candles") {
      priceSeries = chart.addCandlestickSeries({
        upColor: green, downColor: red, borderVisible: false,
        wickUpColor: green, wickDownColor: red, priceLineColor: "#f8fafc"
      });
      priceSeries.setData(bars);
    } else {
      priceSeries = chart.addLineSeries({ color: "#60a5fa", lineWidth: 2, priceLineColor: "#f8fafc" });
      priceSeries.setData(bars.map(({ time, close }) => ({ time, value: close })));
    }
    const addAverage = (windowSize, color, title) => {
      let total = 0;
      const points = [];
      bars.forEach((bar, index) => {
        total += bar.close;
        if (index >= windowSize) total -= bars[index - windowSize].close;
        if (index >= windowSize - 1) points.push({ time: bar.time, value: total / windowSize });
      });
      chart.addLineSeries({ color, lineWidth: 1, title, priceLineVisible: false, lastValueVisible: false })
        .setData(points);
    };
    if (showSma20) addAverage(20, "#fbbf24", "SMA 20");
    if (showSma50) addAverage(50, "#c084fc", "SMA 50");
    if (showVolume) {
      const volume = chart.addHistogramSeries({
        priceScaleId: "volume",
        priceFormat: { type: "volume" },
        lastValueVisible: false,
        priceLineVisible: false,
        base: 0
      });
      volume.priceScale().applyOptions({ scaleMargins: { top: 0.82, bottom: 0 } });
      volume.setData(bars.map((bar) => ({
        time: bar.time, value: bar.volume, color: bar.close >= bar.open ? "#22c55e55" : "#ef535055"
      })));
    }
    chart.subscribeCrosshairMove((param) => {
      const bar = param.seriesData.get(priceSeries);
      if (!bar || !param.time) return;
      const candle = barsByTime.get(Number(param.time));
      if (!candle) return;
      legend.textContent = `O ${number(candle.open)}   H ${number(candle.high)}   L ${number(candle.low)}   C ${number(candle.close)}   Vol ${number(candle.volume)}`;
    });
    if (bars.length) {
      const last = bars[bars.length - 1];
      legend.textContent = `O ${number(last.open)}   H ${number(last.high)}   L ${number(last.low)}   C ${number(last.close)}   Vol ${number(last.volume)}`;
    }
    chart.timeScale().fitContent();
    new ResizeObserver(() => chart.applyOptions({ width: chartHost.clientWidth }))
      .observe(chartHost);
  </script>
</body>
</html>"""
    replacements = {
        "__DATA__": payload,
        "__TIMEZONE__": json.dumps(timezone),
        "__INTRADAY__": json.dumps(timeframe not in ("1D", "1W", "1M", "1Y")),
        "__SHOW_VOLUME__": json.dumps(show_volume),
        "__DISPLAY__": display,
        "__SMA20__": json.dumps(show_sma20),
        "__SMA50__": json.dumps(show_sma50),
    }
    for placeholder, value in replacements.items():
        template = template.replace(placeholder, value)
    return template


def main() -> None:
    st.set_page_config(page_title="Market Structure Charts", page_icon="📈", layout="wide")
    st.markdown(
        """
        <style>
          .block-container { max-width: 1500px; padding-top: 2rem; }
          [data-testid="stMetric"] { background: #111923; border: 1px solid #202b39;
            border-radius: 8px; padding: 12px 16px; }
          [data-testid="stMetricValue"] { font-size: 1.25rem; }
        </style>
        """,
        unsafe_allow_html=True,
    )
    st.title("Market Structure Charts")
    st.caption("Interactive views of your cleaned, session-aligned OHLCV data.")

    datasets = discover_datasets()
    if not datasets:
        st.error(
            f"No cleaned chart data found in `{CLEAN_DIR}` or `{OUT_DIR}`. "
            "Run `python data_pipeline.py resample` first."
        )
        return

    with st.sidebar:
        st.header("Chart")
        symbol = st.selectbox("Instrument", list(datasets))
        timeframe = st.selectbox("Timeframe", datasets[symbol])

    is_minute = timeframe == "1m"
    path = (
        CLEAN_DIR / f"{symbol}_1m.parquet"
        if is_minute
        else OUT_DIR / f"{symbol}_{timeframe}.csv"
    )
    timezone = SESSION.get(symbol, ("UTC", 0, "W-MON"))[0]
    try:
        modified_ns = path.stat().st_mtime_ns
        if is_minute:
            start_available, end_available = cached_minute_date_bounds(
                str(path), modified_ns, timezone
            )
            default_start = max(start_available, end_available - timedelta(days=6))
            bars = None
        else:
            bars, timezone = cached_load_bars(str(path), modified_ns)
            if bars.empty:
                st.warning(f"{path.name} has no bars to display.")
                return
            start_available = bars["local_time"].iloc[0].date()
            end_available = bars["local_time"].iloc[-1].date()
            default_start = bars["local_time"].iloc[max(0, len(bars) - 5_000)].date()
    except (OSError, ValueError, pd.errors.ParserError) as error:
        st.error(f"Could not load {path.name}: {error}")
        return

    with st.sidebar:
        st.subheader("Display")
        display = st.selectbox("Style", ("Candles", "Line"))
        show_volume = st.checkbox("Volume", value=True)
        show_sma20 = st.checkbox("SMA 20", value=False)
        show_sma50 = st.checkbox("SMA 50", value=False)
        date_range = st.date_input(
            "Date range",
            value=(default_start, end_available),
            min_value=start_available,
            max_value=end_available,
            key=f"date_range_{symbol}_{timeframe}",
        )
        st.caption(f"Session timezone: `{timezone}`")

    if not isinstance(date_range, tuple) or len(date_range) != 2:
        st.info("Select both a start and end date to load the chart.")
        return
    start_date, end_date = date_range
    if start_date > end_date:
        st.error("The start date must be on or before the end date.")
        return

    try:
        if is_minute:
            selected = cached_load_minute_bars(
                str(path), modified_ns, timezone, start_date, end_date
            )
        else:
            selected = bars.loc[
                bars["local_time"].between(
                    pd.Timestamp(start_date),
                    pd.Timestamp(end_date) + pd.Timedelta(days=1) - pd.Timedelta(nanoseconds=1),
                )
            ]
    except (OSError, ValueError, pd.errors.ParserError) as error:
        st.error(f"Could not load {path.name}: {error}")
        return
    if selected.empty:
        st.warning("No bars fall within the selected dates.")
        return
    if len(selected) > MAX_CHART_BARS:
        st.error(
            f"The selected range contains {len(selected):,} bars; choose a narrower range "
            f"(maximum {MAX_CHART_BARS:,} per chart)."
        )
        return

    latest = selected.iloc[-1]
    first_close = selected.iloc[0]["close"]
    change = (latest["close"] / first_close - 1) * 100 if first_close else 0
    st.subheader(f"{symbol} · {timeframe}")
    metric_columns = st.columns(5)
    metric_columns[0].metric("Last close", f"{latest['close']:,.8g}", f"{change:+.2f}%")
    metric_columns[1].metric("Bars", f"{len(selected):,}")
    metric_columns[2].metric("High", f"{selected['high'].max():,.8g}")
    metric_columns[3].metric("Low", f"{selected['low'].min():,.8g}")
    metric_columns[4].metric("Volume", f"{latest['volume']:,.8g}")

    chart_html = build_chart_html(
        selected, timezone, timeframe, display, show_volume, show_sma20, show_sma50
    )
    components.html(chart_html, height=620, scrolling=False)


if __name__ == "__main__":
    main()
