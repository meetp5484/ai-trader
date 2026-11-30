"""Price feeds. Both return a DataFrame of CLOSED candles indexed by time,
with columns: open, high, low, close, volume."""
import logging
import zlib
from datetime import datetime, timedelta

import numpy as np
import pandas as pd

log = logging.getLogger("data")

TIMEFRAME_MINUTES = {"M1": 1, "M5": 5, "M15": 15, "M30": 30, "H1": 60, "H4": 240, "D1": 1440}
COLUMNS = ["open", "high", "low", "close", "volume"]


class MT5Source:
    """Real candles from the MetaTrader 5 terminal running on this PC.

    Note: MT5 candle times are in your broker's server time zone, not your local time.
    """

    def __init__(self, login: str, password: str, server: str, path: str | None = None):
        import MetaTrader5 as mt5  # Windows only; imported here so demo mode works without it

        self.mt5 = mt5
        self._login = {"login": int(login), "password": password, "server": server}
        if path:
            self._login["path"] = path
        if not mt5.initialize(**self._login):
            raise RuntimeError(f"Could not connect to MT5: {mt5.last_error()}. Is the terminal installed and logged in?")

    def candles(self, symbol: str, timeframe: str, count: int) -> pd.DataFrame:
        self._select(symbol)
        # Position 0 is the candle still forming, so start at 1 to get closed candles only.
        rates = self.mt5.copy_rates_from_pos(symbol, self._timeframe(timeframe), 1, count)
        return self._to_frame(rates, symbol, timeframe)[COLUMNS]

    def history(self, symbol: str, timeframe: str, start: datetime, end: datetime) -> pd.DataFrame:
        """Candles between start and end, plus a 'spread' column (in price units) as recorded by the broker.

        MT5 only returns as many candles as Tools -> Options -> Charts -> "Max. bars in chart" allows.
        """
        self._select(symbol)
        rates = self.mt5.copy_rates_range(symbol, self._timeframe(timeframe), start, end)
        df = self._to_frame(rates, symbol, timeframe)
        df["spread"] = df["spread"] * self.mt5.symbol_info(symbol).point
        return df[COLUMNS + ["spread"]].iloc[:-1]  # the last candle may still be forming

    def _select(self, symbol: str) -> None:
        if not self.mt5.symbol_select(symbol, True) and not (self.reconnect() and self.mt5.symbol_select(symbol, True)):
            error = self.mt5.last_error()
            if self.mt5.terminal_info() is None:
                raise RuntimeError(f"No connection to MT5 ({error}). Is the terminal open and logged in?")
            raise RuntimeError(f"Symbol {symbol} not found at your broker ({error}); it may use a suffix like {symbol}m")

    def reconnect(self) -> bool:
        """Connect again, e.g. after MT5 was closed or restarted while the bot was running."""
        log.warning("Lost the link to MT5 (%s) - reconnecting", self.mt5.last_error())
        self.mt5.shutdown()
        if self.mt5.initialize(**self._login):
            log.info("Reconnected to MT5")
            return True
        log.error("Could not reconnect to MT5: %s. Is the terminal open and logged in?", self.mt5.last_error())
        return False

    def _timeframe(self, timeframe: str) -> int:
        return getattr(self.mt5, f"TIMEFRAME_{timeframe}")

    def _to_frame(self, rates, symbol: str, timeframe: str) -> pd.DataFrame:
        if rates is None or len(rates) == 0:
            raise RuntimeError(f"No {timeframe} candles for {symbol}: {self.mt5.last_error()}")
        df = pd.DataFrame(rates)
        df["time"] = pd.to_datetime(df["time"], unit="s")
        return df.set_index("time").rename(columns={"tick_volume": "volume"})

    def close(self) -> None:
        self.mt5.shutdown()


class DemoSource:
    """Fake but realistic-looking candles, for testing without MT5.

    The series is a random walk with slow trend waves, seeded per symbol, so
    every timeframe is built from the same M5 candles and stays consistent.
    """

    BASE_PRICES = {"XAUUSD": 2650.0, "EURUSD": 1.0850, "GBPUSD": 1.2700, "USDJPY": 150.0, "BTCUSD": 65000.0}

    def __init__(self, now: datetime | None = None, history_days: int = 30):
        self._now = now  # fixed "now" for tests; None = real clock
        self._start = (now or datetime.now()).replace(minute=0, second=0, microsecond=0) - timedelta(days=history_days)

    def candles(self, symbol: str, timeframe: str, count: int) -> pd.DataFrame:
        end = pd.Timestamp(self._now or datetime.now()).floor(f"{TIMEFRAME_MINUTES[timeframe]}min")
        return self._frame(symbol, timeframe, end).tail(count)

    def history(self, symbol: str, timeframe: str, start: datetime, end: datetime) -> pd.DataFrame:
        end = pd.Timestamp(end).floor(f"{TIMEFRAME_MINUTES[timeframe]}min")
        df = self._frame(symbol, timeframe, end)
        return df[df.index >= pd.Timestamp(start)]

    def _frame(self, symbol: str, timeframe: str, end: pd.Timestamp) -> pd.DataFrame:
        """All closed candles of `timeframe` up to `end` (the end of the last closed candle)."""
        m5 = self._m5_series(symbol, end)
        if timeframe == "M5":
            return m5
        agg = {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}
        return m5.resample(f"{TIMEFRAME_MINUTES[timeframe]}min", label="left", closed="left").agg(agg).dropna()

    def _m5_series(self, symbol: str, end: pd.Timestamp) -> pd.DataFrame:
        n = int((end - pd.Timestamp(self._start)) / pd.Timedelta(minutes=5))
        base = self.BASE_PRICES.get(symbol, 100.0)
        vol = base * 0.0008
        rng = np.random.default_rng(zlib.crc32(symbol.encode()))
        # One row of random numbers per candle, so earlier candles never change as time moves on.
        noise = rng.normal(size=(n, 3))
        i = np.arange(n)
        drift = 0.25 * vol * np.sin(i / 160 + 1.3) + 0.15 * vol * np.sin(i / 47)
        close = base + np.cumsum(drift + vol * noise[:, 0])
        open_ = np.concatenate([[base], close[:-1]])
        high = np.maximum(open_, close) + np.abs(noise[:, 1]) * vol * 0.6
        low = np.minimum(open_, close) - np.abs(noise[:, 2]) * vol * 0.6
        volume = (100 + np.abs(noise[:, 0]) * 400).round()
        index = pd.date_range(self._start, periods=n, freq="5min", name="time")
        return pd.DataFrame({"open": open_, "high": high, "low": low, "close": close, "volume": volume}, index=index)

    def close(self) -> None:
        pass
