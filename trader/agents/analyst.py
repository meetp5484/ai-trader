"""Agent 2 - Pattern Analyst.

Checks every strategy in rules.yaml on its own; each one can give its own signal. Inside a strategy:
  1. The direction timeframe (H1) sets the side: only BUY in an uptrend, only SELL in a downtrend.
  2. Setup rules add or remove points; a required rule that fails stops the strategy for this candle.
  3. At least one trigger rule (M5: engulfing, pin bar, Bollinger touch ...) must fire in the trend direction.
Triggers with action "signal" can be traded; triggers with action "alert" only produce a message.

Stop-loss goes behind the recent swing (with an ATR buffer); take-profit = risk x risk_reward.
Optionally, Claude reviews the 3 chart images and can veto the signal.
"""
import logging
import os
from dataclasses import asdict, dataclass, field

import pandas as pd
import yaml

from ..bus import MessageBus
from ..config import ROOT
from ..data import TIMEFRAME_MINUTES
from ..indicators import atr, ema
from ..rules import Strategy, clock_minutes, load_strategies

log = logging.getLogger("analyst")


@dataclass
class Signal:
    symbol: str
    side: str  # BUY or SELL
    entry: float
    sl: float
    tp: float
    confidence: int
    reasons: list[str]
    candle_time: str
    charts: dict[str, str] = field(default_factory=dict)
    ai_review: dict | None = None
    triggers: list[str] = field(default_factory=list)  # names of the trigger rules that fired
    action: str = "signal"  # signal = can be traded | alert = message only
    strategy: str = ""  # which strategy in rules.yaml gave this signal
    confirm_price: float | None = None  # wait until price breaks this (signal candle's low for SELL, high for BUY)
    confirm_minutes: int = 0  # ... within this many minutes, or there is no trade
    max_hold_minutes: int | None = None  # time stop from the strategy: close at market after this long
    close_at: str | None = None  # the strategy closes the trade at this server time (sets max_hold_minutes)

    def message(self, footer: str | None = None) -> str:
        if self.action == "alert":
            title = f"👀 Pattern alert: {self.side} {self.symbol}  ({self.confidence}% confidence)"
            footer = footer or "Alert only - this rule does not place orders."
        else:
            title = f"{'📈' if self.side == 'BUY' else '📉'} {self.side} {self.symbol}  ({self.confidence}% confidence)"
            footer = footer or "Signal only - no order was placed."
        lines = [
            title,
            *([f"Strategy: {self.strategy}"] if self.strategy else []),
            f"Entry: {self.entry}",
            f"Stop-loss: {self.sl}  ({distance(self.symbol, self.entry, self.sl)} risk)",
            f"Target: {self.tp}  ({distance(self.symbol, self.entry, self.tp)} reward{reward_ratio(self.entry, self.sl, self.tp)})",
            "",
            "Why:",
            *[f"• {r}" for r in self.reasons],
        ]
        if self.ai_review:
            verdict = "agrees" if self.ai_review["agree"] else "disagrees"
            lines += ["", f"🤖 AI review {verdict} ({self.ai_review['confidence']}%): {self.ai_review['comment']}"]
        if self.close_at and self.max_hold_minutes:
            lines += ["", f"⏱ Time stop: close at market at {self.close_at} server time (in {self.max_hold_minutes} min) if neither level is hit"]
        elif self.max_hold_minutes:
            lines += ["", f"⏱ Time stop: close at market after {self.max_hold_minutes} min if neither level is hit"]
        lines += ["", f"Candle: {self.candle_time}", footer]
        return "\n".join(lines)


def confirmed_levels(signal: Signal, price: float) -> tuple[float, float, float]:
    """(entry, sl, tp) when a confirmation break fills at `price`: same stop, target keeps the signal's risk-reward."""
    rr = abs(signal.tp - signal.entry) / abs(signal.entry - signal.sl)
    risk = abs(price - signal.sl)
    tp = price + rr * risk if signal.side == "BUY" else price - rr * risk
    digits = price_digits(price)
    return round(price, digits), signal.sl, round(tp, digits)


