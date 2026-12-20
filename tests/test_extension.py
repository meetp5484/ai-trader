import sys
from datetime import datetime
from pathlib import Path

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from trader.backtest import run_backtest  # noqa: E402
from trader.config import load_config  # noqa: E402
from trader.data import DemoSource  # noqa: E402
from trader.extension import plan_extension  # noqa: E402

EXT = {"trigger_pct": 90, "max_rr": 4.0, "step_rr": 1.0, "lock_rr": [1, 2], "min_adx": 25,
       "trend_timeframes": ["H1", "H4"], "timeframe": "M15", "room_timeframe": "H1", "room_lookback": 50,
       "friday_cutoff_hour": 20}
STRATEGY = {"ema_fast": 50, "ema_slow": 200}


def trend(up=True, end=130.0, n=300, last_time="2026-11-11 12:00", spike=None):
    """A steady trend ending at `end` (step 0.1, candles closing at their high/low), optionally with one spike."""
    step = 0.1 if up else -0.1
    close = [end - step * (n - 1 - i) for i in range(n)]
    rows = [(c - step * 0.8, max(c, c - step * 0.8), min(c, c - step * 0.8), c) for c in close]
    if spike is not None:
        o, h, lo, c = rows[-10]
        rows[-10] = (o, max(h, spike), min(lo, spike), c)
    index = pd.date_range(end=last_time, periods=n, freq="15min")
    return pd.DataFrame(rows, columns=["open", "high", "low", "close"], index=index).assign(volume=100)


def plan(side="BUY", tp=131.0, sl=116.0, price=130.0, df=None, **ext):
    entry, risk = (121.0, 5.0) if side == "BUY" else (139.0, 5.0)
    df = trend(up=side == "BUY", end=130.0) if df is None else df
    return plan_extension(side, entry, risk, 2.0, tp, sl, price, lambda tf: df, {**EXT, **ext}, STRATEGY, 2)


def test_first_extension_goes_to_3r_and_locks_1r():
    ext, why = plan()  # BUY 121, 1R = 5, target 131 (2R), price 130 = 90% of the way
    assert ext.tp == 136.0 and ext.sl == 126.0 and ext.rr == 3.0 and ext.lock_r == 1.0
    assert why == "extend to 3R, lock +1R"


def test_second_extension_goes_to_4r_and_locks_2r():
    ext, _ = plan(tp=136.0, sl=126.0, price=135.0, df=trend(end=135.0))
    assert ext.tp == 141.0 and ext.sl == 131.0 and ext.lock_r == 2.0


def test_sell_mirrors_buy():
    ext, _ = plan_extension("SELL", 139.0, 5.0, 2.0, 129.0, 144.0, 130.0, lambda tf: trend(up=False, end=130.0),
                            EXT, STRATEGY, 2)
    assert ext.tp == 124.0 and ext.sl == 134.0


def test_never_beyond_max_rr():
    ext, why = plan(tp=141.0, sl=131.0, price=140.0, df=trend(end=140.0))
    assert ext is None and "max 4R" in why


def test_waits_until_near_the_target():
    ext, why = plan(price=128.0)  # 70% of the way
    assert ext is None and "70% of the way" in why


def test_trend_against_the_trade_blocks_it():
    ext, why = plan(df=trend(up=False, end=130.0))
    assert ext is None and "against the trade" in why


def test_recent_high_in_the_way_blocks_it():
    ext, why = plan(df=trend(end=130.0, spike=133.0))  # high at 133, between the price 130 and the new target 136
    assert ext is None and "in the way" in why


def test_no_extension_on_friday_evening():
    ext, why = plan(df=trend(end=130.0, last_time="2026-11-13 21:00"))
    assert ext is None and "Friday" in why


def test_tighter_stop_is_kept():
    ext, _ = plan(sl=127.5)  # already above the +1R lock (126)
    assert ext.sl == 127.5


def test_lock_never_reaches_the_old_target_for_a_1r_trade():
    ext, _ = plan_extension("BUY", 121.0, 5.0, 1.0, 126.0, 116.0, 125.6, lambda tf: trend(end=125.6), EXT, STRATEGY, 2)
    assert ext.tp == 131.0 and ext.sl == 121.0  # 1R -> 2R, stop at breakeven (lock capped at old target - 1R)


def test_backtest_extensions_keep_their_numbers():
    cfg = load_config()
    source = DemoSource(now=datetime(2026, 1, 25), history_days=70)
    frames = {tf: source.history("XAUUSD", tf, datetime(2025, 11, 17), datetime(2026, 1, 25)) for tf in cfg["timeframes"]}
    start = pd.Timestamp("2026-01-04")
    fixed = run_backtest("XAUUSD", frames, cfg, start, spread=0.3, extend_targets=False)
    extended = run_backtest("XAUUSD", frames, cfg, start, spread=0.3, extend_targets=True)
    assert fixed and extended
    assert all(t.extensions == 0 for t in fixed)
    for t in extended:
        risk = abs(t.entry - t.initial_sl)
        if t.base_rr >= cfg["target_extension"]["max_rr"]:
            assert t.extensions == 0  # a target already at/over the cap (e.g. gold_range_breakout's 10R) is never pushed
        if t.extensions:
            assert t.base_rr + t.extensions <= cfg["target_extension"]["max_rr"] + 1e-9
            assert abs(t.tp - t.entry) / risk == pytest.approx(t.base_rr + t.extensions, abs=0.01)
            assert (t.sl - t.entry) * (1 if t.side == "BUY" else -1) >= 0  # profit locked or breakeven
        if t.outcome == "locked":
            assert t.r > 0
