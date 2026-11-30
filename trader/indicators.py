"""Indicators and candlestick patterns. Every function looks at CLOSED candles only."""
import pandas as pd


def ema(series: pd.Series, period: int) -> pd.Series:
    return series.ewm(span=period, adjust=False).mean()


def rsi(close: pd.Series, period: int = 14) -> pd.Series:
    delta = close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / period, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / period, adjust=False).mean()
    rs = gain / loss.replace(0, float("nan"))
    return (100 - 100 / (1 + rs)).fillna(100)


def atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    prev_close = df["close"].shift()
    true_range = pd.concat(
        [df["high"] - df["low"], (df["high"] - prev_close).abs(), (df["low"] - prev_close).abs()], axis=1
    ).max(axis=1)
    return true_range.ewm(alpha=1 / period, adjust=False).mean()


def trend(df: pd.DataFrame, fast: int = 20, slow: int = 50) -> str:
    """'up' when price > fast EMA > slow EMA and the slow EMA is rising; 'down' is the mirror; else 'range'."""
    close = df["close"]
    ema_fast, ema_slow = ema(close, fast), ema(close, slow)
    slope = ema_slow.iloc[-1] - ema_slow.iloc[-6]
    if close.iloc[-1] > ema_fast.iloc[-1] > ema_slow.iloc[-1] and slope > 0:
        return "up"
    if close.iloc[-1] < ema_fast.iloc[-1] < ema_slow.iloc[-1] and slope < 0:
        return "down"
    return "range"


def bullish_engulfing(df: pd.DataFrame) -> bool:
    prev, cur = df.iloc[-2], df.iloc[-1]
    return prev.close < prev.open and cur.close > cur.open and cur.close >= prev.open and cur.open <= prev.close


def bearish_engulfing(df: pd.DataFrame) -> bool:
    prev, cur = df.iloc[-2], df.iloc[-1]
    return prev.close > prev.open and cur.close < cur.open and cur.close <= prev.open and cur.open >= prev.close


def bullish_pin_bar(df: pd.DataFrame) -> bool:
    """Hammer: long lower wick (rejection of lower prices), close in the top third."""
    c = df.iloc[-1]
    rng = c.high - c.low
    if rng <= 0:
        return False
    body = abs(c.close - c.open)
    lower_wick = min(c.open, c.close) - c.low
    return lower_wick >= 2 * body and lower_wick >= 0.6 * rng and c.close >= c.low + 2 / 3 * rng


def bearish_pin_bar(df: pd.DataFrame) -> bool:
    """Shooting star: long upper wick, close in the bottom third."""
    c = df.iloc[-1]
    rng = c.high - c.low
    if rng <= 0:
        return False
    body = abs(c.close - c.open)
    upper_wick = c.high - max(c.open, c.close)
    return upper_wick >= 2 * body and upper_wick >= 0.6 * rng and c.close <= c.high - 2 / 3 * rng


def breakout(df: pd.DataFrame, lookback: int = 20) -> str | None:
    """'up' if the last candle closed above the previous `lookback` candles' high, 'down' for the low."""
    window = df.iloc[-lookback - 1:-1]
    last = df["close"].iloc[-1]
    if last > window["high"].max():
        return "up"
    if last < window["low"].min():
        return "down"
    return None


def strong_candle(df: pd.DataFrame, min_body: float = 0.0, max_body: float = float("inf")) -> str | None:
    """The share market project's rule: 'up' / 'down' when the last candle swallows the previous one.

    - the two candles have opposite colours, and the previous body sits inside the last candle;
    - the last candle's body is bigger than the wick at its closing end (it closed near its extreme);
    - the last body is between min_body and max_body (price units).
    """
    prev, cur = df.iloc[-2], df.iloc[-1]
    body = abs(cur.close - cur.open)
    if not min_body < body < max_body:
        return None
    if cur.close > cur.open and prev.close < prev.open:  # green after red
        inside = prev.open < cur.close and prev.close >= cur.open and prev.high <= cur.high
        if inside and body > cur.high - cur.close:
            return "up"
    if cur.close < cur.open and prev.close > prev.open:  # red after green
        inside = prev.open > cur.close and prev.close <= cur.open and prev.low >= cur.low
        if inside and body > cur.close - cur.low:
            return "down"
    return None


