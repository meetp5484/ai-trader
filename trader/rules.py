"""Agent 2's strategies and rules, read from rules.yaml (see that file for the format).

Each strategy is checked on its own and can give its own signal. Inside a strategy, each rule runs one
check on one timeframe's closed candles and adds (or removes) points; a "required" rule that fails stops
that strategy for this candle.
To add a new pattern: write it in indicators.py, wrap it in a check below, and add it to CHECKS.
"""
from dataclasses import dataclass, field, fields, replace

import pandas as pd

from .indicators import (
    adx,
    atr,
    bearish_engulfing,
    bearish_pin_bar,
    bollinger,
    breakout,
    bullish_engulfing,
    bullish_pin_bar,
    ema,
    momentum_candle,
    rsi,
    strong_candle,
    supertrend,
)

# A check gets the candles, the side (buy=True for BUY), the rule's params and the strategy settings,
# and returns (passed, reason). The reason is shown in the signal message; None = show nothing.


def moving_average(close: pd.Series, period: int, kind: str) -> pd.Series:
    """kind "ema" (exponential, default) or "sma" (simple)."""
    return close.rolling(period).mean() if kind == "sma" else ema(close, period)


def price_vs_ema(df: pd.DataFrame, buy: bool, p: dict, s: dict):
    period, kind = p.get("period", s["ema_slow"]), p.get("ma", "ema")
    ok = (df["close"].iloc[-1] > moving_average(df["close"], period, kind).iloc[-1]) == buy
    return ok, f"price {'above' if buy else 'below'} {kind.upper()} {period}" if ok else None


def rsi_room(df: pd.DataFrame, buy: bool, p: dict, s: dict):
    value = rsi(df["close"], p.get("period", s["rsi_period"])).iloc[-1]
    ok = value < p.get("overbought", 70) if buy else value > p.get("oversold", 30)
    return ok, f"RSI {value:.0f} (room to move)" if ok else f"RSI {value:.0f} is stretched (caution)"


def engulfing(df: pd.DataFrame, buy: bool, p: dict, s: dict):
    ok = (bullish_engulfing if buy else bearish_engulfing)(df)
    return ok, f"{'bullish' if buy else 'bearish'} engulfing candle" if ok else None


def pin_bar(df: pd.DataFrame, buy: bool, p: dict, s: dict):
    ok = (bullish_pin_bar if buy else bearish_pin_bar)(df)
    return ok, f"{'bullish' if buy else 'bearish'} pin bar (rejection wick)" if ok else None


def breakout_check(df: pd.DataFrame, buy: bool, p: dict, s: dict):
    lookback = p.get("lookback", s["breakout_lookback"])
    ok = breakout(df, lookback) == ("up" if buy else "down")
    return ok, f"breakout of the last {lookback} candles' {'high' if buy else 'low'}" if ok else None


def strong_candle_check(df: pd.DataFrame, buy: bool, p: dict, s: dict):
    a = atr(df, s["atr_period"]).iloc[-1]
    found = strong_candle(df, p.get("min_body_atr", 0.5) * a, p.get("max_body_atr", 3.0) * a)
    ok = found == ("up" if buy else "down")
    return ok, f"strong {'bullish' if buy else 'bearish'} candle swallowed the last one (body > wick)" if ok else None


def ema_alignment(df: pd.DataFrame, buy: bool, p: dict, s: dict):
    """Trend flow: fast moving average above the slow one for BUY, below it for SELL (ma: ema or sma)."""
    fast, slow, kind = p.get("fast", s["ema_fast"]), p.get("slow", s["ema_slow"]), p.get("ma", "ema")
    close = df["close"]
    ok = (moving_average(close, fast, kind).iloc[-1] > moving_average(close, slow, kind).iloc[-1]) == buy
    name = kind.upper()
    return ok, f"trend flow {'up' if buy else 'down'} ({name} {fast} {'>' if buy else '<'} {name} {slow})" if ok else None


def bb_settings(p: dict, s: dict) -> tuple[int, float, float]:
    """(period, upper_std, lower_std): strategy.bollinger in config.yaml, unless the rule's params set them."""
    cfg = s.get("bollinger") or {}
    std = p.get("std")
    upper = p.get("upper_std", std if std is not None else cfg.get("upper_std", 2.0))
    lower = p.get("lower_std", std if std is not None else cfg.get("lower_std", 2.0))
    return p.get("period", cfg.get("period", 20)), upper, lower


