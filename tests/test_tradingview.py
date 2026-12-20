"""TradingView data source (no network: a fake tvdatafeed client) and the cloud wiring in main.py / config."""
import sys
from datetime import datetime
from pathlib import Path

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import main  # noqa: E402
from trader.config import load_config  # noqa: E402
from trader.data import TradingViewSource, to_server_time  # noqa: E402


class FakeTV:
    """Stands in for trader.tvdatafeed.TvDatafeed: candles up to `now`, the last one still forming, with naive
    LOCAL times like the real library (datetime.fromtimestamp)."""

    def __init__(self, clock, fail_times=0):
        self.clock = clock
        self.calls = []
        self.fail_times = fail_times
        self.data_until = None  # set to freeze the data (market closed)

    def get_hist(self, symbol, exchange, interval, n_bars):
        self.calls.append((symbol, interval, n_bars))
        if self.fail_times:
            self.fail_times -= 1
            raise ConnectionError("websocket closed")
        minutes = {"in_5_minute": 5, "in_15_minute": 15, "in_1_hour": 60, "in_4_hour": 240}[interval.name]
        now = self.data_until or self.clock()
        last = now.floor(f"{minutes}min")  # the forming candle
        starts = pd.date_range(end=last, periods=n_bars, freq=f"{minutes}min")
        index = [datetime.fromtimestamp(t.timestamp()) for t in starts]
        close = [2650.0 + i for i in range(n_bars)]
        df = pd.DataFrame({"symbol": symbol, "open": close, "high": [c + 1 for c in close],
                           "low": [c - 1 for c in close], "close": close, "volume": 100.0}, index=index)
        df.index.name = "datetime"
        return df


class Clock:
    def __init__(self, utc: str):
        self.now = pd.Timestamp(utc, tz="UTC")

    def __call__(self):
        return self.now

    def advance(self, **kw):
        self.now += pd.Timedelta(**kw)


def make(clock, **kw):
    fake = FakeTV(clock, kw.pop("fail_times", 0))
    src = TradingViewSource("u", "p", symbols={"XAUUSD": "OANDA:XAUUSD"}, client_factory=lambda: fake,
                            clock=clock, retry_delay=0, **kw)
    return src, fake


def test_server_time_follows_new_york_close():
    winter = to_server_time(pd.Timestamp("2026-12-17 12:00", tz="UTC"), "NY+7")
    summer = to_server_time(pd.Timestamp("2026-07-15 12:00", tz="UTC"), "NY+7")
    assert winter == pd.Timestamp("2026-12-17 14:00")  # UTC+2
    assert summer == pd.Timestamp("2026-07-15 15:00")  # UTC+3
    assert to_server_time(pd.Timestamp("2026-12-17 12:00", tz="UTC"), "UTC") == pd.Timestamp("2026-12-17 12:00")


def test_symbol_names():
    src, _ = make(Clock("2026-12-17 12:00:05"))
    assert src.ticker("XAUUSD") == "OANDA:XAUUSD"
    assert src.ticker("EURUSD") == "OANDA:EURUSD"  # default exchange
    src.symbols["US30"] = "CAPITALCOM:US30"
    assert src.ticker("US30") == "CAPITALCOM:US30"


def test_candles_are_closed_in_server_time():
    clock = Clock("2026-12-17 12:00:05")  # 14:00:05 server time; the 14:00 candle is still forming
    src, fake = make(clock)
    df = src.candles("XAUUSD", "M5", 50)
    assert len(df) == 50
    assert list(df.columns) == ["open", "high", "low", "close", "volume"]
    assert df.index[-1] == pd.Timestamp("2026-12-17 13:55")  # last CLOSED candle, server time
    assert fake.calls[0][0] == "OANDA:XAUUSD"