def bollinger(
    close: pd.Series, period: int = 20, std: float = 2.0, lower_std: float | None = None
) -> tuple[pd.Series, pd.Series, pd.Series]:
    """Bollinger Bands: (middle = SMA, upper = middle + std x deviation, lower = middle - lower_std x deviation).

    lower_std defaults to std (symmetric bands).
    """
    middle = close.rolling(period).mean()
    deviation = close.rolling(period).std(ddof=0)
    return middle, middle + std * deviation, middle - (std if lower_std is None else lower_std) * deviation


def momentum_candle(df: pd.DataFrame, atr_value: float, min_body_pct: float = 0.6, min_body_atr: float = 0.6) -> str | None:
    """'up' for a strong green candle, 'down' for a strong red one, else None.

    Strong = the body is at least min_body_pct of the candle's range AND at least min_body_atr x ATR,
    and it closed in the outer third (near its high for green, near its low for red).
    """
    c = df.iloc[-1]
    rng = c.high - c.low
    if rng <= 0:
        return None
    body = abs(c.close - c.open)
    if body < min_body_pct * rng or body < min_body_atr * atr_value:
        return None
    if c.close > c.open and c.close >= c.high - rng / 3:
        return "up"
    if c.close < c.open and c.close <= c.low + rng / 3:
        return "down"
    return None


def adx(df: pd.DataFrame, period: int = 14) -> tuple[pd.Series, pd.Series, pd.Series]:
    """Average Directional Index (Wilder): (ADX, +DI, -DI). ADX above ~20-25 = the market is trending."""
    high, low, close = df["high"], df["low"], df["close"]
    up, down = high.diff(), -low.diff()
    plus_dm = up.where((up > down) & (up > 0), 0.0)
    minus_dm = down.where((down > up) & (down > 0), 0.0)
    tr = pd.concat([high - low, (high - close.shift()).abs(), (low - close.shift()).abs()], axis=1).max(axis=1)
    smooth = lambda s: s.ewm(alpha=1 / period, adjust=False).mean()  # noqa: E731
    atr_ = smooth(tr).replace(0, float("nan"))
    plus_di, minus_di = 100 * smooth(plus_dm) / atr_, 100 * smooth(minus_dm) / atr_
    dx = 100 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, float("nan"))
    return smooth(dx.fillna(0)), plus_di.fillna(0), minus_di.fillna(0)


def supertrend(df: pd.DataFrame, period: int = 10, multiplier: float = 3.0) -> tuple[pd.Series, pd.Series]:
    """Supertrend: (line, direction). direction +1 = uptrend (price above the line), -1 = downtrend.

    The line trails price by multiplier x ATR and only flips when a close crosses it.
    """
    high, low, close = df["high"].to_numpy(), df["low"].to_numpy(), df["close"].to_numpy()
    mid = (high + low) / 2
    band = multiplier * atr(df, period).to_numpy()
    upper, lower = mid + band, mid - band
    final_upper, final_lower = upper.copy(), lower.copy()
    direction = [1] * len(close)
    for i in range(1, len(close)):
        if not (upper[i] < final_upper[i - 1] or close[i - 1] > final_upper[i - 1]):
            final_upper[i] = final_upper[i - 1]
        if not (lower[i] > final_lower[i - 1] or close[i - 1] < final_lower[i - 1]):
            final_lower[i] = final_lower[i - 1]
        if close[i] > final_upper[i - 1]:
            direction[i] = 1
        elif close[i] < final_lower[i - 1]:
            direction[i] = -1
        else:
            direction[i] = direction[i - 1]
    line = [final_lower[i] if d == 1 else final_upper[i] for i, d in enumerate(direction)]
    return pd.Series(line, index=df.index), pd.Series(direction, index=df.index)