def bb_label(period: int, upper: float, lower: float) -> str:
    return f"({period}, {upper:g})" if upper == lower else f"({period}, +{upper:g}/-{lower:g})"


def bb_touch(df: pd.DataFrame, buy: bool, p: dict, s: dict):
    """Price tagged the band against the trend (lower band for BUY, upper for SELL) and closed back inside it."""
    period, upper_std, lower_std = bb_settings(p, s)
    within = p.get("within", 2)
    _, upper, lower = bollinger(df["close"], period, upper_std, lower_std)
    recent = df.iloc[-within:]
    if buy:
        ok = (recent["low"] <= lower.iloc[-within:]).any() and df["close"].iloc[-1] > lower.iloc[-1]
    else:
        ok = (recent["high"] >= upper.iloc[-within:]).any() and df["close"].iloc[-1] < upper.iloc[-1]
    band = "lower" if buy else "upper"
    return ok, f"touched the {band} Bollinger band {bb_label(period, upper_std, lower_std)} and closed back inside" if ok else None


def momentum_candle_check(df: pd.DataFrame, buy: bool, p: dict, s: dict):
    a = float(atr(df, s["atr_period"]).iloc[-1])
    found = momentum_candle(df, a, p.get("min_body_pct", 60) / 100, p.get("min_body_atr", 0.6))
    ok = found == ("up" if buy else "down")
    if not ok:
        return False, None
    c = df.iloc[-1]
    body = abs(c.close - c.open)
    return True, f"strong {'green' if buy else 'red'} candle (body {body / (c.high - c.low):.0%} of the candle, {body / a:.1f} ATR)"


def bb_width(df: pd.DataFrame, buy: bool, p: dict, s: dict):
    """The bands are wide enough to trade (not a squeeze, where touches mean little)."""
    _, upper, lower = bollinger(df["close"], *bb_settings(p, s))
    a = float(atr(df, s["atr_period"]).iloc[-1])
    width = (upper.iloc[-1] - lower.iloc[-1]) / a if a else 0.0
    ok = width >= p.get("min_atr", 2.0)
    return ok, f"bands {width:.1f} ATR wide" if ok else f"bands only {width:.1f} ATR wide (squeeze)"


def rsi_level(df: pd.DataFrame, buy: bool, p: dict, s: dict):
    """The pullback is stretched: RSI at or below buy_below for BUY, at or above sell_above for SELL."""
    value = rsi(df["close"], p.get("period", s["rsi_period"])).iloc[-1]
    ok = value <= p.get("buy_below", 45) if buy else value >= p.get("sell_above", 55)
    return ok, f"RSI {value:.0f} (pullback stretched)" if ok else None


def adx_min(df: pd.DataFrame, buy: bool, p: dict, s: dict):
    """Only trade a trending market: ADX at least `min`; with align: true, +DI/-DI must also point the trade's way."""
    value, plus_di, minus_di = (x.iloc[-1] for x in adx(df, p.get("period", 14)))
    ok = value >= p.get("min", 20)
    if ok and p.get("align", False):
        ok = (plus_di > minus_di) == buy
    return ok, f"ADX {value:.0f} (trending)" if ok else None


def session(df: pd.DataFrame, buy: bool, p: dict, s: dict):
    """Only trade between start and end hour (broker server time of the last candle), e.g. London + New York."""
    start, end = p.get("start", 7), p.get("end", 20)
    hour = df.index[-1].hour
    ok = start <= hour < end if start <= end else (hour >= start or hour < end)
    return ok, f"in trading hours {start:02d}:00-{end:02d}:00" if ok else None


def not_extended(df: pd.DataFrame, buy: bool, p: dict, s: dict):
    """Don't chase: the close is at most max_atr ATRs from the EMA."""
    period = p.get("period", 20)
    a = float(atr(df, s["atr_period"]).iloc[-1])
    distance = abs(df["close"].iloc[-1] - ema(df["close"], period).iloc[-1]) / a if a else 0.0
    ok = distance <= p.get("max_atr", 1.5)
    return ok, f"not chasing ({distance:.1f} ATR from EMA {period})" if ok else None


