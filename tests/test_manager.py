import sys
from pathlib import Path

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from trader.agents.manager import TradeManager, check_new_stop  # noqa: E402
from trader.broker import PaperBroker  # noqa: E402
from trader.bus import MessageBus  # noqa: E402
from trader.config import load_config  # noqa: E402


def candles(last=None, around=100.0, n=40):
    """n quiet candles (range 1.0) around a price, optionally ending with a given (open, high, low, close)."""
    rows = [(around, around + 0.5, around - 0.5, around + 0.1) for _ in range(n - 1)]
    rows.append(last or (around, around + 0.5, around - 0.5, around + 0.1))
    index = pd.date_range("2026-10-22 10:00", periods=n, freq="5min")
    return pd.DataFrame(rows, columns=["open", "high", "low", "close"], index=index).assign(volume=100)


class StubObserver:
    name = "observer"

    def __init__(self):
        self.df = candles()

    def answer(self, question, symbol, timeframe=None):
        return {} if question == "charts" else self.df


class FakeNotifier:
    def __init__(self):
        self.sent = []

    def send(self, text, images=None):
        self.sent.append(text)


class FakeAdvisor:
    CANDLE_ROWS = {"M5": 40}
    model = "fake-ai"

    def __init__(self, answer):
        self.answer = answer
        self.calls = 0

    def ask(self, *args):
        self.calls += 1
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


@pytest.fixture
def env():
    cfg = load_config()
    cfg["trade_manager"] = {"enabled": True, "big_candle_atr": 2.0, "near_target_pct": 75, "lock_profit_pct": 50, "min_gap_atr": 0.5}
    prices = {"XAUUSD": 100.0}
    broker = PaperBroker(lambda s: prices[s], balance=10_000, spreads={})
    bus = MessageBus(":memory:")
    observer = StubObserver()
    bus.register(observer)
    notifier = FakeNotifier()

    def manager(advisor=None):
        return TradeManager(broker, bus, notifier, cfg, advisor=advisor)

    yield prices, broker, observer, notifier, manager
    bus.close()


def test_near_target_locks_half_the_profit(env):
    prices, broker, _, notifier, manager = env
    broker.market_order("XAUUSD", "SELL", 0.1, sl=110.0, tp=80.0)  # filled at 100
    prices["XAUUSD"] = 84.0  # 80% of the way to target
    manager().run()
    assert broker.positions()[0].sl == 92.0  # 100 - 50% of the 16 points of profit
    assert "stop-loss moved 110.0 → 92.0" in notifier.sent[-1] and "can no longer lose" in notifier.sent[-1]


def test_big_candle_in_favour_puts_stop_behind_it(env):
    prices, broker, observer, notifier, manager = env
    broker.market_order("XAUUSD", "BUY", 0.1, sl=95.0, tp=110.0)
    observer.df = candles(last=(100.5, 103.2, 100.2, 103.0))  # 3-point green candle, ~2.6 ATR
    prices["XAUUSD"] = 103.0
    manager().run()
    assert broker.positions()[0].sl == pytest.approx(99.857, abs=0.002)  # candle low - 0.3 ATR
    assert "big candle in the trade's favour" in notifier.sent[-1]


def test_big_candle_against_keeps_the_stop_without_ai(env):
    prices, broker, observer, notifier, manager = env
    broker.market_order("XAUUSD", "BUY", 0.1, sl=95.0, tp=110.0)
    observer.df = candles(last=(100.5, 100.7, 97.6, 97.8))  # big red candle
    prices["XAUUSD"] = 97.8
    manager().run()
    assert broker.positions()[0].sl == 95.0 and notifier.sent == []


def test_ai_suggestion_is_used_when_it_passes_the_checks(env):
    prices, broker, _, notifier, manager = env
    broker.market_order("XAUUSD", "SELL", 0.1, sl=110.0, tp=80.0)
    prices["XAUUSD"] = 84.0
    manager(FakeAdvisor({"new_stop_loss": 88.5, "reason": "above the last swing high"})).run()
    assert broker.positions()[0].sl == 88.5 and "AI (fake-ai): above the last swing high" in notifier.sent[-1]


def test_ai_suggestion_that_loosens_the_stop_falls_back_to_the_rule(env):
    prices, broker, _, notifier, manager = env
    broker.market_order("XAUUSD", "SELL", 0.1, sl=110.0, tp=80.0)
    prices["XAUUSD"] = 84.0
    manager(FakeAdvisor({"new_stop_loss": 115.0, "reason": "more room"})).run()
    assert broker.positions()[0].sl == 92.0 and "AI suggestion rejected" in notifier.sent[-1]


