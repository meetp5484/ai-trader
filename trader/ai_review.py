"""Optional second opinion: an AI looks at the chart images and confirms or rejects a signal.

ai_review.provider in config.yaml: "ollama" = free local model (no key) | "anthropic" = Claude (ANTHROPIC_API_KEY).

The rules decide; the AI can only veto. If the API call fails, the signal still goes out.
"""
import base64
import json
import logging

from .data import TIMEFRAME_MINUTES

log =logging.getLogger("ai_review")

SYSTEM_PROMPT = """You are a cautious trading assistant reviewing a signal produced by simple technical rules.
You get three candlestick charts of the same instrument (higher timeframe first) with the fast EMA (blue),
the slow EMA (orange), Bollinger Bands (purple, dashed middle band) and dashed grey lines at the recent high
and low, plus the proposed entry, stop-loss and target.

Judge whether the charts actually support this trade. Look for: trend alignment across timeframes,
whether entry is chasing an extended move, nearby support/resistance that blocks the target,
and whether the stop-loss sits behind a sensible level. Disagree whenever the setup is weak or unclear;
missing a trade is better than taking a bad one. Keep the comment to one or two short sentences."""

REVIEW_SCHEMA = {
    "type": "object",
    "properties": {
        "agree": {"type": "boolean"},
        "confidence": {"type": "integer", "description": "0-100: how strongly the charts support the trade"},
        "comment": {"type": "string"},
    },
    "required": ["agree", "confidence", "comment"],
    "additionalProperties": False,
}


class ChartReviewer:
    def __init__(self, model: str = "claude-opus-5-5", effort: str = "medium"):
        import anthropic

        self.client = anthropic.Anthropic()  # reads ANTHROPIC_API_KEY from the environment
        self.model = model
        self.effort = effort

    def review(self, signal) -> dict | None:
        content = []
        for tf, path in sorted(signal.charts.items(), key=lambda kv: _tf_order(kv[0]), reverse=True):
            with open(path, "rb") as f:
                data = base64.standard_b64encode(f.read()).decode("utf-8")
            content.append({"type": "text", "text": f"{signal.symbol} {tf} chart:"})
            content.append({"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": data}})
        content.append(
            {
                "type": "text",
                "text": (
                    f"Proposed trade: {signal.side} {signal.symbol}\n"
                    f"Entry {signal.entry}, stop-loss {signal.sl}, target {signal.tp}\n"
                    f"Rule reasons: {'; '.join(signal.reasons)}\n"
                    "Do the charts support this trade?"
                ),
            }
        )
        try:
            response = self.client.beta.messages.create(
                model=self.model,
                max_tokens=16000,
                system=SYSTEM_PROMPT,
                messages=[{"role": "user", "content": content}],
                output_config={"effort": self.effort, "format": {"type": "json_schema", "schema": REVIEW_SCHEMA}},
                # If a safety filter declines the request, the API retries it on a fallback model.
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
            )
        except Exception:
            log.exception("Claude review failed for %s", signal.symbol)
            return None
        if response.stop_reason == "refusal":
            log.warning("Claude declined to review %s", signal.symbol)
            return None
        text = next((b.text for b in response.content if b.type == "text"), None)
        if not text:
            return None
        review = json.loads(text)
        review["confidence"] = max(0, min(100, int(review["confidence"])))
        return review


class OllamaChartReviewer:
    """The same review with a free local model in Ollama (settings: ai_review in config.yaml). No API key."""

    def __init__(self, cfg: dict):
        from .ai_levels import OllamaClient

        self.client = OllamaClient(cfg, "ai_review")
        self.model = self.client.model

    def review(self, signal) -> dict | None:
        images = self.client.chart_images(signal.charts)
        prompt = (
            (f"The {len(images)} attached images are the {', '.join(sorted(signal.charts, key=_tf_order, reverse=True))} "
             f"charts of {signal.symbol}, higher timeframe first.\n" if images else "")
            + f"Proposed trade: {signal.side} {signal.symbol}\n"
            f"Entry {signal.entry}, stop-loss {signal.sl}, target {signal.tp}\n"
            f"Rule reasons: {'; '.join(signal.reasons)}\n"
            "Do the charts support this trade? Answer with JSON only: agree (true/false), confidence (0-100), "
            "comment (one or two short sentences)."
        )
        try:
            review = self.client.chat(prompt, REVIEW_SCHEMA, images, system=SYSTEM_PROMPT)
            review = {"agree": bool(review["agree"]), "confidence": max(0, min(100, int(review["confidence"]))),
                      "comment": str(review.get("comment", "")).strip()[:200]}
        except Exception as e:
            log.warning("Local AI review failed for %s: %s", signal.symbol, str(e)[:200])
            return None
        log.info("Local AI review (%s) of %s %s: agree=%s %s%% - %s", self.model, signal.side, signal.symbol,
                 review["agree"], review["confidence"], review["comment"])
        return review


def _tf_order(tf: str) -> int:
    return TIMEFRAME_MINUTES.get(tf, 0)
