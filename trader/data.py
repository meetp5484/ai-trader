"""Price feeds. Both return a DataFrame of CLOSED candles indexed by time,
with columns: open, high, low, close, volume."""
import logging
import time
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
    `symbol_suffix` is added to every symbol sent to MT5, for brokers that name them e.g. XAUUSDm.
    """

    def __init__(self, login: str, password: str, server: str, path: str | None = None, symbol_suffix: str = ""):
        import MetaTrader5 as mt5  # Windows only; imported here so demo mode works without it

        self.mt5 = mt5
        self.symbol_suffix = symbol_suffix or ""
        self._login = {"login": int(login), "password": password, "server": server}
        if path:
            self._login["path"] = path
        if not mt5.initialize(**self._login):
            error = mt5.last_error()
            hint = "Is the terminal installed and logged in?"
            if error[0] == -10005:  # IPC timeout: the terminal is running but not answering the Python API
                hint = ("The terminal did not answer. Close MetaTrader 5 completely (let any pending update install), "
                        "reopen it, wait until it is logged in, then try again.")
            raise RuntimeError(f"Could not connect to MT5: {error}. {hint}")

    def candles(self, symbol: str, timeframe: str, count: int) -> pd.DataFrame:
        name = self._select(symbol)
        # Position 0 is the candle still forming, so start at 1 to get closed candles only.
        rates = self.mt5.copy_rates_from_pos(name,self._timeframe(timeframe), 1, count)
        return self._to_frame(rates, symbol, timeframe)[COLUMNS]

    def history(self, symbol: str, timeframe: str, start: datetime, end: datetime) -> pd.DataFrame:
        """Candles between start and end, plus a 'spread' column (in price units) as recorded by the broker.

        MT5 only returns as many candles as Tools -> Options -> Charts -> "Max. bars in chart" allows.
        """
        name = self._select(symbol)
        rates = self.mt5.copy_rates_range(name, self._timeframe(timeframe), start, end)
        df = self._to_frame(rates, symbol, timeframe)
        df["spread"] = df["spread"] * self.mt5.symbol_info(name).point
        return df[COLUMNS + ["spread"]].iloc[:-1]  # the last candle may still be forming

    def _select(self, symbol: str) -> str:
        """Show the symbol in Market Watch and return its name at the broker (with the suffix)."""
        name = symbol + self.symbol_suffix
        if not self.mt5.symbol_select(name, True) and not (self.reconnect() and self.mt5.symbol_select(name, True)):
            error = self.mt5.last_error()
            if self.mt5.terminal_info() is None:
                raise RuntimeError(f"No connection to MT5 ({error}). Is the terminal open and logged in?")
            raise RuntimeError(
                f"Symbol {name} not found at your broker ({error}). If your broker names it e.g. {symbol}m, "
                "set MT5_SYMBOL_SUFFIX=m in .env"
            )
        return name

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


TV_INTERVALS = {"M1": "in_1_minute", "M5": "in_5_minute", "M15": "in_15_minute", "M30": "in_30_minute",
                "H1": "in_1_hour", "H4": "in_4_hour", "D1": "in_daily"}
TV_MAX_BARS = 5000


def to_server_time(utc: pd.DatetimeIndex | pd.Timestamp, server_timezone: str):
    """Turn UTC times into your broker's server time, without a time zone (like MT5 candle times).

    "NY+7" (the default) is what most MT5 brokers use: New York time + 7 hours, i.e. UTC+2 in winter and
    UTC+3 in summer, so each day starts at the 17:00 New York close. Any IANA name also works, e.g. "UTC".
    """
    if server_timezone.upper() == "NY+7":
        return utc.tz_convert("America/New_York").tz_localize(None) + pd.Timedelta(hours=7)
    return utc.tz_convert(server_timezone).tz_localize(None)


class TradingViewSource:
    """Candles from TradingView through the unofficial `tvdatafeed` library - works on Linux, e.g. a cloud server.

    It logs in like a browser (TV_USERNAME / TV_PASSWORD in .env). That is against TradingView's terms and
    can break when TradingView changes its site, so use a spare TradingView account.

    To keep the number of requests low, each symbol + timeframe is fetched again only once a new candle
    should have closed (H4 every 4 hours, not every 5 minutes), and at most every `idle_retry_minutes`
    while the market is closed. Times are converted to broker server time (`server_timezone`), so session
    rules and H4/D1 candles line up with what you see in MT5. TradingView has no spread, so backtests
    on this data use backtest.spread from config.yaml.
    """

    def __init__(self, username: str | None, password: str | None, symbols: dict | None = None,
                 exchange: str = "OANDA", server_timezone: str = "NY+7", idle_retry_minutes: int = 30,
                 retries: int = 3, retry_delay: float = 5, client_factory=None, clock=None):
        self.symbols = dict(symbols or {})
        self.exchange = exchange
        self.server_timezone = server_timezone
        self.idle_retry = pd.Timedelta(minutes=idle_retry_minutes)
        self.retries = retries
        self.retry_delay = retry_delay
        self._clock = clock or (lambda: pd.Timestamp.now(tz="UTC"))
        if client_factory is None:
            def client_factory():
                from tvDatafeed import TvDatafeed  # imported here so the bot runs without it on your PC

                return TvDatafeed(username, password)
            if not (username and password):
                log.warning("TV_USERNAME / TV_PASSWORD not set: TradingView data may be limited or delayed")
        self._client_factory = client_factory
        self._client = None
        # (symbol, timeframe) -> {"df": closed candles, "count": candles asked for, "next_fetch": server time}
        self._cache: dict[tuple[str, str], dict] = {}

    def ticker(self, symbol: str) -> str:
        """TradingView name for a symbol, e.g. XAUUSD -> OANDA:XAUUSD."""
        name = self.symbols.get(symbol) or symbol
        return name if ":" in name else f"{self.exchange}:{name}"

    def now(self) -> pd.Timestamp:
        """The current time in broker server time."""
        return to_server_time(self._clock(), self.server_timezone)

    def candles(self, symbol: str, timeframe: str, count: int) -> pd.DataFrame:
        key = (symbol, timeframe)
        now = self.now()
        cached = self._cache.get(key)
        if cached is None or now >= cached["next_fetch"] or count > cached["count"]:
            count_needed = max(count, cached["count"] if cached else 0)
            df = self._download(symbol, timeframe, count_needed)
            self._cache[key] = cached = {
                "df": df, "count": count_needed, "next_fetch": self._next_fetch(df.index[-1], timeframe, now),
            }
        return cached["df"].tail(count)[COLUMNS]

    def _next_fetch(self, last: pd.Timestamp, timeframe: str, now: pd.Timestamp) -> pd.Timestamp:
        """When to ask TradingView again: as soon as the candle after `last` (the newest closed one) has closed.
        If the newest candle is old (market closed, weekend), only every idle_retry_minutes."""
        step = pd.Timedelta(minutes=TIMEFRAME_MINUTES[timeframe])
        next_close = last + 2 * step
        if next_close > now:
            return next_close
        if now - (last + step) > 2 * step:
            return now + max(step, self.idle_retry)
        return now + step

    def history(self, symbol: str, timeframe: str, start: datetime, end: datetime) -> pd.DataFrame:
        """Candles between start and end (server time). TradingView gives at most 5,000 candles, counted from now."""
        bars = int((self.now() - pd.Timestamp(start)) / pd.Timedelta(minutes=TIMEFRAME_MINUTES[timeframe])) + 10
        df = self._download(symbol, timeframe, min(max(bars, 10), TV_MAX_BARS))
        if df.index[0] > pd.Timestamp(start):
            log.warning("TradingView has %s %s candles only from %s (max %d candles)",
                        symbol, timeframe, df.index[0], TV_MAX_BARS)
        return df[(df.index >= pd.Timestamp(start)) & (df.index <= pd.Timestamp(end))][COLUMNS]

    def _download(self, symbol: str, timeframe: str, n_bars: int) -> pd.DataFrame:
        """Closed candles from TradingView, in server time. Retries, then logs in again, before giving up."""
        if timeframe not in TV_INTERVALS:
            raise ValueError(f"Timeframe {timeframe} is not supported with TradingView (use {', '.join(TV_INTERVALS)})")
        ticker = self.ticker(symbol)
        error = None
        for attempt in range(1, self.retries + 1):
            try:
                client = self._connect()
                interval = self._interval(timeframe)
                raw = client.get_hist(ticker, self.exchange, interval, n_bars=min(n_bars + 1, TV_MAX_BARS))
                self._close_socket(client)
                if raw is None or len(raw) == 0:
                    raise RuntimeError("TradingView sent no data")
                return self._closed_only(raw, timeframe)
            except Exception as e:
                error = e
                log.warning("TradingView %s %s failed (attempt %d of %d): %s", ticker, timeframe, attempt, self.retries, e)
                self._client = None  # log in again next time
                if attempt < self.retries:
                    time.sleep(self.retry_delay)
        raise RuntimeError(f"No {timeframe} candles for {symbol} ({ticker}) from TradingView: {error}. "
                           "Check the symbol name in tradingview.symbols and your TV login.")

    def _connect(self):
        if self._client is None:
            self._client = self._client_factory()
        return self._client

    @staticmethod
    def _interval(timeframe: str):
        try:
            from tvDatafeed import Interval
        except ImportError:  # tests use a fake client
            return TV_INTERVALS[timeframe]
        return getattr(Interval, TV_INTERVALS[timeframe])

    @staticmethod
    def _close_socket(client) -> None:
        ws = getattr(client, "ws", None)  # tvdatafeed opens a new websocket per request and never closes it
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass

    def _closed_only(self, raw: pd.DataFrame, timeframe: str) -> pd.DataFrame:
        # tvdatafeed gives naive times in this computer's local time zone. A plain datetime's .timestamp() reads
        # them as local time (pandas would read them as UTC), which turns them back into UTC.
        utc = pd.to_datetime([pd.Timestamp(t).to_pydatetime().timestamp() for t in raw.index], unit="s", utc=True)
        df = raw[["open", "high", "low", "close", "volume"]].astype(float).copy()
        df.index = pd.DatetimeIndex(to_server_time(utc, self.server_timezone), name="time")
        df = df[~df.index.duplicated(keep="last")].sort_index()
        step = pd.Timedelta(minutes=TIMEFRAME_MINUTES[timeframe])
        if len(df) and df.index[-1] + step > self.now():
            df = df.iloc[:-1]  # still forming
        if df.empty:
            raise RuntimeError("TradingView sent no closed candles")
        return df

    def close(self) -> None:
        self._client = None