def test_ai_unavailable_falls_back_to_the_rule(env):
    prices, broker, _, notifier, manager = env
    broker.market_order("XAUUSD", "SELL", 0.1, sl=110.0, tp=80.0)
    prices["XAUUSD"] = 84.0
    manager(FakeAdvisor(ConnectionError("Ollama is not running"))).run()
    assert broker.positions()[0].sl == 92.0 and "AI unavailable" in notifier.sent[-1]


def test_ai_can_keep_the_stop(env):
    prices, broker, _, notifier, manager = env
    broker.market_order("XAUUSD", "SELL", 0.1, sl=110.0, tp=80.0)
    prices["XAUUSD"] = 84.0
    manager(FakeAdvisor({"new_stop_loss": 110.0, "reason": "let it run"})).run()
    assert broker.positions()[0].sl == 110.0 and notifier.sent == []


def test_each_candle_is_reviewed_once(env):
    prices, broker, _, _, manager = env
    broker.market_order("XAUUSD", "SELL", 0.1, sl=110.0, tp=80.0)
    prices["XAUUSD"] = 84.0
    advisor = FakeAdvisor({"new_stop_loss": 110.0, "reason": "keep"})
    m = manager(advisor)
    m.run()
    m.run()  # same candle again (e.g. a restarted cycle)
    assert advisor.calls == 1


@pytest.mark.parametrize(
    "side, new_sl, problem",
    [
        ("BUY", 99.0, None),
        ("BUY", 94.0, "further away"),
        ("BUY", 95.05, "tiny change"),
        ("BUY", 102.8, "too close to the price"),
        ("SELL", 101.0, None),
        ("SELL", 106.0, "further away"),
        ("SELL", 100.2, "too close to the price"),
    ],
)
def test_check_new_stop(side, new_sl, problem):
    current = 95.0 if side == "BUY" else 105.0
    price = 103.0 if side == "BUY" else 100.0
    result = check_new_stop(side, current, new_sl, price, atr_value=1.0, min_gap=0.5)
    assert result is None if problem is None else problem in result


def test_trade_manager_uses_its_own_ollama_settings():
    from main import make_ai_levels, make_reviewer, make_trade_manager

    cfg = load_config()
    cfg["ai_review"]["enabled"] = False
    cfg["ai_levels"]["enabled"] = False
    cfg["trade_manager"].update(enabled=True, use_ai=True, model="manager-model", timeout_seconds=150)
    broker = PaperBroker(lambda s: 100.0, balance=10_000, spreads={})
    manager = make_trade_manager(cfg, broker, MessageBus(":memory:"), FakeNotifier())
    assert make_reviewer(cfg) is None and make_ai_levels(cfg) is None  # entries: formula and rules only
    assert manager.advisor.model == "manager-model" and manager.advisor.timeout == 150  # AI only after the order


def trend_candles(end=108.9, n=300):
    """A steady uptrend (step 0.1) ending at `end`: trend, ADX and room checks all pass for a BUY."""
    close = [end - 0.1 * (n - 1 - i) for i in range(n)]
    index = pd.date_range(end="2026-11-11 12:00", periods=n, freq="5min")
    return pd.DataFrame({"open": [c - 0.08 for c in close], "high": close, "low": [c - 0.08 for c in close],
                         "close": close}, index=index).assign(volume=100)


def test_strong_move_near_target_extends_it(env):
    prices, broker, observer, notifier, manager = env
    broker.market_order("XAUUSD", "BUY", 0.1, sl=95.0, tp=110.0)  # 1R = 5, target 2R
    observer.df = trend_candles()
    prices["XAUUSD"] = 109.0  # 90% of the way
    m = manager()
    m.extension = {**load_config()["target_extension"], "enabled": True}
    m.run()
    p = broker.positions()[0]
    assert (p.tp, p.sl) == (115.0, 105.0)  # 3R target, +1R locked
    assert "🎯 Target extended" in notifier.sent[-1] and "locks +1R" in notifier.sent[-1]


def test_extension_off_keeps_the_target(env):
    prices, broker, observer, notifier, manager = env
    broker.market_order("XAUUSD", "BUY", 0.1, sl=95.0, tp=110.0)
    observer.df = trend_candles()
    prices["XAUUSD"] = 109.0
    m = manager()
    m.extension = None
    m.run()
    assert broker.positions()[0].tp == 110.0