METALS = ("XAU", "XAG", "XPT", "XPD")


def pip_size(symbol: str) -> float | None:
    """Pip of a forex pair: 0.01 for JPY pairs, else 0.0001. None for metals and anything else (no common pip)."""
    name = symbol.upper()
    if len(name) < 6 or not name[:6].isalpha() or name.startswith(METALS):
        return None
    return 0.01 if "JPY" in name[:6] else 0.0001


def distance(symbol: str, entry: float, level: float) -> str:
    """How far a level is from the entry: "32.5 pips" for forex, "$42.96" for gold/silver (price units otherwise)."""
    gap = abs(level - entry)
    size = pip_size(symbol)
    if size:
        return f"{gap / size:.1f} pips"
    return f"${gap:,.2f}" if symbol.upper()[3:6] == "USD" else f"{gap:.{price_digits(entry)}f}"


def reward_ratio(entry: float, sl: float, tp: float) -> str:
    """", 1:2.0" - the target's distance in units of the stop's distance (empty if the stop is at the entry)."""
    risk = abs(entry - sl)
    return f", 1:{abs(tp - entry) / risk:.1f}" if risk else ""


def price_digits(price: float) -> int:
    if price >= 1000:
        return 2
    if price >= 10:
        return 3
    return 5


class PatternAnalyst:
    name = "analyst"

    def __init__(self, bus: MessageBus, cfg: dict, reviewer=None, ai_levels=None):
        self.bus = bus
        self.cfg = cfg
        self.reviewer = reviewer
        self.ai_levels = ai_levels  # optional AILevels: a local AI picks stop-loss and target
        self.strategies: list[Strategy] = load_strategies(cfg)
        self.rules_path = ROOT / cfg["strategy"].get("rules_file", "rules.yaml")
        self._rules_mtime = self._rules_file_time()
        self._last_signal: dict[tuple[str, str, str, str], pd.Timestamp] = {}
        bus.register(self)

    def reload_rules(self) -> str | None:
        """Pick up edits to rules.yaml while the bot runs (e.g. a strategy switched on or off).

        Returns a message for you when the file changed, else None. A file with a mistake is not used:
        the previous rules stay active and the message says what is wrong.
        """
        mtime = self._rules_file_time()
        if mtime is None or mtime == self._rules_mtime:
            return None
        self._rules_mtime = mtime
        try:
            with open(self.rules_path, encoding="utf-8") as f:
                rules = yaml.safe_load(f)
            strategies = load_strategies({**self.cfg, "rules": rules})
        except Exception as e:
            log.error("rules.yaml changed but can't be used (%s) - keeping the previous rules", e)
            self.bus.publish(self.name, "error", {"error": f"rules.yaml: {e}"})
            return f"⚠️ rules.yaml has a mistake, so the previous rules are still used:\n{e}"
        before = [s.name for s in self.strategies]
        self.strategies = strategies
        self.cfg["rules"] = rules
        now = [s.name for s in strategies]
        log.info("rules.yaml reloaded - strategies on: %s (before: %s)", now, before)
        self.bus.publish(self.name, "rules_reloaded", {"strategies": now, "before": before})
        return f"📋 rules.yaml reloaded - strategies on: {', '.join(now)}"

    def _rules_file_time(self) -> float | None:
        try:
            return os.path.getmtime(self.rules_path)
        except OSError:
            return None

    def run(self) -> list[Signal]:
        signals = []
        for symbol in self.cfg["symbols"]:
            try:
                found = self.analyse_all(symbol)
            except KeyError:
                continue  # observer had no data for this symbol this cycle
            except Exception as e:
                log.exception("Failed to analyse %s", symbol)
                self.bus.publish(self.name, "error", {"symbol": symbol, "error": str(e)})
                continue
            # Best first: if two strategies fire on one symbol, the stronger one reaches the Risk Manager first
            for signal in sorted(found, key=lambda x: (x.action != "signal", -x.confidence)):
                if signal.action == "signal" and self.reviewer and not self._passes_review(signal):
                    continue
                self.bus.publish(self.name, signal.action, asdict(signal))  # topic "signal" or "alert"
                signals.append(signal)
        return signals

    def analyse(self, symbol: str, strategies: list[str] | None = None) -> Signal | None:
        """The best signal on this candle: the strongest tradeable one, else the strongest alert, else None."""
        found = self.analyse_all(symbol, strategies)
        pool = [x for x in found if x.action == "signal"] or found
        return max(pool, key=lambda x: x.confidence) if pool else None

    def analyse_all(self, symbol: str, strategies: list[str] | None = None) -> list[Signal]:
        """One signal (or none) per strategy. `strategies` limits it to those names."""
        candles: dict[str, pd.DataFrame] = {}
        trends: dict[str, str] = {}

        def get(tf: str) -> pd.DataFrame:
            if tf not in candles:
                candles[tf] = self.bus.ask(self.name, "observer", "candles", symbol=symbol, timeframe=tf)
            return candles[tf]

        def trend_of(tf: str) -> str:
            if tf not in trends:
                trends[tf] = self.bus.ask(self.name, "observer", "trend", symbol=symbol, timeframe=tf)
            return trends[tf]

        found = []
        for strategy in self.strategies:
            if strategies and strategy.name not in strategies:
                continue
            if strategy.symbols is not None and symbol not in strategy.symbols:
                continue
            signal = self._evaluate(strategy, symbol, get, trend_of)
            if signal is not None:
                found.append(signal)
        return found

    def _evaluate(self, strategy: Strategy, symbol: str, get, trend_of) -> Signal | None:
        """Tradeable signal if a "signal" trigger scores enough, else an alert if an "alert" trigger does, else None."""
        s = strategy.settings(self.cfg["strategy"])

        # 1. Direction from the higher timeframe
        tf = strategy.direction_timeframe
        if strategy.direction_method == "none":  # no trend filter: look for a BUY setup, then a SELL setup
            for buy in (True, False):
                found = self._score_side(strategy, symbol, get, s, buy, [f"no trend filter ({'BUY' if buy else 'SELL'} setup)"])
                if found is not None:
                    return found
            return None
        if strategy.direction_method == "ema_alignment":  # trend flow: stays put through normal pullbacks
            close = get(tf)["close"]
            direction = "up" if ema(close, s["ema_fast"]).iloc[-1] > ema(close, s["ema_slow"]).iloc[-1] else "down"
            label = "trend flow"
        else:
            direction = trend_of(tf)
            label = "trend"
        if direction == "range":
            return None
        buy = direction == "up"
        reasons = [f"{tf} {label} is {direction} (EMA {s['ema_fast']} {'>' if buy else '<'} EMA {s['ema_slow']})"]
        return self._score_side(strategy, symbol, get, s, buy, reasons)

    def _score_side(self, strategy: Strategy, symbol: str, get, s: dict, buy: bool, reasons: list) -> Signal | None:
        """Score one side (BUY or SELL) of a strategy: required rules, points, triggers, levels."""
        side = "BUY" if buy else "SELL"
        score = strategy.direction_points

        # 2. Setup rules add or remove points (required ones must pass); 3. trigger rules are collected by action
        fired: dict[str, list] = {"signal": [], "alert": []}
        for rule in strategy.rules:
            ok, reason = rule.evaluate(get(rule.timeframe), buy, s)
            if rule.required and not ok:
                return None
            if rule.trigger:
                if ok:
                    fired[rule.action].append((rule, reason))
                continue
            score += rule.points if ok else rule.miss_points
            if reason:
                reasons.append(reason)

        # Alert triggers are scored on their own, so they never change which trades are taken
        for action in ("signal", "alert"):
            hits = fired[action]
            if len(hits) < max(1, strategy.min_triggers):
                continue
            confidence = max(0, min(100, score + sum(rule.points for rule, _ in hits)))
            if confidence < s["min_confidence"]:
                continue
            entry_df = get(s["entry_timeframe"])
            candle_time = entry_df.index[-1]
            hold = strategy.max_hold_minutes
            if strategy.close_at:  # minutes from this candle's close to today's close_at
                closed = candle_time + pd.Timedelta(minutes=TIMEFRAME_MINUTES[s["entry_timeframe"]])
                until = int((candle_time.normalize() + pd.Timedelta(minutes=clock_minutes(strategy.close_at)) - closed).total_seconds() // 60)
                if until <= 0:
                    return None  # too late in the day for this strategy
                hold = min(hold, until) if hold else until
            if self._cooling_down((strategy.name, symbol, side, action), candle_time, s["cooldown_minutes"]):
                return None
            entry, sl, tp = self.levels(entry_df, buy, s)
            signal_reasons = reasons + [reason for _, reason in hits if reason]
            charts = self.bus.ask(self.name, "observer", "charts", symbol=symbol)
            if self.ai_levels:
                sl, tp, note = self.ai_levels.choose(
                    symbol, side, entry, sl, tp, float(atr(entry_df, s["atr_period"]).iloc[-1]), price_digits(entry),
                    signal_reasons, {tf: get(tf) for tf in self.cfg["timeframes"]}, charts,
                )
                signal_reasons.append(note)
            return Signal(
                symbol=symbol,
                side=side,
                entry=entry,
                sl=sl,
                tp=tp,
                confidence=confidence,
                reasons=signal_reasons,
                candle_time=candle_time.strftime("%Y-%m-%d %H:%M"),
                charts=charts,
                triggers=[rule.name for rule, _ in hits],
                action=action,
                strategy=strategy.name,
                confirm_price=(float(entry_df["high" if buy else "low"].iloc[-1]) if strategy.confirm_candles else None),
                confirm_minutes=strategy.confirm_candles * TIMEFRAME_MINUTES[s["entry_timeframe"]],
                max_hold_minutes=hold,
                close_at=strategy.close_at,
            )
        return None

    def _cooling_down(self, key: tuple, candle_time: pd.Timestamp, minutes: int) -> bool:
        """Don't repeat the same idea every 5 minutes: True if it was signalled within cooldown_minutes."""
        last = self._last_signal.get(key)
        if last is not None and candle_time - last < pd.Timedelta(minutes=minutes):
            return True
        self._last_signal[key] = candle_time
        return False

    def levels(self, df: pd.DataFrame, buy: bool, settings: dict | None = None) -> tuple[float, float, float]:
        """Entry at the last close, SL behind the recent swing (at least min_sl_atr away), TP at risk x RR."""
        s = settings or self.cfg["strategy"]
        entry = float(df["close"].iloc[-1])
        if s.get("sl_percent"):  # fixed stop: a % of the entry price
            risk = entry * s["sl_percent"] / 100
            sl = entry - risk if buy else entry + risk
            tp = entry + risk * s["risk_reward"] if buy else entry - risk * s["risk_reward"]
            digits = price_digits(entry)
            return round(entry, digits), round(sl, digits), round(tp, digits)
        a = float(atr(df, s["atr_period"]).iloc[-1])
        recent = df.tail(s["swing_lookback"])
        if buy:
            sl = min(recent["low"].min() - s["sl_atr_buffer"] * a, entry - s["min_sl_atr"] * a)
            tp = entry + (entry - sl) * s["risk_reward"]
        else:
            sl = max(recent["high"].max() + s["sl_atr_buffer"] * a, entry + s["min_sl_atr"] * a)
            tp = entry - (sl - entry) * s["risk_reward"]
        digits = price_digits(entry)
        return round(entry, digits), round(sl, digits), round(tp, digits)

    def _passes_review(self, signal: Signal) -> bool:
        review = self.reviewer.review(signal)
        if review is None:
            signal.reasons.append("AI review unavailable - rules only")
            return True
        signal.ai_review = review
        threshold = self.cfg["ai_review"]["veto_below"]
        if not review["agree"] or review["confidence"] < threshold:
            log.info("AI vetoed %s %s: %s", signal.side, signal.symbol, review["comment"])
            self.bus.publish(self.name, "signal_vetoed", asdict(signal))
            return False
        return True

    def answer(self, question: str, **kwargs):
        if question == "recent_signals":
            return self.bus.latest("signal", kwargs.get("limit", 10))
        raise ValueError(f"Analyst can't answer {question!r}")
