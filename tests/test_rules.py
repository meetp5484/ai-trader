import copy
import sys
from pathlib import Path

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from trader.agents.analyst import PatternAnalyst, Signal  # noqa: E402
from trader.bus import MessageBus  # noqa: E402
from trader.config import load_config  # noqa: E402
from trader.indicators import strong_candle  # noqa: E402
from trader.rules import load_strategies  # noqa: E402


def candles(rows):
    """rows: list of (open, high, low, close)."""
    index = pd.date_range("2026-01-01", periods=len(rows), freq="5min")
    return pd.DataFrame(rows, columns=["open", "high", "low", "close"], index=index).assign(volume=100)


@pytest.fixture
def cfg():
    return load_config()


def test_strong_candle_up_and_down():
    # red 103 -> 101, then green 100.5 -> 104 that swallows it and closes near its high
    assert strong_candle(candles([(103, 103.5, 100.8, 101), (100.5, 104.2, 100, 104)])) == "up"
    # green 101 -> 103, then red 103.5 -> 100 that swallows it and closes near its low
    assert strong_candle(candles([(101, 103.2, 100.5, 103), (103.5, 104, 99.8, 100)])) == "down"


def test_strong_candle_rejects_weak_or_wrong_candles():
    red = (103, 103.5, 100.8, 101)
    assert strong_candle(candles([red, (100.5, 109, 100, 104)])) is None  # upper wick 5 > body 3.5
    assert strong_candle(candles([red, (101.5, 104.2, 100, 102)])) is None  # body doesn't swallow the red one
    assert strong_candle(candles([(101, 103.5, 100.8, 103), (100.5, 104.2, 100, 104)])) is None  # same colour
    swallow = candles([red, (100.5, 104.2, 100, 104)])
    assert strong_candle(swallow, min_body=4.0) is None  # body 3.5 too small
    assert strong_candle(swallow, max_body=3.0) is None  # body 3.5 too big


def test_default_strategies_load(cfg):
    cfg = copy.deepcopy(cfg)
    for st in cfg["rules"]["strategies"]:
        st["enabled"] = True  # test every strategy, whichever ones are switched on in rules.yaml
    by_name = {st.name: st for st in load_strategies(cfg)}
    trend, bollinger = by_name["trend_pullback"], by_name["bollinger_m15"]
    assert (trend.name, trend.direction_timeframe, trend.direction_method) == ("trend_pullback", "H1", "trend")
    assert [r.name for r in trend.rules if r.trigger and r.action == "signal"] == ["engulfing", "pin_bar", "breakout"]
    assert all(r.action == "signal" for r in trend.trades_alerts().rules)
    assert (bollinger.direction_method, bollinger.min_confidence) == ("ema_alignment", 90)
    settings = bollinger.settings(cfg["strategy"])
    assert settings["entry_timeframe"] == "M15" and settings["swing_lookback"] == 3
    assert settings["ema_slow"] == cfg["strategy"]["ema_slow"]  # not overridden: comes from config.yaml


def test_old_single_strategy_format_still_works(cfg):
    cfg = copy.deepcopy(cfg)
    rules = cfg["rules"]["strategies"][0]["rules"]
    cfg["rules"] = {"direction": {"timeframe": "H1", "points": 40}, "rules": rules}
    (only,) = load_strategies(cfg)
    assert only.name == "main" and len(only.rules) == len(rules)


@pytest.mark.parametrize(
    "change, message",
    [
        ({"check": "head_and_shoulders"}, "unknown check"),
        ({"timeframe": "D1"}, "not in config.yaml timeframes"),
        ({"action": "buy_now"}, "action must be one of"),
        ({"pointz": 5}, "unknown setting"),
    ],
)
def test_bad_rules_are_explained(cfg, change, message):
    cfg = copy.deepcopy(cfg)
    cfg["rules"]["strategies"][0]["rules"][2].update(change)
    with pytest.raises(ValueError, match=message):
        load_strategies(cfg)


