"""Optional: a free local AI (Ollama) picks the stop-loss and target instead of the formula.

The AI only suggests. Every suggestion is checked, and the formula's levels are used instead when it is
on the wrong side, too tight, too wide, or when Ollama isn't running / doesn't answer in time:
  - BUY: stop-loss below the entry, target above it (SELL: the opposite)
  - stop-loss between strategy.min_sl_atr and ai_levels.max_sl_atr ATRs from the entry
  - target between min_risk_reward and max_risk_reward times the stop distance
The Risk Manager still sizes the lot from the stop that is used, so the risk stays at risk_per_trade_pct.
"""
import base64
import json
import logging
from pathlib import Path

import pandas as pd
import requests

from .data import TIMEFRAME_MINUTES

log = logging.getLogger("ai_levels")

SCHEMA = {
    "type": "object",
    "properties": {
        "stop_loss": {"type": "number"},
        "take_profit": {"type": "number"},
        "reason": {"type": "string"},
    },
    "required": ["stop_loss", "take_profit", "reason"],
}

PROMPT = """You set the stop-loss and take-profit for a {side} trade on {symbol}.
Entry price: {entry}
ATR(14) on M5: {atr}
Why the bot wants to {side}: {reasons}

Rules:
- {side_rule}
- Put the stop-loss just beyond a real swing {swing} or support/resistance level, so normal noise does not hit it.
- Stop-loss distance from the entry: between {min_sl} and {max_sl}.
- Take-profit distance: between {min_rr} and {max_rr} times the stop-loss distance, ideally just before the next
  support/resistance level in the trade's direction.
{charts_note}
Recent closed candles, oldest first (time, open, high, low, close):
{candles}

Answer with JSON only: stop_loss and take_profit as prices, reason as one short sentence."""


def check_levels(side: str, entry: float, sl: float, tp: float, atr: float, rules: dict) -> str | None:
    """None if the levels are acceptable, else what is wrong with them."""
    buy = side == "BUY"
    if not (sl < entry < tp if buy else tp < entry < sl):
        return f"stop-loss {sl} / target {tp} on the wrong side of entry {entry}"
    risk = abs(entry - sl)
    if not rules["min_sl_atr"] * atr <= risk <= rules["max_sl_atr"] * atr:
        return f"stop-loss {risk / atr:.1f} ATR away (allowed {rules['min_sl_atr']}-{rules['max_sl_atr']})"
    rr = abs(tp - entry) / risk
    if not rules["min_risk_reward"] <= rr <= rules["max_risk_reward"]:
        return f"risk-reward 1:{rr:.1f} (allowed 1:{rules['min_risk_reward']}-1:{rules['max_risk_reward']})"
    return None


def candles_text(frames: dict[str, pd.DataFrame], rows: dict[str, int], digits: int) -> str:
    parts = []
    for tf, n in rows.items():
        if tf not in frames:
            continue
        lines = [
            f"{t:%m-%d %H:%M} {r.open:.{digits}f} {r.high:.{digits}f} {r.low:.{digits}f} {r.close:.{digits}f}"
            for t, r in frames[tf].tail(n).iterrows()
        ]
        parts.append(f"{tf}:\n" + "\n".join(lines))
    return "\n\n".join(parts)


class OllamaClient:
    """Talks to the local Ollama server with the settings under ai_levels in config.yaml."""

    # Recent candles sent as numbers (the chart images show the longer picture). About 35 tokens per row:
    # 52 rows + 3 images + the question fit in num_ctx 4096.
    CANDLE_ROWS = {"H1": 12, "M15": 16, "M5": 24}

    def __init__(self, cfg: dict, section: str = "ai_levels"):
        ai = cfg[section]
        self.model = ai["model"]
        self.url = ai.get("url", "http://localhost:11434").rstrip("/")
        self.timeout = ai.get("timeout_seconds", 120)
        self.send_charts = ai.get("send_charts", True)
        self.num_ctx = ai.get("num_ctx", 4096)

    def chart_images(self, charts: dict[str, str]) -> list[str]:
        """The chart PNGs, higher timeframe first, base64-encoded - none when send_charts is off."""
        if not self.send_charts:
            return []
        paths = [Path(charts[tf]) for tf in sorted(charts, key=lambda tf: TIMEFRAME_MINUTES.get(tf, 0), reverse=True)]
        return [base64.b64encode(path.read_bytes()).decode("ascii") for path in paths if path.exists()]

    def chat(self, prompt: str, schema: dict, images: list[str] | None = None, system: str | None = None) -> dict:
        """One question to the model; the answer is JSON matching `schema`."""
        message = {"role": "user", "content": prompt}
        if images:
            message["images"] = images
        messages = ([{"role": "system", "content": system}] if system else []) + [message]
        resp = requests.post(
            f"{self.url}/api/chat",
            json={
                "model": self.model,
                "messages": messages,
                "format": schema,
                "stream": False,
                "options": {"temperature": 0.2, "num_ctx": self.num_ctx},
            },
            timeout=self.timeout,
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"Ollama error {resp.status_code}: {resp.text[:200]}")
        return json.loads(resp.json()["message"]["content"])


