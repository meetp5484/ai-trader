import sys
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from trader.backtest import ReplayObserver, Trade, check_exit, run_backtest, summarize  # noqa: E402
from trader.config import load_config  # noqa: E402
from trader.data import DemoSource  # noqa: E402


@pytest.fixture
def cfg():
    return load_config()


def make_trade(side, entry=100.0, sl=99.0, tp=102.0, spread=0.0):
    return Trade("TEST", side, 70, "engulfing", pd.Timestamp("2026-01-01"), entry, sl, tp, entry + (spread if side == "BUY" else 0))


def test_buy_exits():
    assert check_exit("BUY", 99, 102, 100, 102.5, 99.5, 0) == (102, "win")
    assert check_exit("BUY", 99, 102, 100, 101, 98.5, 0) == (99, "loss")
    assert check_exit("BUY", 99, 102, 100, 101, 99.5, 0) is None


def test_both_levels_in_one_candle_counts_as_loss():
    assert check_exit("BUY", 99, 102, 100, 103, 98, 0) == (99, "loss")
    assert check_exit("SELL", 101, 98, 100, 102, 97, 0) == (101, "loss")


def test_gap_past_stop_exits_at_open():
    assert check_exit("BUY", 99, 102, 98.2, 98.5, 98.0, 0) == (98.2, "loss")


def test_sell_closes_at_ask():
    # Bid low 97.9 + spread 0.2 = ask 98.1, which hasn't reached the 98 target yet.
    assert check_exit("SELL", 101, 98, 100, 100.5, 97.9, 0.2) is None
    assert check_exit("SELL", 101, 98, 100, 100.5, 97.7, 0.2) == (98, "win")


def test_r_multiple_includes_spread():
    win = make_trade("BUY", spread=0.1)
    win.close(pd.Timestamp("2026-01-02"), 102.0, "win")
    assert win.r == pytest.approx(1.9)  # paid 100.1, risk 1.0
    loss = make_trade("SELL", entry=100, sl=101, tp=98)
    loss.close(pd.Timestamp("2026-01-02"), 101.0, "loss")
    assert loss.r == pytest.approx(-1.0)


def test_summary_streaks_and_drawdown(cfg):
    trades = []
    for r in [2, -1, -1, -1, 2, 2, -1]:
        t = make_trade("BUY")
        t.close(pd.Timestamp("2026-01-02"), 100 + r, "win" if r > 0 else "loss")
        trades.append(t)
    stats = summarize(trades, cfg)
    assert stats["trades"] == 7 and stats["wins"] == 3
    assert stats["max_losing_streak"] == 3
    assert stats["max_winning_streak"] == 2
    assert stats["max_drawdown_r"] == pytest.approx(3.0)
    assert stats["total_r"] == pytest.approx(2.0)
    assert stats["realized_rr"] == pytest.approx(2.0)


def test_replay_observer_never_shows_future_candles(cfg):
    source = DemoSource(now=datetime(2026, 1, 20))
    frames = {tf: source.history("XAUUSD", tf, datetime(2026, 1, 1), datetime(2026, 1, 20)) for tf in cfg["timeframes"]}
    observer = ReplayObserver(frames, cfg)
    observer.set_time(pd.Timestamp("2026-01-15 10:35"))
    assert observer.answer("candles", "XAUUSD", "M5").index[-1] == pd.Timestamp("2026-01-15 10:30")
    assert observer.answer("candles", "XAUUSD", "M15").index[-1] == pd.Timestamp("2026-01-15 10:15")
    assert observer.answer("candles", "XAUUSD", "H1").index[-1] == pd.Timestamp("2026-01-15 09:00")
    assert len(observer.answer("candles", "XAUUSD", "H1")) == cfg["candles"]


def test_backtest_on_demo_data(cfg):
    source = DemoSource(now=datetime(2026, 1, 25), history_days=70)  # 200 H4 candles need ~5 weeks of warm-up
    frames = {tf: source.history("XAUUSD", tf, datetime(2025, 11, 17), datetime(2026, 1, 25)) for tf in cfg["timeframes"]}
    trades = run_backtest("XAUUSD", frames, cfg, pd.Timestamp("2026-01-18"), spread=0.3, extend_targets=False)
    assert trades
    for a, b in zip(trades, trades[1:]):
        assert b.signal_time >= a.exit_time  # one trade at a time
    for t in trades:
        assert t.signal_time >= pd.Timestamp("2026-01-18")
        assert t.exit_time > t.signal_time
        assert t.outcome in {"win", "loss", "timeout", "open_at_end"}
        if t.outcome == "loss":
            assert t.r <= -1.0 + 1e-9
    assert np.isfinite(summarize(trades, cfg)["expectancy_r"])


def test_backtest_with_confirmation_entries(cfg):
    import copy

    source = DemoSource(now=datetime(2026, 1, 25), history_days=70)
    frames = {tf: source.history("XAUUSD", tf, datetime(2025, 11, 17), datetime(2026, 1, 25)) for tf in cfg["timeframes"]}
    plain = run_backtest("XAUUSD", frames, cfg, pd.Timestamp("2026-01-11"), spread=0.3, strategies=["trend_pullback"], extend_targets=False)
    confirmed_cfg = copy.deepcopy(cfg)
    next(s for s in confirmed_cfg["rules"]["strategies"] if s["name"] == "trend_pullback")["confirm_candles"] = 1
    confirmed = run_backtest("XAUUSD", frames, confirmed_cfg, pd.Timestamp("2026-01-11"), spread=0.3, strategies=["trend_pullback"],
                             extend_targets=False)  # fixed 1:2, whatever config.yaml says
    assert plain and confirmed
    assert {(t.signal_time, t.entry) for t in confirmed} != {(t.signal_time, t.entry) for t in plain}  # entries moved
    for t in confirmed:
        assert t.exit_time >= t.signal_time and t.outcome in {"win", "loss", "timeout", "open_at_end"}
        assert abs(abs(t.tp - t.entry) - 2.0 * abs(t.entry - t.sl)) < 0.02  # risk-reward kept from the new entry


def test_strategy_time_stop_in_the_backtest(cfg):
    import copy

    source = DemoSource(now=datetime(2026, 1, 25), history_days=70)
    frames = {tf: source.history("XAUUSD", tf, datetime(2025, 11, 17), datetime(2026, 1, 25)) for tf in cfg["timeframes"]}
    timed = copy.deepcopy(cfg)
    next(s for s in timed["rules"]["strategies"] if s["name"] == "trend_pullback")["max_hold_minutes"] = 30
    trades = run_backtest("XAUUSD", frames, timed, pd.Timestamp("2026-01-11"), spread=0.3, strategies=["trend_pullback"],
                          extend_targets=False)
    assert trades
    assert any(t.outcome == "timeout" for t in trades)
    for t in trades:
        if t.outcome != "open_at_end":
            assert t.exit_time - t.signal_time <= pd.Timedelta(minutes=30)