def volume_above_avg(df: pd.DataFrame, buy: bool, p: dict, s: dict):
    """The last candle's tick volume is at least `factor` x the average of the previous `lookback` candles."""
    lookback = p.get("lookback", 20)
    average = df["volume"].iloc[-lookback - 1:-1].mean()
    ratio = df["volume"].iloc[-1] / average if average else 0.0
    ok = ratio >= p.get("factor", 1.2)
    return ok, f"volume {ratio:.1f}x average" if ok else None


def supertrend_check(df: pd.DataFrame, buy: bool, p: dict, s: dict):
    """Supertrend (ATR period, multiplier) points the trade's way."""
    period, multiplier = p.get("period", 10), p.get("multiplier", 3.0)
    line, direction = supertrend(df, period, multiplier)
    ok = direction.iloc[-1] == (1 if buy else -1)
    return ok, f"Supertrend ({period}, {multiplier:g}) {'up' if buy else 'down'}, line {line.iloc[-1]:.5g}" if ok else None


def rsi_reversal(df: pd.DataFrame, buy: bool, p: dict, s: dict):
    """Fast RSI was stretched against the trend on the previous candle, and the last candle turned back.

    SELL: RSI(2) >= sell_above (90) on the previous candle, then a red candle. BUY: <= buy_below (10), then green.
    """
    period = p.get("period", 2)
    previous = rsi(df["close"], period).iloc[-2]
    stretched = previous <= p.get("buy_below", 10) if buy else previous >= p.get("sell_above", 90)
    c = df.iloc[-1]
    turned = c.close > c.open if buy else c.close < c.open
    ok = bool(stretched and turned)
    return ok, f"RSI({period}) {previous:.0f} on the previous candle, then a {'green' if buy else 'red'} candle" if ok else None



def clock_minutes(hhmm) -> int:
    """"03:05" -> 185 (minutes after midnight). Raises ValueError on a bad time."""
    hours, minutes = (int(x) for x in str(hhmm).split(":"))
    if not (0 <= hours < 24 and 0 <= minutes < 60):
        raise ValueError(f"bad time {hhmm!r}, use HH:MM")
    return hours * 60 + minutes


def session_range_breakout(df: pd.DataFrame, buy: bool, p: dict, s: dict):
    """Today's start-end range (server time, e.g. the quiet 03:05-06:05) and the FIRST candle that closes beyond it.

    BUY: the last candle closed above the range high and no candle since the range ended had closed above it.
    SELL: the same below the range low. Only candles that open before last_entry count. With max_range_pct
    (default: the strategy's sl_percent), a range wider than that % of price is skipped for the day.
    """
    start, end, last = clock_minutes(p.get("start", "03:05")), clock_minutes(p.get("end", "06:05")), clock_minutes(p.get("last_entry", "15:00"))
    index = df.index
    day = index[-1].normalize()
    minute = (index - index.normalize()).total_seconds() // 60
    today = index.normalize() == day
    if not (end <= minute[-1] < last) or index[0] > day + pd.Timedelta(minutes=start):
        return False, None  # outside the entry window, or the loaded candles do not reach back to the range start
    in_range = today & (minute >= start) & (minute < end)
    if not in_range.any():
        return False, None
    high, low = df["high"][in_range].max(), df["low"][in_range].min()
    closes = df["close"][today & (minute >= end)]
    beyond = closes > high if buy else closes < low
    if not beyond.iloc[-1] or beyond.iloc[:-1].any():
        return False, None
    limit = p.get("max_range_pct", s.get("sl_percent"))
    width = (high - low) / closes.iloc[-1] * 100
    if limit and width > limit:
        return False, f"range {width:.2f}% wide (over {limit}%, skipped)"
    label = f"{p.get('start', '03:05')}-{p.get('end', '06:05')}"
    level = f"high {high:.5g}" if buy else f"low {low:.5g}"
    return True, f"first close beyond the {label} range {level} (range {width:.2f}% of price)"

