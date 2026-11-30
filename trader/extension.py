"""Target extension: when a trade is close to its target and the move still looks strong, push the target
1R further (2R -> 3R -> 4R, never beyond max_rr) and lock profit with the stop at the same time.

Settings: target_extension in config.yaml. Used live by the Trade Manager and by the backtester, so the
backtest tests exactly what trades. Example, SELL entry 4000, stop 4010 (1R = 10), lock_rr [1, 2]:
  price 3982 (90% of the 2R target 3980), checks pass -> target 3970 (3R), stop 3990 (+1R locked)
  price 3973 (90% of 3970), checks pass                -> target 3960 (4R), stop 3980 (+2R locked)
"""
from dataclasses import dataclass, field
from typing import Callable

import pandas as pd

from .indicators import adx, ema


@dataclass
class Extension:
    tp: float
    sl: float
    rr: float  # the new target, in R
    lock_r: float  # profit the new stop locks, in R
    reasons: list[str] = field(default_factory=list)


def plan_extension(
    side: str,
    entry: float,
    risk: float,
    base_rr: float,
    tp: float,
    sl: float,
    price: float,
    candles: Callable[[str], pd.DataFrame],
    ext: dict,
    strategy: dict,
    digits: int,
) -> tuple[Extension | None, str]:
    """(the extension to make, or None; why). `risk` = the trade's first stop distance (1R) in price units,
    `base_rr` = its original target in R, `price` = where it would close now, `candles(tf)` = closed candles."""
    buy = side == "BUY"
    if risk <= 0 or tp == entry:
        return None, "unknown risk"
    step, max_rr = ext.get("step_rr", 1.0), ext.get("max_rr", 4.0)
    current_rr = abs(tp - entry) / risk
    if current_rr + step > max_rr + 1e-9:
        return None, f"target already {current_rr:.1f}R (max {max_rr:g}R)"
    progress = ((price - entry) if buy else (entry - price)) / abs(tp - entry)
    if progress < ext.get("trigger_pct", 90) / 100:
        return None, f"{progress:.0%} of the way to the target"

    passed, failed = _checks(buy, price, entry + (1 if buy else -1) * (current_rr + step) * risk, candles, ext, strategy)
    if failed:
        return None, "not extended: " + "; ".join(failed)

    done = max(0, round((current_rr - base_rr) / step))  # extensions already made on this trade
    locks = list(ext.get("lock_rr", [1, 2])) or [0]
    lock = locks[done] if done < len(locks) else locks[-1] + (done - len(locks) + 1) * step
    lock = max(0.0, min(lock, current_rr - step))  # never above the old target - 1R (a 1R target locks breakeven)
    new_rr = current_rr + step
    new_tp = round(entry + (new_rr if buy else -new_rr) * risk, digits)
    new_sl = round(entry + (lock if buy else -lock) * risk, digits)
    if (buy and new_sl < sl) or (not buy and new_sl > sl):
        new_sl = sl  # the stop is already tighter: keep it
    return Extension(new_tp, new_sl, new_rr, lock, passed), f"extend to {new_rr:g}R, lock +{lock:g}R"


def _checks(buy: bool, price: float, new_tp: float, candles, ext: dict, s: dict) -> tuple[list[str], list[str]]:
    """Is the move likely to reach the new target? Returns (reasons passed, reasons failed)."""
    passed, failed = [], []
    for tf in ext.get("trend_timeframes", ["H1", "H4"]):
        close = candles(tf)["close"]
        ok = (ema(close, s["ema_fast"]).iloc[-1] > ema(close, s["ema_slow"]).iloc[-1]) == buy
        (passed if ok else failed).append(f"{tf} trend flow {'with' if ok else 'against'} the trade")

    entry_tf = ext.get("timeframe", "M15")
    df = candles(entry_tf)
    value, plus_di, minus_di = (x.iloc[-1] for x in adx(df, 14))
    ok = value >= ext.get("min_adx", 25) and (plus_di > minus_di) == buy
    (passed if ok else failed).append(f"{entry_tf} ADX {value:.0f}{'' if ok else ' (too weak or against)'}")

    last = df.iloc[-1]
    ok = last.close > last.open if buy else last.close < last.open
    (passed if ok else failed).append(f"last {entry_tf} candle {'closed toward the target' if ok else 'turned against the trade'}")

    h1 = candles(ext.get("room_timeframe", "H1")).tail(ext.get("room_lookback", 50))
    blocker = h1["high"].max() if buy else h1["low"].min()
    blocked = (price < blocker < new_tp) if buy else (new_tp < blocker < price)
    if blocked:
        failed.append(f"recent {'high' if buy else 'low'} {blocker:.5g} is in the way of the new target")
    else:
        passed.append("no recent high/low in the way")

    cutoff = ext.get("friday_cutoff_hour", 20)
    t = df.index[-1]
    if cutoff is not None and t.weekday() == 4 and t.hour >= cutoff:
        failed.append("Friday evening - no extension before the weekend")
    return passed, failed
