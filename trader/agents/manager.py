"""Trade Manager - watches the bot's open trades after every candle and tightens the stop-loss.

A trade is reviewed when, on the last closed candle of the entry timeframe (M5):
  - a big candle closed (high - low >= big_candle_atr x ATR), in the trade's favour or against it, or
  - the price is near the target (at least near_target_pct % of the way from entry to target).
The local AI (Ollama) suggests the new stop-loss. When it isn't available, or its answer fails the
checks, a simple rule is used instead:
  - near target:           lock lock_profit_pct % of the open profit
  - big candle in favour:  stop just behind that candle (below its low for a BUY, above its high for a SELL)
  - big candle against:    leave the stop where it is
Every new stop must be tighter than the current one (it never moves further away) and stay at least
min_gap_atr x ATR, and the broker's minimum distance, from the current price.
"""
import logging
from dataclasses import dataclass

import pandas as pd

from ..broker import Position
from ..bus import MessageBus
from ..extension import plan_extension
from ..indicators import atr

log = logging.getLogger("manager")

MIN_STEP_ATR = 0.1  # ignore moves smaller than this many ATRs (not worth a message)
EVENT_TEXT = {
    "big_candle_for": "big candle in the trade's favour",
    "big_candle_against": "big candle against the trade",
    "near_target": "price is near the target",
}


@dataclass
class Review:
    position: Position
    events: list[str]
    price: float  # where the trade would close now (bid for a BUY, ask for a SELL)
    progress: float  # 0 = at entry, 1 = at target, negative = in loss
    atr: float
    min_gap: float
    digits: int


def check_new_stop(side: str, current_sl: float, new_sl: float, price: float, atr_value: float, min_gap: float) -> str | None:
    """None if the new stop-loss is acceptable, else what is wrong with it."""
    buy = side == "BUY"
    if current_sl:
        step = new_sl - current_sl if buy else current_sl - new_sl
        if step < 0:
            return f"{new_sl} would move the stop further away than {current_sl}"
        if step < MIN_STEP_ATR * atr_value:
            return f"{new_sl} is only a tiny change from {current_sl}"
    if buy and new_sl > price - min_gap:
        return f"{new_sl} is too close to the price {price} (must be below {price - min_gap:.6g})"
    if not buy and new_sl < price + min_gap:
        return f"{new_sl} is too close to the price {price} (must be above {price + min_gap:.6g})"
    return None