CHECKS = {
    "price_vs_ema": price_vs_ema,
    "rsi_room": rsi_room,
    "engulfing": engulfing,
    "pin_bar": pin_bar,
    "breakout": breakout_check,
    "strong_candle": strong_candle_check,
    "ema_alignment": ema_alignment,
    "bb_touch": bb_touch,
    "momentum_candle": momentum_candle_check,
    "bb_width": bb_width,
    "rsi_level": rsi_level,
    "adx_min": adx_min,
    "session": session,
    "not_extended": not_extended,
    "volume_above_avg": volume_above_avg,
    "supertrend": supertrend_check,
    "rsi_reversal": rsi_reversal,
    "session_range_breakout": session_range_breakout,
}
ACTIONS = ("signal", "alert")
LEVEL_SETTINGS = ("swing_lookback", "sl_atr_buffer", "min_sl_atr", "risk_reward", "sl_percent")
DIRECTION_METHODS = ("trend", "ema_alignment", "none")  # none = no trend filter, both sides


@dataclass
class Rule:
    name: str
    timeframe: str
    check: str
    points: int = 0
    miss_points: int = 0  # added when the check fails (usually 0 or negative)
    trigger: bool = False  # a signal needs at least one trigger
    required: bool = False  # if this check fails, the strategy gives no signal on this candle
    action: str = "signal"  # triggers only: signal = can trade | alert = message only
    enabled: bool = True
    params: dict = field(default_factory=dict)

    def evaluate(self, df: pd.DataFrame, buy: bool, strategy: dict) -> tuple[bool, str | None]:
        ok, reason = CHECKS[self.check](df, buy, self.params, strategy)
        return ok, f"{self.timeframe} {reason}" if reason else None


@dataclass
class Strategy:
    name: str
    direction_timeframe: str
    direction_points: int
    rules: list[Rule]  # enabled rules only, in file order
    direction_method: str = "trend"  # trend = price beyond both EMAs | ema_alignment = fast vs slow EMA | none = both sides
    description: str = ""
    min_confidence: int | None = None  # None = strategy.min_confidence in config.yaml
    cooldown_minutes: int | None = None  # None = strategy.cooldown_minutes in config.yaml
    min_triggers: int = 1  # how many trigger rules must fire together
    entry_timeframe: str | None = None  # None = strategy.entry_timeframe in config.yaml
    confirm_candles: int = 0  # >0: enter only if the next N candles break the signal candle's low (SELL) / high (BUY)
    levels: dict = field(default_factory=dict)  # overrides of the stop-loss / target settings in config.yaml
    max_hold_minutes: int | None = None  # time stop: close the trade at market after this long (None = no limit)
    symbols: list[str] | None = None  # only check these symbols (None = every symbol in config.yaml)
    close_at: str | None = None  # "HH:MM" server time: close the trade at market then, the same day (None = no limit)

    def settings(self, strategy_cfg: dict) -> dict:
        """config.yaml's strategy settings with this strategy's own values on top."""
        own = {
            "min_confidence": self.min_confidence,
            "cooldown_minutes": self.cooldown_minutes,
            "entry_timeframe": self.entry_timeframe,
            **self.levels,
        }
        return {**strategy_cfg, **{k: v for k, v in own.items() if v is not None}}

    def trades_alerts(self) -> "Strategy":
        """Copy where alert triggers can trade - lets the backtester show how alert rules would have done."""
        return replace(self, rules=[replace(r, action="signal") for r in self.rules])


STRATEGY_KEYS = {
    "name", "description", "enabled", "direction", "entry_timeframe", "min_confidence", "cooldown_minutes", "min_triggers",
    "confirm_candles", "levels", "action", "rules", "max_hold_minutes", "close_at", "symbols",
}