class AILevels(OllamaClient):
    """Asks Ollama for stop-loss and target; falls back to the formula's levels when the answer fails the checks."""

    def __init__(self, cfg: dict):
        super().__init__(cfg)
        ai = cfg["ai_levels"]
        self.rules = {
            "min_sl_atr": cfg["strategy"]["min_sl_atr"],
            "max_sl_atr": ai.get("max_sl_atr", 5.0),
            "min_risk_reward": ai.get("min_risk_reward", 1.5),
            "max_risk_reward": ai.get("max_risk_reward", 4.0),
        }

    def choose(self, symbol: str, side: str, entry: float, formula_sl: float, formula_tp: float, atr: float,
               digits: int, reasons: list[str], frames: dict[str, pd.DataFrame], charts: dict[str, str]):
        """Returns (sl, tp, note): the AI's levels if they pass the checks, else the formula's."""
        try:
            answer = self.ask(symbol, side, entry, atr, digits, reasons, frames, charts)
            sl, tp = round(float(answer["stop_loss"]), digits), round(float(answer["take_profit"]), digits)
        except Exception as e:
            log.warning("AI levels unavailable for %s: %s", symbol, e)
            return formula_sl, formula_tp, f"Levels: formula (AI unavailable: {str(e)[:80]})"
        problem = check_levels(side, entry, sl, tp, atr, self.rules)
        if problem:
            log.info("AI levels rejected for %s %s: %s", side, symbol, problem)
            return formula_sl, formula_tp, f"Levels: formula (AI suggestion rejected: {problem})"
        why = str(answer.get("reason", "")).strip()[:160]
        log.info("AI levels for %s %s: sl=%s tp=%s (%s)", side, symbol, sl, tp, why)
        return sl, tp, f"Levels: AI ({self.model}) - {why}" if why else f"Levels: AI ({self.model})"

    def ask(self, symbol, side, entry, atr, digits, reasons, frames, charts) -> dict:
        buy = side == "BUY"
        images = self.chart_images(charts)
        prompt = PROMPT.format(
            side=side,
            symbol=symbol,
            entry=entry,
            atr=f"{atr:.{digits}f}",
            reasons="; ".join(reasons),
            side_rule="stop-loss BELOW the entry, take-profit ABOVE it" if buy else "stop-loss ABOVE the entry, take-profit BELOW it",
            swing="low" if buy else "high",
            min_sl=f"{self.rules['min_sl_atr'] * atr:.{digits}f}",
            max_sl=f"{self.rules['max_sl_atr'] * atr:.{digits}f}",
            min_rr=self.rules["min_risk_reward"],
            max_rr=self.rules["max_risk_reward"],
            charts_note=f"The {len(images)} attached images are the H1, M15 and M5 charts (EMAs, Bollinger Bands in purple, dashed recent high/low).\n" if images else "",
            candles=candles_text(frames, self.CANDLE_ROWS, digits),
        )
        return self.chat(prompt, SCHEMA, images)


STOP_SCHEMA = {
    "type": "object",
    "properties": {"new_stop_loss": {"type": "number"}, "reason": {"type": "string"}},
    "required": ["new_stop_loss", "reason"],
}

STOP_PROMPT = """You manage the stop-loss of an open {side} trade on {symbol}.
Entry: {entry}   Current price: {price}   Current stop-loss: {sl}   Target: {tp}
The trade is {progress:.0f}% of the way to its target (negative = in loss). ATR(14) on M5: {atr}
What just happened: {events}

Decide where the stop-loss should be now:
- You may only move it {towards} the price (to lock profit or cut risk), or keep it. Never move it further away.
- It must stay {limit}, so normal noise doesn't hit it.
- Near the target or after a strong move in the trade's favour, lock in part of the profit.
- To keep it unchanged, answer with the current stop-loss {sl}.
{charts_note}
Recent closed candles, oldest first (time, open, high, low, close):
{candles}

Answer with JSON only: new_stop_loss as a price, reason as one short sentence."""


class AIStopAdvisor(OllamaClient):
    """Asks Ollama where to move the stop-loss of an open trade. The Trade Manager checks the answer."""

    def ask(self, symbol: str, side: str, entry: float, price: float, sl: float, tp: float, progress: float,
            atr: float, digits: int, events: list[str], min_gap: float,
            frames: dict[str, pd.DataFrame], charts: dict[str, str]) -> dict:
        buy = side == "BUY"
        images = self.chart_images(charts)
        limit = f"below {price - min_gap:.{digits}f}" if buy else f"above {price + min_gap:.{digits}f}"
        prompt = STOP_PROMPT.format(
            side=side,
            symbol=symbol,
            entry=entry,
            price=price,
            sl=sl,
            tp=tp,
            progress=progress * 100,
            atr=f"{atr:.{digits}f}",
            events="; ".join(events),
            towards="UP" if buy else "DOWN",
            limit=f"{limit} ({min_gap:.{digits}f} away from the current price)",
            charts_note=f"The {len(images)} attached images are the H1, M15 and M5 charts.\n" if images else "",
            candles=candles_text(frames, self.CANDLE_ROWS, digits),
        )
        return self.chat(prompt, STOP_SCHEMA, images)