@pytest.mark.parametrize(
    "change, message",
    [
        ({"name": "trend_pullback"}, "its own name"),
        ({"levels": {"lot_size": 1}}, "levels can only set"),
        ({"direction": {"timeframe": "H1", "method": "magic"}}, "direction method"),
        ({"colour": "red"}, "unknown setting"),
        ({"max_hold_minutes": 0}, "max_hold_minutes"),
        ({"max_hold_minutes": "2h"}, "max_hold_minutes"),
    ],
)
def test_bad_strategies_are_explained(cfg, change, message):
    cfg = copy.deepcopy(cfg)
    cfg["rules"]["strategies"][1].update(change)
    with pytest.raises(ValueError, match=message):
        load_strategies(cfg)


def test_action_only_on_triggers(cfg):
    cfg = copy.deepcopy(cfg)
    cfg["rules"]["strategies"][0]["rules"][0]["action"] = "alert"  # m15_trend_side is not a trigger
    with pytest.raises(ValueError, match="only applies to trigger rules"):
        load_strategies(cfg)


class StubObserver:
    """Answers like Agent 1 with fixed candles: H1 up, and an M5 bullish engulfing candle."""

    name = "observer"

    def __init__(self):
        rising = [(100 + i, 101 + i, 99.5 + i, 100.8 + i) for i in range(60)]
        self.frames = {
            "H1": candles(rising),
            "M15": candles(rising),
            "M5": candles(rising[:-2] + [(161, 161.2, 159.5, 159.8), (159.6, 162.5, 159.4, 162.3)]),
        }

    def answer(self, question, symbol, timeframe=None):
        if question == "trend":
            return "up"
        if question == "charts":
            return {}
        return self.frames[timeframe]


def analyst_with(cfg, rules, strategies=None):
    cfg = copy.deepcopy(cfg)
    cfg["strategy"].update(min_confidence=60, cooldown_minutes=30)  # fixed here, whatever config.yaml says
    cfg["rules"] ={"strategies": strategies} if strategies else {"direction": {"timeframe": "H1", "points": 40}, "rules": rules}
    bus = MessageBus(":memory:")
    bus.register(StubObserver())
    return PatternAnalyst(bus, cfg)


def test_alert_trigger_gives_an_alert_not_a_trade(cfg):
    analyst = analyst_with(cfg, [{"name": "eng", "timeframe": "M5", "check": "engulfing", "trigger": True, "points": 20, "action": "alert"}])
    signal = analyst.analyse("XAUUSD")
    assert signal.action == "alert" and signal.side == "BUY" and signal.triggers == ["eng"]
    assert "Pattern alert" in signal.message() and "does not place orders" in signal.message()


def test_signal_trigger_wins_and_alert_points_are_not_added(cfg):
    analyst = analyst_with(
        cfg,
        [
            {"name": "eng", "timeframe": "M5", "check": "engulfing", "trigger": True, "points": 20},
            {"name": "eng_alert", "timeframe": "M5", "check": "engulfing", "trigger": True, "points": 30, "action": "alert"},
        ],
    )
    signal = analyst.analyse("XAUUSD")
    assert signal.action == "signal" and signal.triggers == ["eng"] and signal.confidence == 60


def test_disabled_rules_are_skipped(cfg):
    analyst = analyst_with(
        cfg,
        [
            {"name": "eng", "timeframe": "M5", "check": "engulfing", "trigger": True, "points": 20, "enabled": False},
            {"name": "pin", "timeframe": "M5", "check": "pin_bar", "trigger": True, "points": 15},
        ],
    )
    assert analyst.analyse("XAUUSD") is None


# ---- Bollinger strategy pieces --------------------------------------------------------------


def wiggle(n=40, base=100.0):
    """Quiet candles (closes alternate 99.9 / 100.1, tiny wicks): bands near 99.8 / 100.2 that no candle touches."""
    rows = []
    for i in range(n):
        c = base + (0.1 if i % 2 else -0.1)
        rows.append((c, c + 0.02, c - 0.02, c))
    return rows


FIXED_BANDS = {"period": 20, "upper_std": 2.0, "lower_std": 2.0}


def test_bollinger_bands_are_symmetric():
    from trader.indicators import bollinger

    middle, upper, lower = bollinger(pd.Series([1.0, 2, 3, 4, 5] * 6), period=5, std=2.0)
    assert middle.iloc[-1] == pytest.approx(3.0)
    assert upper.iloc[-1] - middle.iloc[-1] == pytest.approx(middle.iloc[-1] - lower.iloc[-1]) == pytest.approx(2 * 2 ** 0.5)


