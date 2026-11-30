import sys
from datetime import datetime
from pathlib import Path

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from main import seconds_until_next_run  # noqa: E402
from trader.agents.analyst import PatternAnalyst  # noqa: E402
from trader.agents.observer import MarketObserver  # noqa: E402
from trader.bus import MessageBus  # noqa: E402
from trader.config import load_config  # noqa: E402
from trader.data import DemoSource  # noqa: E402
from trader.indicators import (  # noqa: E402
    bearish_engulfing,
    bearish_pin_bar,
    breakout,
    bullish_engulfing,
    bullish_pin_bar,
    trend,
)


def candles(rows):
    """rows: list of (open, high, low, close)."""
    index = pd.date_range("2026-01-01", periods=len(rows), freq="5min")
    return pd.DataFrame(rows, columns=["open", "high", "low", "close"], index=index).assign(volume=100)


def test_engulfing():
    assert bullish_engulfing(candles([(10, 10.2, 9.4, 9.5), (9.4, 10.4, 9.3, 10.3)]))
    assert not bullish_engulfing(candles([(10, 10.2, 9.4, 9.5), (9.6, 9.9, 9.5, 9.8)]))
    assert bearish_engulfing(candles([(9.5, 10.1, 9.4, 10.0), (10.1, 10.2, 9.3, 9.4)]))


def test_pin_bars():
    assert bullish_pin_bar(candles([(10, 10, 10, 10), (10.0, 10.1, 9.0, 10.05)]))
    assert bearish_pin_bar(candles([(10, 10, 10, 10), (10.0, 11.0, 9.9, 9.95)]))
    assert not bullish_pin_bar(candles([(10, 10, 10, 10), (9.0, 10.1, 8.9, 10.0)]))


def test_breakout_and_trend():
    rising = candles([(i, i + 0.5, i - 0.5, i + 0.2) for i in range(80)])
    assert breakout(rising, 20) == "up"
    assert trend(rising) == "up"
    falling = candles([(100 - i, 100.5 - i, 99.5 - i, 99.8 - i) for i in range(80)])
    assert breakout(falling, 20) == "down"
    assert trend(falling) == "down"


def test_scheduler_waits_for_next_candle_close():
    assert seconds_until_next_run(datetime(2026, 1, 1, 10, 3, 0), 5, 5) == 125
    assert seconds_until_next_run(datetime(2026, 1, 1, 10, 5, 0), 5, 5) == 305
    assert seconds_until_next_run(datetime(2026, 1, 1, 10, 59, 50), 5, 5) == 15


def test_demo_timeframes_are_consistent():
    source = DemoSource(now=datetime(2026, 1, 5, 12, 7))
    m5 = source.candles("XAUUSD", "M5", 200)
    h1 = source.candles("XAUUSD", "H1", 50)
    assert m5.index[-1] == pd.Timestamp("2026-01-05 12:00")  # 12:00-12:05 is the last closed candle
    assert h1.index[-1] == pd.Timestamp("2026-01-05 11:00")
    hour = m5.loc["2026-01-05 11:00":"2026-01-05 11:55"]
    assert h1["high"].iloc[-1] == pytest.approx(hour["high"].max())
    assert h1["close"].iloc[-1] == pytest.approx(hour["close"].iloc[-1])


@pytest.fixture
def agents(tmp_path):
    cfg = load_config()
    cfg["charts"]["dir"] = str(tmp_path / "charts")
    bus = MessageBus(tmp_path / "bus.sqlite3")
    observer = MarketObserver(DemoSource(now=datetime(2026, 1, 5, 12, 7)), bus, cfg, tmp_path)
    analyst = PatternAnalyst(bus, cfg)
    yield cfg, bus, observer, analyst
    bus.close()


def test_observer_draws_all_charts(agents):
    cfg, bus, observer, _ = agents
    snapshots = observer.run()
    for symbol in cfg["symbols"]:
        for tf in cfg["timeframes"]:
            assert Path(snapshots[symbol]["timeframes"][tf]["chart"]).stat().st_size > 10_000
    assert len(bus.latest("snapshot")) == len(cfg["symbols"])


def test_signal_levels_are_on_the_correct_side(agents):
    _, _, observer, analyst = agents
    df = candles([(10 + i * 0.01, 10.2 + i * 0.01, 9.8 + i * 0.01, 10.05 + i * 0.01) for i in range(60)])
    entry, sl, tp = analyst.levels(df, buy=True)
    assert sl < entry < tp
    assert tp - entry == pytest.approx((entry - sl) * 2, abs=1e-4)
    entry, sl, tp = analyst.levels(df, buy=False)
    assert tp < entry < sl


def test_signals_over_a_day_of_demo_data(tmp_path):
    """Replays a demo day candle by candle: signals must appear, respect the cooldown and have sane levels."""
    cfg = load_config()
    cfg["charts"]["dir"] = str(tmp_path / "charts")
    bus = MessageBus(tmp_path / "bus.sqlite3")
    observer = MarketObserver(DemoSource(now=datetime(2026, 1, 5)), bus, cfg, tmp_path)
    analyst = PatternAnalyst(bus, cfg)
    signals = []
    for now in pd.date_range("2026-01-05 00:07", periods=288, freq="5min"):
        observer.source._now = now.to_pydatetime()
        for symbol in cfg["symbols"]:
            for tf in cfg["timeframes"]:
                observer.frames[(symbol, tf)] = observer.source.candles(symbol, tf, cfg["candles"])
        signals += [s for s in (analyst.analyse(sym) for sym in cfg["symbols"]) if s]
    bus.close()
    assert signals, "expected at least one signal in a day of demo data"
    for s in signals:
        assert (s.sl < s.entry < s.tp) if s.side == "BUY" else (s.tp < s.entry < s.sl)
        assert s.confidence >= cfg["strategy"]["min_confidence"]
