import copy
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from trader.agents.analyst import PatternAnalyst  # noqa: E402
from trader.bus import MessageBus  # noqa: E402
from trader.config import load_config  # noqa: E402
from trader.rules import clock_minutes, load_strategies, session_range_breakout  # noqa: E402

P = {"start": "03:05", "end": "06:05", "last_entry": "15:00"}


def day_m5(until="07:00", spikes=None, day="2026-12-15"):
    """M5 candles from 00:00 to `until` (open times): flat at 2000 +-1 (range 1999-2001), with {time: close} overrides."""
    index = pd.date_range(f"{day} 00:00", f"{day} {until}", freq="5min")
    close = np.full(len(index), 2000.0)
    df = pd.DataFrame({"open": close, "high": close + 1, "low": close - 1, "close": close, "volume": 100.0}, index=index)
    for t, c in (spikes or {}).items():
        ts = pd.Timestamp(f"{day} {t}")
        df.loc[ts, ["close", "high"]] = [c, max(c, df.loc[ts, "high"])]
        df.loc[ts, "low"] = min(c, df.loc[ts, "low"])
    return df


def test_clock_minutes():
    assert clock_minutes("03:05") == 185 and clock_minutes("18:55") == 1135
    with pytest.raises(ValueError):
        clock_minutes("25:00")


def test_first_close_above_the_range_is_a_buy():
    df = day_m5("07:00", {"07:00": 2003})
    ok, reason = session_range_breakout(df, True, P, {})
    assert ok and "03:05-06:05 range high 2001" in reason
    assert not session_range_breakout(df, False, P, {})[0]


def test_only_the_first_break_counts():
    df = day_m5("07:30", {"07:00": 2003, "07:30": 2004})
    assert not session_range_breakout(df, True, P, {})[0]  # 07:00 already broke out


def test_first_close_below_is_a_sell():
    df = day_m5("06:30", {"06:30": 1997})
    assert session_range_breakout(df, False, P, {})[0]


def test_moves_inside_the_range_or_too_late_do_not_count():
    assert not session_range_breakout(day_m5("05:00", {"05:00": 2010}), True, P, {})[0]  # still inside the range time
    late = day_m5("15:10", {"15:10": 2010})
    assert not session_range_breakout(late, True, P, {})[0]  # after last_entry
    tail = day_m5("07:00", {"07:00": 2003}).loc["2026-12-15 04:00":]
    assert not session_range_breakout(tail, True, P, {})[0]  # candles do not reach back to 03:05


def test_a_too_wide_range_is_skipped():
    df = day_m5("07:00", {"04:00": 2030, "07:00": 2040})  # range 1999-2031 = 1.6% of price
    ok, reason = session_range_breakout(df, True, P, {"sl_percent": 1.0})
    assert not ok and "skipped" in reason
    assert session_range_breakout(df, True, P, {})[0]  # no limit set


class Observer:
    name = "observer"

    def __init__(self, df):
        self.df = df

    def answer(self, question, symbol, timeframe=None):
        return {} if question == "charts" else self.df


def strategy_cfg(cfg):
    cfg = copy.deepcopy(cfg)
    for st in cfg["rules"]["strategies"]:
        st["enabled"] = st["name"] == "gold_range_breakout"
    return cfg


def test_strategy_is_on_and_loads():
    cfg = load_config()
    assert "gold_range_breakout" in [s.name for s in load_strategies(cfg)]
    (st,) = load_strategies(strategy_cfg(cfg))
    assert st.close_at == "18:55" and st.levels["sl_percent"] == 1.0 and st.direction_method == "none"


def test_signal_has_1pct_stop_and_closes_at_1855():
    cfg = strategy_cfg(load_config())
    bus = MessageBus(":memory:")
    bus.register(Observer(day_m5("07:00", {"07:00": 2003})))
    signal = PatternAnalyst(bus, {**cfg, "symbols": ["XAUUSD"]}).analyse("XAUUSD")
    assert signal.side == "BUY" and signal.entry == 2003
    assert signal.sl == pytest.approx(2003 * 0.99, abs=0.01)
    assert signal.tp == pytest.approx(2003 + 10 * 20.03, abs=0.02)
    assert signal.max_hold_minutes == (18 * 60 + 55) - (7 * 60 + 5)  # from the 07:05 candle close to 18:55
    assert "18:55 server time" in signal.message()


def test_bad_close_at_and_sl_percent_are_explained():
    cfg = strategy_cfg(load_config())
    st = next(s for s in cfg["rules"]["strategies"] if s["name"] == "gold_range_breakout")
    st["close_at"] = "7pm"
    with pytest.raises(ValueError, match="close_at"):
        load_strategies(cfg)
    st["close_at"] = "18:55"
    st["levels"]["sl_percent"] = -1
    with pytest.raises(ValueError, match="sl_percent"):
        load_strategies(cfg)


def test_symbols_limits_the_strategy_to_gold():
    cfg = strategy_cfg(load_config())
    (st,) = load_strategies(cfg)
    assert st.symbols == ["XAUUSD"]
    bus = MessageBus(":memory:")
    bus.register(Observer(day_m5("07:00", {"07:00": 2003})))
    analyst = PatternAnalyst(bus, {**cfg, "symbols": ["XAUUSD", "EURUSD"]})
    assert analyst.analyse("XAUUSD") is not None
    assert analyst.analyse("EURUSD") is None