def test_momentum_candle():
    from trader.indicators import momentum_candle

    assert momentum_candle(candles([(101, 101.1, 99.0, 99.1)]), atr_value=1.0) == "down"  # big red, closed at the low
    assert momentum_candle(candles([(99, 101.1, 98.9, 101.0)]), atr_value=1.0) == "up"
    assert momentum_candle(candles([(100, 102, 98, 100.5)]), atr_value=1.0) is None  # small body, long wicks
    assert momentum_candle(candles([(100, 100.35, 99.65, 99.7)]), atr_value=1.0) is None  # strong shape but only 0.3 ATR


def test_bb_touch_sell_needs_upper_band_touch_and_close_back_inside(cfg):
    from trader.rules import CHECKS

    s = {**cfg["strategy"], "bollinger": FIXED_BANDS}  # fixed here, whatever config.yaml says
    touch = candles(wiggle() + [(100.0, 101.5, 99.6, 99.7)])  # spiked above the upper band, closed back inside
    assert CHECKS["bb_touch"](touch, False, {}, s)[0]
    assert not CHECKS["bb_touch"](touch, True, {}, s)[0]  # BUY needs the lower band
    stayed_out = candles(wiggle() + [(100.0, 103.0, 99.9, 102.9)])  # closed outside the band
    assert not CHECKS["bb_touch"](stayed_out, False, {}, s)[0]
    no_touch = candles(wiggle(41))
    assert not CHECKS["bb_touch"](no_touch, False, {}, s)[0]


def test_bb_width_rejects_a_squeeze(cfg):
    from trader.rules import CHECKS

    s = {**cfg["strategy"], "bollinger": FIXED_BANDS}  # fixed here, whatever config.yaml says
    squeeze = candles([(100, 101, 99, 100)] * 40)  # 2-point candles but closes never move: bands ~0 wide
    ok, reason = CHECKS["bb_width"](squeeze, False, {"min_atr": 2.0}, s)
    assert not ok and "squeeze" in reason
    trending = candles([(100 + i, 101 + i, 99.5 + i, 100.8 + i) for i in range(40)])
    assert CHECKS["bb_width"](trending, True, {"min_atr": 2.0}, s)[0]


def test_rsi_level(cfg):
    from trader.rules import CHECKS

    s = cfg["strategy"]
    rising = candles([(100 + i, 101 + i, 99.5 + i, 100.8 + i) for i in range(40)])  # RSI near 100
    assert CHECKS["rsi_level"](rising, False, {"sell_above": 55}, s)[0]
    assert not CHECKS["rsi_level"](rising, True, {"buy_below": 45}, s)[0]


# ---- strategies work separately -------------------------------------------------------------

ENGULF = {"name": "eng", "timeframe": "M5", "check": "engulfing", "trigger": True, "points": 20}


def test_each_strategy_gives_its_own_signal(cfg):
    analyst = analyst_with(cfg, None, strategies=[
        {"name": "first", "direction": {"timeframe": "H1", "points": 40}, "rules": [ENGULF]},
        {"name": "second", "direction": {"timeframe": "H1", "method": "ema_alignment", "points": 50},
         "min_confidence": 70, "levels": {"risk_reward": 3.0}, "rules": [ENGULF]},
    ])
    found = analyst.analyse_all("XAUUSD")
    assert [(x.strategy, x.confidence) for x in found] == [("first", 60), ("second", 70)]
    first, second = found
    assert "trend flow is up" in second.reasons[0] and "Strategy: second" in second.message()
    assert (second.tp - second.entry) == pytest.approx(3 * (second.entry - second.sl), abs=0.01)  # its own risk_reward
    assert (first.tp - first.entry) == pytest.approx(cfg["strategy"]["risk_reward"] * (first.entry - first.sl), abs=0.01)
    assert analyst.analyse_all("XAUUSD") == []  # each one is in its own cooldown now
    assert analyst.analyse("XAUUSD") is None