def load_strategies(cfg: dict) -> list[Strategy]:
    """The enabled strategies in rules.yaml. The older single-strategy format (direction + rules) still works."""
    spec = cfg["rules"]
    items = spec["strategies"] if "strategies" in spec else [{"name": "main", **spec}]
    strategies, names = [], set()
    for i, item in enumerate(items or []):
        where = f"rules.yaml strategy {item.get('name', i + 1)!r}"
        unknown = set(item) - STRATEGY_KEYS
        if unknown:
            raise ValueError(f"{where}: unknown setting(s) {sorted(unknown)}; allowed: {sorted(STRATEGY_KEYS)}")
        name = item.get("name")
        if not name or name in names:
            raise ValueError(f"{where}: every strategy needs its own name")
        names.add(name)
        bad_levels = set(item.get("levels") or {}) - set(LEVEL_SETTINGS)
        if bad_levels:
            raise ValueError(f"{where}: levels can only set {', '.join(LEVEL_SETTINGS)}, not {sorted(bad_levels)}")
        default_action = item.get("action", "signal")
        if default_action not in ACTIONS:
            raise ValueError(f"{where}: action must be one of {ACTIONS}")
        rules = [_load_rule(r, j, where, cfg, default_action) for j, r in enumerate(item.get("rules") or [])]
        rules = [r for r in rules if r.enabled]
        direction = item.get("direction") or {}
        if direction.get("timeframe") not in cfg["timeframes"]:
            raise ValueError(f"{where}: direction timeframe {direction.get('timeframe')} is not in config.yaml timeframes")
        if item.get("entry_timeframe", cfg["strategy"]["entry_timeframe"]) not in cfg["timeframes"]:
            raise ValueError(f"{where}: entry_timeframe {item['entry_timeframe']} is not in config.yaml timeframes")
        if direction.get("method", "trend") not in DIRECTION_METHODS:
            raise ValueError(f"{where}: direction method must be one of {DIRECTION_METHODS}")
        hold = item.get("max_hold_minutes")
        if hold is not None and (not isinstance(hold, int) or hold <= 0):
            raise ValueError(f"{where}: max_hold_minutes must be a whole number of minutes above 0")
        only = item.get("symbols")
        if only is not None and (not isinstance(only, list) or not all(isinstance(x, str) for x in only)):
            raise ValueError(f"{where}: symbols must be a list like [XAUUSD]")
        close_at = item.get("close_at")
        if close_at is not None:
            try:
                clock_minutes(close_at)
            except (TypeError, ValueError):
                raise ValueError(f"{where}: close_at must be a time like \"18:55\" (server time)") from None
        sl_percent = (item.get("levels") or {}).get("sl_percent")
        if sl_percent is not None and (not isinstance(sl_percent, (int, float)) or not 0 < sl_percent < 50):
            raise ValueError(f"{where}: levels.sl_percent must be a number above 0, e.g. 1.0 for a 1% stop")
        if not any(r.trigger for r in rules):
            raise ValueError(f"{where}: at least one enabled rule must have trigger: true")
        if item.get("enabled", True):
            strategies.append(
                Strategy(
                    name=name,
                    direction_timeframe=direction["timeframe"],
                    direction_points=direction.get("points", 0),
                    rules=rules,
                    direction_method=direction.get("method", "trend"),
                    description=item.get("description", ""),
                    min_confidence=item.get("min_confidence"),
                    cooldown_minutes=item.get("cooldown_minutes"),
                    min_triggers=item.get("min_triggers", 1),
                    entry_timeframe=item.get("entry_timeframe"),
                    confirm_candles=int(item.get("confirm_candles", 0) or 0),
                    levels=dict(item.get("levels") or {}),
                    max_hold_minutes=hold,
                    close_at=str(close_at) if close_at is not None else None,
                    symbols=list(only) if only is not None else None,
                )
            )
    if not strategies:
        raise ValueError("rules.yaml: no enabled strategy")
    return strategies


def _load_rule(r: dict, j: int, where: str, cfg: dict, default_action: str) -> Rule:
    where = f"{where} rule {r.get('name', j + 1)!r}"
    allowed = {f.name for f in fields(Rule)}
    unknown = set(r) - allowed
    if unknown:
        raise ValueError(f"{where}: unknown setting(s) {sorted(unknown)}; allowed: {sorted(allowed)}")
    if r.get("trigger") and "action" not in r:
        r = {**r, "action": default_action}
    try:
        rule = Rule(**r)
    except TypeError as e:
        raise ValueError(f"{where}: {e}") from None
    if rule.check not in CHECKS:
        raise ValueError(f"{where}: unknown check {rule.check!r}; available: {', '.join(CHECKS)}")
    if rule.timeframe not in cfg["timeframes"]:
        raise ValueError(f"{where}: timeframe {rule.timeframe} is not in config.yaml timeframes")
    if rule.action not in ACTIONS:
        raise ValueError(f"{where}: action must be one of {ACTIONS}")
    if rule.action != "signal" and not rule.trigger:
        raise ValueError(f"{where}: action only applies to trigger rules")
    return rule