class TradeManager:
    name = "manager"

    def __init__(self, broker, bus: MessageBus, notifier, cfg: dict, advisor=None):
        tm = cfg["trade_manager"]
        s = cfg["strategy"]
        self.broker = broker
        self.bus = bus
        self.notifier = notifier
        self.advisor = advisor  # optional AIStopAdvisor
        self.timeframe = s["entry_timeframe"]
        self.atr_period = s["atr_period"]
        self.sl_atr_buffer = s["sl_atr_buffer"]
        self.big_candle_atr = tm.get("big_candle_atr", 2.0)
        self.near_target = tm.get("near_target_pct", 75) / 100
        self.min_gap_atr = tm.get("min_gap_atr", 0.5)
        self.lock_profit = tm.get("lock_profit_pct", 50) / 100
        ext = cfg.get("target_extension") or {}
        self.extension = ext if ext.get("enabled") else None  # push the target further on strong moves
        self.strategy_cfg = s
        self._reviewed: dict[int, pd.Timestamp] = {}  # ticket -> last candle reviewed
        bus.register(self)

    def run(self) -> None:
        """Called after every candle close: review each open trade once per candle."""
        try:
            positions = self.broker.positions()
        except Exception:
            log.exception("Could not read open positions")
            return
        for p in positions:
            try:
                self._manage(p)
            except KeyError:
                continue  # no candles for this symbol (not in config.yaml symbols)
            except Exception:
                log.exception("Could not manage trade #%s", p.ticket)
        open_tickets = {p.ticket for p in positions}
        self._reviewed = {t: c for t, c in self._reviewed.items() if t in open_tickets}

    def _manage(self, p: Position) -> None:
        df = self.bus.ask(self.name, "observer", "candles", symbol=p.symbol, timeframe=self.timeframe)
        if self._reviewed.get(p.ticket) == df.index[-1]:
            return
        self._reviewed[p.ticket] = df.index[-1]
        if self.extension and self._try_extend(p):
            return
        review = self.review(p, df)
        if review is None:
            return
        new_sl, why = self.decide(review)
        if new_sl is None:
            log.info("#%s %s %s: stop stays at %s (%s)", p.ticket, p.side, p.symbol, p.sl, why)
            return
        old_sl = p.sl
        result = self.broker.modify_sl(p, new_sl)
        if not result.ok:
            log.warning("Could not move the stop on #%s to %s: %s", p.ticket, new_sl, result.message)
            return
        self.bus.publish(
            self.name,
            "stop_moved",
            {"ticket": p.ticket, "symbol": p.symbol, "side": p.side, "old_sl": old_sl, "new_sl": new_sl,
             "price": review.price, "events": review.events, "why": why},
        )
        log.info("Stop moved on #%s %s %s: %s -> %s (%s)", p.ticket, p.side, p.symbol, old_sl, new_sl, why)
        safe = new_sl >= p.open_price if p.side == "BUY" else new_sl <= p.open_price
        self.notifier.send(
            f"🔒 {p.side} {p.symbol} #{p.ticket}: stop-loss moved {old_sl} → {new_sl}\n"
            f"Why: {', '.join(EVENT_TEXT[e] for e in review.events)} ({review.progress:.0%} of the way to target)\n"
            f"{why}" + ("\nThe stop is past the entry now: this trade can no longer lose (except for gaps)." if safe else "")
        )

    def _trade_risk(self, p: Position) -> tuple[float, float]:
        """(1R in price units, original target in R) of an open trade, from the bot's order record."""
        for m in self.bus.latest("order_opened", 500):
            payload = m["payload"]
            if payload.get("ticket") == p.ticket:
                signal = payload["signal"]
                base_rr = abs(signal["tp"] - signal["entry"]) / abs(signal["entry"] - signal["sl"])
                return float(payload["risk"]), base_rr
        if (p.sl < p.open_price) if p.side == "BUY" else (p.sl > p.open_price):  # stop not moved yet
            risk = abs(p.open_price - p.sl)
            return risk, abs(p.tp - p.open_price) / risk
        return abs(p.tp - p.open_price) / 2, 2.0  # no record: assume the usual 1:2

    def _try_extend(self, p: Position) -> bool:
        """Near the target with the move still strong: push the target 1R further and lock profit. True if done."""
        if not p.tp:
            return False
        risk, base_rr = self._trade_risk(p)
        tick = self.broker.tick(p.symbol)
        price = tick.bid if p.side == "BUY" else tick.ask
        spec = self.broker.spec(p.symbol)
        candles = lambda tf: self.bus.ask(self.name, "observer", "candles", symbol=p.symbol, timeframe=tf)  # noqa: E731
        plan, why = plan_extension(p.side, p.open_price, risk, base_rr, p.tp, p.sl, price, candles,
                                   self.extension, self.strategy_cfg, spec.digits)
        if plan is None:
            if why.startswith("not extended"):
                log.info("#%s %s %s near target, %s", p.ticket, p.side, p.symbol, why)
            return False
        gap = max(self.min_gap_atr * float(atr(candles(self.timeframe), self.atr_period).iloc[-1]), spec.min_stop_distance)
        if plan.sl != p.sl and abs(price - plan.sl) < gap:
            log.info("#%s: new stop %s too close to the price %s - not extended", p.ticket, plan.sl, price)
            return False
        old_sl, old_tp = p.sl, p.tp
        result = self.broker.modify_levels(p, plan.sl, plan.tp)
        if not result.ok:
            log.warning("Could not extend #%s: %s", p.ticket, result.message)
            return False
        self.bus.publish(self.name, "target_extended", {
            "ticket": p.ticket, "symbol": p.symbol, "side": p.side, "old_tp": old_tp, "new_tp": plan.tp,
            "old_sl": old_sl, "new_sl": plan.sl, "rr": plan.rr, "lock_r": plan.lock_r, "price": price, "why": plan.reasons,
        })
        log.info("Target extended on #%s %s %s: tp %s -> %s (%gR), sl %s -> %s", p.ticket, p.side, p.symbol,
                 old_tp, plan.tp, plan.rr, old_sl, plan.sl)
        locked = f"locks +{plan.lock_r:g}R" if plan.lock_r > 0 else "at breakeven"
        self.notifier.send(
            f"🎯 Target extended: {p.side} {p.symbol} #{p.ticket}\n"
            f"Target {old_tp} → {plan.tp} ({plan.rr:g}R) | stop {old_sl} → {plan.sl} ({locked})\n"
            f"Why: {'; '.join(plan.reasons)}"
        )
        return True

    def review(self, p: Position, df: pd.DataFrame) -> Review | None:
        """The reasons to look at this trade now, or None when nothing happened."""
        buy = p.side == "BUY"
        a = float(atr(df, self.atr_period).iloc[-1])
        tick = self.broker.tick(p.symbol)
        price = tick.bid if buy else tick.ask
        candle = df.iloc[-1]
        events = []
        if candle.high - candle.low >= self.big_candle_atr * a:
            events.append("big_candle_for" if (candle.close > candle.open) == buy else "big_candle_against")
        target_distance = abs(p.tp - p.open_price)
        progress = ((price - p.open_price) if buy else (p.open_price - price)) / target_distance if target_distance else 0.0
        if p.tp and progress >= self.near_target:
            events.append("near_target")
        if not events:
            return None
        spec = self.broker.spec(p.symbol)
        return Review(p, events, price, progress, a, max(self.min_gap_atr * a, spec.min_stop_distance), spec.digits)

    def decide(self, r: Review) -> tuple[float | None, str]:
        """(new stop-loss or None to keep it, why). The AI first, then the rule."""
        p = r.position
        note = ""
        if self.advisor is not None:
            try:
                frames = {tf: self.bus.ask(self.name, "observer", "candles", symbol=p.symbol, timeframe=tf)
                          for tf in self.advisor.CANDLE_ROWS}
                charts = self.bus.ask(self.name, "observer", "charts", symbol=p.symbol)
                answer = self.advisor.ask(p.symbol, p.side, p.open_price, r.price, p.sl, p.tp, r.progress, r.atr,
                                          r.digits, [EVENT_TEXT[e] for e in r.events], r.min_gap, frames, charts)
                new_sl = round(float(answer["new_stop_loss"]), r.digits)
                reason = str(answer.get("reason", "")).strip()[:160]
                if new_sl == p.sl:
                    return None, f"AI ({self.advisor.model}) keeps it: {reason}"
                problem = check_new_stop(p.side, p.sl, new_sl, r.price, r.atr, r.min_gap)
                if problem is None:
                    return new_sl, f"AI ({self.advisor.model}): {reason}"
                note = f" (AI suggestion rejected: {problem})"
            except Exception as e:
                log.warning("AI stop advice unavailable for #%s: %s", p.ticket, e)
                note = f" (AI unavailable: {str(e)[:60]})"
        new_sl = self.rule_stop(r)
        if new_sl is None:
            return None, "rule: no change for this event" + note
        problem = check_new_stop(p.side, p.sl, new_sl, r.price, r.atr, r.min_gap)
        if problem:
            return None, f"rule: {problem}" + note
        return new_sl, "rule: " + self._rule_text(r) + note

    def rule_stop(self, r: Review) -> float | None:
        """The tightest stop the simple rules allow for these events, or None."""
        p = r.position
        buy = p.side == "BUY"
        candidates = []
        if "near_target" in r.events:
            profit = r.price - p.open_price if buy else p.open_price - r.price
            candidates.append(p.open_price + self.lock_profit * profit if buy else p.open_price - self.lock_profit * profit)
        if "big_candle_for" in r.events:
            df = self.bus.ask(self.name, "observer", "candles", symbol=p.symbol, timeframe=self.timeframe)
            candle = df.iloc[-1]
            buffer = self.sl_atr_buffer * r.atr
            candidates.append(candle.low - buffer if buy else candle.high + buffer)
        if not candidates:
            return None
        return round(max(candidates) if buy else min(candidates), r.digits)

    def _rule_text(self, r: Review) -> str:
        parts = []
        if "near_target" in r.events:
            parts.append(f"lock {self.lock_profit:.0%} of the open profit")
        if "big_candle_for" in r.events:
            parts.append("stop behind the big candle")
        return " / ".join(parts)

    def answer(self, question: str, **kwargs):
        raise ValueError(f"Trade Manager can't answer {question!r}")