def test_best_signal_trades_first(cfg):
    analyst = analyst_with(cfg, None, strategies=[
        {"name": "weak", "direction": {"timeframe": "H1", "points": 40}, "rules": [ENGULF]},
        {"name": "strong", "direction": {"timeframe": "H1", "points": 60}, "rules": [ENGULF]},
    ])
    assert analyst.analyse("XAUUSD").strategy == "strong"


def test_required_rule_stops_only_its_strategy(cfg):
    never = {"name": "never", "timeframe": "M5", "check": "pin_bar", "required": True}
    analyst = analyst_with(cfg, None, strategies=[
        {"name": "blocked", "direction": {"timeframe": "H1", "points": 40}, "rules": [never, ENGULF]},
        {"name": "free", "direction": {"timeframe": "H1", "points": 40}, "rules": [ENGULF]},
    ])
    assert [x.strategy for x in analyst.analyse_all("XAUUSD")] == ["free"]


# ---- quality filters --------------------------------------------------------------------------


def test_adx_is_high_in_a_trend_and_low_in_chop(cfg):
    from trader.rules import CHECKS

    s = cfg["strategy"]
    trending = candles([(100 + i, 101 + i, 99.5 + i, 100.8 + i) for i in range(60)])
    chop = candles([(100, 101, 99, 100.5 if i % 2 else 99.5) for i in range(60)])
    assert CHECKS["adx_min"](trending, True, {"min": 25, "align": True}, s)[0]
    assert not CHECKS["adx_min"](trending, False, {"min": 25, "align": True}, s)[0]  # +DI says up, not down
    assert not CHECKS["adx_min"](chop, True, {"min": 20}, s)[0]


def test_session_hours_including_overnight(cfg):
    from trader.rules import CHECKS

    s = cfg["strategy"]
    at = lambda hour: candles([(1, 1, 1, 1)]).set_axis([pd.Timestamp(f"2026-10-23 {hour:02d}:00")])  # noqa: E731
    assert CHECKS["session"](at(15), True, {"start": 10, "end": 23}, s)[0]
    assert not CHECKS["session"](at(3), True, {"start": 10, "end": 23}, s)[0]
    assert CHECKS["session"](at(1), True, {"start": 22, "end": 4}, s)[0]  # wraps past midnight
    assert not CHECKS["session"](at(12), True, {"start": 22, "end": 4}, s)[0]


def test_not_extended_and_volume(cfg):
    from trader.rules import CHECKS

    s = cfg["strategy"]
    calm = candles(wiggle(40))
    spike = candles(wiggle(39) + [(100, 106, 100, 106)])  # one huge candle far from the EMA
    assert CHECKS["not_extended"](calm, True, {"max_atr": 1.5}, s)[0]
    assert not CHECKS["not_extended"](spike, True, {"max_atr": 1.5}, s)[0]
    busy = calm.copy()
    busy.iloc[-1, busy.columns.get_loc("volume")] = 300  # 3x the usual 100
    assert CHECKS["volume_above_avg"](busy, True, {"factor": 1.2}, s)[0]
    assert not CHECKS["volume_above_avg"](calm, True, {"factor": 1.2}, s)[0]


def test_min_triggers_needs_patterns_to_agree(cfg):
    pin = {"name": "pin", "timeframe": "M5", "check": "pin_bar", "trigger": True, "points": 15}
    analyst = analyst_with(cfg, None, strategies=[
        {"name": "two", "direction": {"timeframe": "H1", "points": 50}, "min_triggers": 2, "rules": [ENGULF, pin]},
        {"name": "one", "direction": {"timeframe": "H1", "points": 50}, "rules": [ENGULF, pin]},
    ])
    assert [x.strategy for x in analyst.analyse_all("XAUUSD")] == ["one"]  # only the engulfing fired


def test_supertrend_follows_the_trend_and_flips(cfg):
    from trader.indicators import supertrend
    from trader.rules import CHECKS

    up = [(100 + i, 101 + i, 99.5 + i, 100.8 + i) for i in range(40)]
    down = [(140 - i, 140.5 - i, 139 - i, 139.2 - i) for i in range(1, 40)]
    _, direction = supertrend(candles(up))
    assert direction.iloc[-1] == 1
    line, direction = supertrend(candles(up + down))
    assert direction.iloc[-1] == -1 and line.iloc[-1] > candles(up + down)["close"].iloc[-1]  # line above price
    s = cfg["strategy"]
    assert CHECKS["supertrend"](candles(up), True, {}, s)[0] and not CHECKS["supertrend"](candles(up), False, {}, s)[0]


