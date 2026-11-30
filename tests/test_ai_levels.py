import sys
from pathlib import Path

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from trader.ai_levels import AILevels, candles_text, check_levels  # noqa: E402
from trader.config import load_config  # noqa: E402

RULES = {"min_sl_atr": 1.0, "max_sl_atr": 5.0, "min_risk_reward": 1.5, "max_risk_reward": 4.0}


@pytest.mark.parametrize(
    "side, sl, tp, problem",
    [
        ("SELL", 4060.0, 4030.0, None),  # 10 away = 2 ATR, target 3R
        ("BUY", 4040.0, 4070.0, None),
        ("SELL", 4040.0, 4030.0, "wrong side"),
        ("BUY", 4060.0, 4070.0, "wrong side"),
        ("SELL", 4052.0, 4040.0, "ATR away"),  # 2 away = 0.4 ATR: too tight
        ("SELL", 4080.0, 3990.0, "ATR away"),  # 30 away = 6 ATR: too wide
        ("SELL", 4060.0, 4040.0, "risk-reward"),  # 1:1
        ("SELL", 4060.0, 3990.0, "risk-reward"),  # 1:6
    ],
)
def test_check_levels(side, sl, tp, problem):
    result = check_levels(side, 4050.0, sl, tp, atr=5.0, rules=RULES)
    assert result is None if problem is None else problem in result


@pytest.fixture
def ai():
    cfg = load_config()
    cfg["ai_levels"] = {"enabled": True, "model": "test-model"}
    return AILevels(cfg)


def choose(ai, answer):
    if isinstance(answer, Exception):
        def ask(*a):
            raise answer
    else:
        def ask(*a):
            return answer
    ai.ask = ask
    return ai.choose("XAUUSD", "SELL", 4050.0, 4055.0, 4040.0, 5.0, 2, ["H1 trend is down"], {}, {})


def test_good_ai_levels_are_used(ai):
    sl, tp, note = choose(ai, {"stop_loss": 4061.234, "take_profit": 4022.5, "reason": "above the 4060 swing high"})
    assert (sl, tp) == (4061.23, 4022.5) and note == "Levels: AI (test-model) - above the 4060 swing high"


def test_bad_ai_levels_fall_back_to_formula(ai):
    sl, tp, note = choose(ai, {"stop_loss": 4040.0, "take_profit": 4070.0, "reason": "oops"})
    assert (sl, tp) == (4055.0, 4040.0) and "rejected: stop-loss 4040.0 / target 4070.0 on the wrong side" in note


def test_ai_down_falls_back_to_formula(ai):
    sl, tp, note = choose(ai, ConnectionError("Ollama is not running"))
    assert (sl, tp) == (4055.0, 4040.0) and "AI unavailable: Ollama is not running" in note


def test_candles_text_newest_last():
    index = pd.date_range("2026-10-22 10:00", periods=3, freq="5min")
    df = pd.DataFrame({"open": [1, 2, 3], "high": [2, 3, 4], "low": [0.5, 1.5, 2.5], "close": [1.5, 2.5, 3.5]}, index=index)
    text = candles_text({"M5": df}, {"H1": 5, "M5": 2}, 2)
    assert text == "M5:\n10-22 10:05 2.00 3.00 1.50 2.50\n10-22 10:10 3.00 4.00 2.50 3.50"


# ---- AI review with local Ollama ---------------------------------------------------------------


def test_local_ai_review_needs_no_api_key(monkeypatch):
    from main import make_reviewer
    from trader.ai_review import OllamaChartReviewer

    cfg = load_config()
    cfg["ai_review"] = {"enabled": True, "provider": "ollama", "model": "gemma3:4b", "veto_below": 50}
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    reviewer = make_reviewer(cfg)
    assert isinstance(reviewer, OllamaChartReviewer) and reviewer.model == "gemma3:4b"


def test_local_ai_review_answer_and_failure(tmp_path):
    from trader.agents.analyst import Signal
    from trader.ai_review import OllamaChartReviewer

    cfg = load_config()
    cfg["ai_review"] = {"provider": "ollama", "model": "test-model", "send_charts": True}
    chart = tmp_path / "M15.png"
    chart.write_bytes(b"png")
    signal = Signal("XAUUSD", "SELL", 4000.0, 4010.0, 3980.0, 95, ["H1 trend flow is down"], "2026-10-24 15:30",
                    charts={"M15": str(chart)})
    reviewer = OllamaChartReviewer(cfg)
    asked = {}

    def chat(prompt, schema, images=None, system=None):
        asked.update(prompt=prompt, images=images, system=system)
        return {"agree": True, "confidence": 140, "comment": "Clean rejection at the upper band."}

    reviewer.client.chat = chat
    assert reviewer.review(signal) == {"agree": True, "confidence": 100, "comment": "Clean rejection at the upper band."}
    assert "SELL XAUUSD" in asked["prompt"] and len(asked["images"]) == 1 and "cautious" in asked["system"]

    def broken(*a, **k):
        raise ConnectionError("Ollama is not running")

    reviewer.client.chat = broken
    assert reviewer.review(signal) is None  # the analyst then sends the signal as "AI review unavailable - rules only"