def test_fetches_again_only_after_a_new_candle_closes():
    clock = Clock("2026-12-17 12:00:05")
    src, fake = make(clock)
    src.candles("XAUUSD", "H4", 200)
    src.candles("XAUUSD", "M5", 200)
    assert len(fake.calls) == 2
    clock.advance(minutes=5)  # next M5 candle closed, H4 not yet
    src.candles("XAUUSD", "H4", 200)
    m5 = src.candles("XAUUSD", "M5", 200)
    assert len(fake.calls) == 3
    assert m5.index[-1] == pd.Timestamp("2026-12-17 14:00")
    src.candles("XAUUSD", "M5", 200)  # same cycle again (e.g. the trade manager): cached
    assert len(fake.calls) == 3
    src.candles("XAUUSD", "M5", 500)  # more candles than cached: fetched
    assert len(fake.calls) == 4


def test_market_closed_waits_instead_of_polling():
    clock = Clock("2026-12-17 12:00:05")
    src, fake = make(clock)
    src.candles("XAUUSD", "M5", 10)
    fake.data_until = clock.now  # no new candles from now on (market closed)
    clock.advance(hours=2)
    src.candles("XAUUSD", "M5", 10)
    assert len(fake.calls) == 2
    clock.advance(minutes=10)
    src.candles("XAUUSD", "M5", 10)
    assert len(fake.calls) == 2  # waits idle_retry_minutes (30)
    clock.advance(minutes=25)
    src.candles("XAUUSD", "M5", 10)
    assert len(fake.calls) == 3


def test_retries_then_succeeds():
    src, fake = make(Clock("2026-12-17 12:00:05"), fail_times=2)
    assert len(src.candles("XAUUSD", "M15", 20)) == 20
    assert len(fake.calls) == 3


def test_gives_up_with_a_clear_error():
    src, _ = make(Clock("2026-12-17 12:00:05"), fail_times=5)
    with pytest.raises(RuntimeError, match="OANDA:XAUUSD"):
        src.candles("XAUUSD", "M5", 20)


def test_history_range():
    src, _ = make(Clock("2026-12-17 12:00:05"))
    df = src.history("XAUUSD", "H1", datetime(2026, 12, 15), datetime(2026, 12, 16))
    assert df.index[0] == pd.Timestamp("2026-12-15 00:00")
    assert df.index[-1] == pd.Timestamp("2026-12-16 00:00")


def test_unknown_timeframe():
    src, _ = make(Clock("2026-12-17 12:00:05"))
    with pytest.raises(ValueError):
        src.candles("XAUUSD", "W1", 10)


# --- wiring -------------------------------------------------------------------------------------------

def test_cloud_config_extends_the_main_config():
    base = load_config()
    cloud = load_config(main.ROOT / "config.cloud.yaml")
    assert cloud["data_source"] == "tradingview"
    assert cloud["notify"]["channel"] == "telegram"
    assert cloud["execution"]["mode"] == "off"
    # Everything else, including your strategies, comes from config.yaml / rules.yaml.
    assert cloud["symbols"] == base["symbols"]
    assert cloud["risk"] == base["risk"]
    assert cloud["rules"] == base["rules"]
    assert cloud["execution"]["poll_seconds"] == base["execution"]["poll_seconds"]


def test_make_source_tradingview(monkeypatch):
    monkeypatch.setenv("TV_USERNAME", "u")
    monkeypatch.setenv("TV_PASSWORD", "p")
    cfg = {"data_source": "tradingview", "tradingview": {"exchange": "FX", "symbols": {"XAUUSD": "OANDA:XAUUSD"}}}
    src = main.make_source(cfg)
    assert isinstance(src, TradingViewSource)
    assert src.ticker("XAUUSD") == "OANDA:XAUUSD"
    assert src.ticker("EURUSD") == "FX:EURUSD"


@pytest.mark.parametrize("value, expected", [(False, "off"), ("off", "off"), ("Approval", "approval"), ("auto", "auto")])
def test_execution_mode_reads_yaml_off(value, expected):
    cfg = {"data_source": "mt5", "execution": {"mode": value}}
    assert main.execution_mode(cfg) == expected
    assert cfg["execution"]["mode"] == expected  # the executor reads the cleaned value


def test_tradingview_is_always_signals_only():
    cfg = {"data_source": "tradingview", "execution": {"mode": "auto"}}
    assert main.execution_mode(cfg) == "off"


def test_bad_mode_is_refused():
    with pytest.raises(SystemExit):
        main.execution_mode({"data_source": "mt5", "execution": {"mode": "yes"}})