def test_strategy_can_enter_on_its_own_timeframe(cfg):
    m15_engulf = {**ENGULF, "timeframe": "M15"}
    analyst = analyst_with(cfg, None, strategies=[
        {"name": "m5", "direction": {"timeframe": "H1", "points": 40}, "rules": [ENGULF]},
        {"name": "m15", "entry_timeframe": "M15", "direction": {"timeframe": "H1", "points": 40}, "rules": [ENGULF, m15_engulf]},
    ])
    found = {x.strategy: x for x in analyst.analyse_all("XAUUSD")}
    observer_frames = analyst.bus._agents["observer"].frames
    assert found["m5"].entry == round(observer_frames["M5"]["close"].iloc[-1], 3)
    assert "m15" not in found or found["m15"].entry == round(observer_frames["M15"]["close"].iloc[-1], 3)
    with pytest.raises(ValueError, match="entry_timeframe D1"):
        load_strategies({**cfg, "rules": {"strategies": [{"name": "x", "entry_timeframe": "D1", "direction": {"timeframe": "H1"}, "rules": [ENGULF]}]}})


def test_simple_moving_average_option(cfg):
    from trader.rules import CHECKS

    s = cfg["strategy"]
    rising = candles([(100 + i, 101 + i, 99.5 + i, 100.8 + i) for i in range(220)])
    ok, reason = CHECKS["ema_alignment"](rising, True, {"ma": "sma", "fast": 50, "slow": 200}, s)
    assert ok and "SMA 50 > SMA 200" in reason
    ok, reason = CHECKS["price_vs_ema"](rising, True, {"ma": "sma", "period": 200}, s)
    assert ok and "above SMA 200" in reason


def test_bollinger_top_and_bottom_band_can_differ():
    from trader.indicators import bollinger

    middle, upper, lower = bollinger(pd.Series([1.0, 2, 3, 4, 5] * 6), period=5, std=2.5, lower_std=1.5)
    deviation = 2 ** 0.5
    assert upper.iloc[-1] - middle.iloc[-1] == pytest.approx(2.5 * deviation)
    assert middle.iloc[-1] - lower.iloc[-1] == pytest.approx(1.5 * deviation)


def test_band_settings_come_from_config_unless_a_rule_overrides_them(cfg):
    import copy

    from trader.rules import CHECKS, bb_settings

    s = copy.deepcopy(cfg["strategy"])
    s["bollinger"] = {"period": 30, "upper_std": 2.5, "lower_std": 1.8}
    assert bb_settings({}, s) == (30, 2.5, 1.8)
    assert bb_settings({"std": 2.0}, s) == (30, 2.0, 2.0)
    assert bb_settings({"period": 10, "lower_std": 3.0}, s) == (10, 2.5, 3.0)
    touch = candles(wiggle() + [(100.0, 101.5, 99.6, 99.7)])
    ok, reason = CHECKS["bb_touch"](touch, False, {}, s)
    assert "(30, +2.5/-1.8)" in reason
    s["bollinger"]["upper_std"] = 20.0  # a band far away is never touched
    assert not CHECKS["bb_touch"](touch, False, {}, s)[0]


def test_rsi_reversal(cfg):
    from trader.rules import CHECKS

    s = cfg["strategy"]
    rally = [(100 + i, 101 + i, 99.5 + i, 100.8 + i) for i in range(30)]  # RSI(2) near 100
    red_after = candles(rally + [(130.5, 130.6, 128.0, 128.2)])
    green_after = candles(rally + [(129.0, 131.0, 128.8, 130.9)])
    ok, reason = CHECKS["rsi_reversal"](red_after, False, {}, s)
    assert ok and "then a red candle" in reason
    assert not CHECKS["rsi_reversal"](green_after, False, {}, s)[0]  # no turn yet
    assert not CHECKS["rsi_reversal"](red_after, True, {}, s)[0]  # BUY needs a dip, not a rally


def test_rules_yaml_is_reloaded_while_running(cfg, tmp_path):
    import copy
    import os

    import yaml

    cfg = copy.deepcopy(cfg)
    rules_file = tmp_path / "rules.yaml"
    rules = copy.deepcopy(cfg["rules"])
    rules_file.write_text(yaml.safe_dump(rules), encoding="utf-8")
    bus = MessageBus(":memory:")
    analyst = PatternAnalyst(bus, cfg)
    analyst.rules_path, analyst._rules_mtime = rules_file, os.path.getmtime(rules_file)
    before = [s.name for s in analyst.strategies]
    assert analyst.reload_rules() is None  # unchanged file: nothing happens

    for st in rules["strategies"]:
        if st["name"] == "trend_pullback":
            st["enabled"] = False  # switch a strategy off while the bot runs
    rules_file.write_text(yaml.safe_dump(rules), encoding="utf-8")
    os.utime(rules_file, (os.path.getmtime(rules_file) + 5,) * 2)
    message = analyst.reload_rules()
    assert "trend_pullback" in before and "trend_pullback" not in [s.name for s in analyst.strategies]
    assert message.startswith("📋 rules.yaml reloaded - strategies on:") and "trend_pullback" not in message

    rules_file.write_text("strategies:\n  - name: broken\n    rules: []\n", encoding="utf-8")  # a mistake
    os.utime(rules_file, (os.path.getmtime(rules_file) + 10,) * 2)
    working = [s.name for s in analyst.strategies]
    message = analyst.reload_rules()
    assert message.startswith("⚠️ rules.yaml has a mistake") and [s.name for s in analyst.strategies] == working


def test_strategy_time_stop_loads_and_shows_in_the_message(cfg):
    cfg = copy.deepcopy(cfg)
    for st in cfg["rules"]["strategies"]:
        st["enabled"] = True
    by_name = {st.name: st for st in load_strategies(cfg)}
    assert by_name["momentum_scalp"].max_hold_minutes == 120
    assert by_name["trend_pullback"].max_hold_minutes is None  # no time stop unless the strategy sets one
    signal = Signal("XAUUSD", "BUY", 2650.0, 2645.0, 2655.0, 100, ["test"], "2026-10-21 15:05", max_hold_minutes=90)
    assert "⏱ Time stop: close at market after 90 min" in signal.message()


def test_direction_none_checks_both_sides(cfg):
    """method: none ignores the trend: here H1 is up, but a bearish engulfing candle still gives a SELL."""
    def strategy(method):
        return [{"name": "rev", "direction": {"timeframe": "H1", "points": 40, "method": method},
                 "rules": [{"name": "eng", "timeframe": "M5", "check": "engulfing", "trigger": True, "points": 20}]}]

    bearish = [(100 + i, 101 + i, 99.5 + i, 100.8 + i) for i in range(58)]
    bearish += [(159.6, 162.5, 159.4, 162.3), (162.5, 162.7, 158.9, 159.0)]

    def with_bearish_m5(method):
        a = analyst_with(cfg, None, strategy(method))
        stub = StubObserver()
        stub.frames["M5"] = candles(bearish)
        a.bus = MessageBus(":memory:")
        a.bus.register(stub)
        return a

    assert with_bearish_m5("trend").analyse("XAUUSD") is None
    signal = with_bearish_m5("none").analyse("XAUUSD")
    assert signal is not None and signal.side == "SELL" and "no trend filter (SELL setup)" in signal.reasons[0]


def test_message_shows_stop_and_target_distance():
    from trader.agents.analyst import Signal, distance, pip_size

    sell = Signal(symbol="AUDUSD", side="SELL", entry=0.63773, sl=0.64098, tp=0.63122, confidence=80, reasons=["x"], candle_time="t")
    text = sell.message()
    assert "Stop-loss: 0.64098  (32.5 pips risk)" in text
    assert "Target: 0.63122  (65.1 pips reward, 1:2.0)" in text
    assert pip_size("USDJPY") == 0.01 and pip_size("EURUSDm") == 0.0001 and pip_size("XAUUSD") is None
    assert distance("USDJPY", 150.25, 149.9) == "35.0 pips"
    assert distance("XAUUSD", 4295.20, 4252.24) == "$42.96"
