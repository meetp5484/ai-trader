import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from trader.agents.analyst import Signal  # noqa: E402
from trader.agents.executor import TradeExecutor  # noqa: E402
from trader.agents.risk import RiskManager  # noqa: E402
from trader.broker import Account, PaperBroker, SymbolSpec  # noqa: E402
from trader.bus import MessageBus  # noqa: E402
from trader.config import load_config  # noqa: E402


class FakeNotifier:
    def __init__(self):
        self.sent: list[str] = []
        self.replies: list[str] = []

    def send(self, text, images=None):
        self.sent.append(text)

    def inbox(self):
        replies, self.replies = self.replies, []
        return replies

    @property
    def last(self) -> str:
        return self.sent[-1]


class Clock:
    def __init__(self):
        self.now = datetime(2026, 10, 21, 10, 0)

    def __call__(self):
        return self.now


@pytest.fixture
def env(tmp_path):
    cfg = load_config()
    cfg["execution"]["mode"] = "approval"
    cfg["risk"].update(risk_per_trade_pct=1.0, max_open_trades=2)  # fixed, so editing config.yaml can't break the tests
    prices = {"XAUUSD": 2650.0, "EURUSD": 1.0850}
    broker = PaperBroker(lambda s: prices[s], balance=10_000, spreads={"XAUUSD": 0.3, "EURUSD": 0.0001})
    bus = MessageBus(tmp_path / "bus.sqlite3")
    notifier = FakeNotifier()
    clock = Clock()
    risk = RiskManager(broker, bus, cfg, clock=clock)
    executor = TradeExecutor(broker, bus, notifier, cfg, clock=clock)
    yield cfg, prices, broker, bus, notifier, clock, risk, executor
    bus.close()


def buy_signal(symbol="XAUUSD", entry=2650.0, sl=2645.0, tp=2660.0):
    return Signal(symbol, "BUY", entry, sl, tp, 80, ["test"], "2026-10-21 09:55")


def test_lot_size_risks_one_percent(env):
    _, _, _, _, _, _, risk, _ = env
    decision = risk.check("XAUUSD", "BUY", 2650.0, 2645.0, 2660.0)
    # 1% of 10,000 = 100; a 5.00 stop on gold loses 500 per lot -> 0.2 lots
    assert decision.ok and decision.volume == pytest.approx(0.2)
    assert decision.risk_money == pytest.approx(100)


def test_approval_flow_places_order_on_yes(env):
    _, _, broker, _, notifier, _, _, executor = env
    executor.on_signal(buy_signal())
    assert "Reply YES 1" in notifier.last
    assert broker.positions() == []

    notifier.replies.append("yes 1")
    executor.tick()
    # Re-sized at the ask (2650.30): 100 / (5.30 x 100 per lot) = 0.1887 -> rounded down to 0.18
    assert "Order placed: BUY 0.18 XAUUSD" in notifier.last
    # money from the fill: 9.70 x 100 x 0.18 to the target, 5.30 x 100 x 0.18 to the stop, on a 10,000 balance
    assert "🎯 Target 2660.0 → +174.60 USD (1.75%)" in notifier.last
    assert "🛑 Stop-loss 2645.0 → -95.40 USD (0.95%)" in notifier.last
    assert "Risk-reward 1:1.83" in notifier.last
    [position] = broker.positions()
    assert position.sl == 2645.0 and position.tp == 2660.0


def test_no_skips_and_unanswered_signals_expire(env):
    _, _, broker, _, notifier, clock, _, executor = env
    executor.on_signal(buy_signal())
    notifier.replies.append("NO 1")
    executor.tick()
    assert "Skipped #1" in notifier.last and broker.positions() == []

    executor.on_signal(buy_signal())
    clock.now += timedelta(minutes=11)
    executor.tick()
    assert "#2 BUY XAUUSD expired" in notifier.last and not executor.pending


def test_price_running_away_cancels_the_order(env):
    _, prices, broker, _, notifier, _, _, executor = env
    executor.on_signal(buy_signal())
    prices["XAUUSD"] = 2652.0  # moved 2.0 = 0.4R of a 5.0 stop (max 0.3R)
    notifier.replies.append("YES")
    executor.tick()
    assert "not placed: price moved" in notifier.last and broker.positions() == []


def test_auto_mode_trades_without_asking(env):
    cfg, _, broker, bus, notifier, clock, _, _ = env
    cfg["execution"]["mode"] = "auto"
    executor = TradeExecutor(broker, bus, notifier, cfg, clock=clock)
    executor.on_signal(buy_signal())
    assert "Order placed" in notifier.last and len(broker.positions()) == 1


def test_target_hit_is_reported(env):
    _, prices, _, _, notifier, _, _, executor = env
    executor.on_signal(buy_signal())
    notifier.replies.append("YES 1")
    executor.tick()
    prices["XAUUSD"] = 2661.0
    executor.tick()
    assert "Target hit" in notifier.last and "+" in notifier.last


def test_breakeven_then_stopped_at_entry(env):
    _, prices, broker, _, notifier, _, _, executor = env
    executor.on_signal(buy_signal())
    notifier.replies.append("YES 1")
    executor.tick()
    [position] = broker.positions()
    prices["XAUUSD"] = position.open_price + 5.5  # more than +1R
    executor.tick()
    assert "stop-loss moved to entry" in notifier.last
    assert broker.positions()[0].sl == position.open_price
    prices["XAUUSD"] = position.open_price - 1
    executor.tick()
    assert "Closed at breakeven" in notifier.last


def test_risk_rules_block_trades(env):
    cfg, prices, broker, _, notifier, _, risk, executor = env
    # one trade per symbol
    executor.on_signal(buy_signal())
    notifier.replies.append("YES 1")
    executor.tick()
    executor.on_signal(buy_signal())
    assert "Not traded: a trade on XAUUSD is already open" in notifier.last
    # max open trades (2) - EURUSD is allowed, a third symbol would not be
    assert risk.check("EURUSD", "BUY", 1.0850, 1.0830, 1.0890).ok
    # spread too wide for a tiny stop
    assert "spread" in risk.check("EURUSD", "BUY", 1.0850, 1.0849, 1.0860).reason
    # stop so wide that even 0.01 lots would risk more than 1%
    assert "too wide" in risk.check("EURUSD", "BUY", 1.0850, 0.9, 1.3).reason


def test_daily_loss_limit(env):
    cfg, prices, broker, _, notifier, clock, risk, executor = env
    cfg["risk"]["max_daily_loss_pct"] = 3.0  # fixed here, whatever config.yaml says
    executor.on_signal(buy_signal())
    notifier.replies.append("YES 1")
    executor.tick()
    # Earlier today: -280 closed. Plus the open trade's -5.40 spread = -285.40, still above -300 (3%)
    broker.balance -= 280
    broker._closed[999] = (clock.now, type("T", (), {"profit": -280})())
    assert risk.check("EURUSD", "BUY", 1.0850, 1.0830, 1.0890).ok
    prices["XAUUSD"] = 2649.0  # open trade now -23.40 -> total -303.40
    decision = risk.check("EURUSD", "BUY", 1.0850, 1.0830, 1.0890)
    assert not decision.ok and "daily loss limit" in decision.reason


def test_stop_pauses_and_start_resumes(env):
    _, _, _, _, notifier, _, _, executor = env
    executor.on_signal(buy_signal())
    notifier.replies.append("STOP")
    executor.tick()
    assert "Trading paused" in notifier.last and not executor.pending
    executor.on_signal(buy_signal())
    assert "Not traded: trading is paused" in notifier.last
    notifier.replies.append("start")
    executor.tick()
    executor.on_signal(buy_signal())
    assert "Reply YES" in notifier.last


def test_status_and_help(env):
    _, _, _, _, notifier, _, _, executor = env
    notifier.replies.append("STATUS")
    executor.tick()
    assert "Status - mode approval, trading ACTIVE" in notifier.last and "balance 10,000.00" in notifier.last
    notifier.replies.append("hello")
    executor.tick()
    assert notifier.last.startswith("Commands:")


def test_alert_is_sent_but_never_traded(env):
    cfg, _, broker, _, notifier, _, _, executor = env
    cfg["execution"]["mode"] = "auto"
    executor.mode = "auto"
    alert = buy_signal()
    alert.action = "alert"
    executor.on_signal(alert)
    assert "Pattern alert" in notifier.last and "does not place orders" in notifier.last
    assert broker.positions() == [] and not executor.pending


def test_one_trade_per_symbol_flag_counts_your_own_trades(env):
    cfg, _, broker, _, _, _, risk, _ = env
    broker.open_trades_on = lambda symbol: 1 if symbol == "XAUUSD" else 0  # a trade you opened by hand
    assert risk.check("XAUUSD", "BUY", 2650.0, 2645.0, 2660.0).ok  # flag off: only the bot's trades count
    cfg["risk"]["one_trade_per_symbol"] = True
    decision = risk.check("XAUUSD", "BUY", 2650.0, 2645.0, 2660.0)
    assert not decision.ok and "one_trade_per_symbol" in decision.reason
    assert risk.check("EURUSD", "BUY", 1.0850, 1.0840, 1.0870).ok  # other pairs still trade


def test_one_trade_per_symbol_flag_beats_max_trades_per_symbol(env):
    cfg, _, broker, _, notifier, _, _, executor = env
    cfg["risk"]["max_trades_per_symbol"] = 2
    cfg["risk"]["one_trade_per_symbol"] = True
    executor.on_signal(buy_signal())
    notifier.replies.append("YES 1")
    executor.tick()
    executor.on_signal(buy_signal())
    assert "Not traded: a trade on XAUUSD is already running" in notifier.last and len(broker.positions()) == 1


def test_symbol_the_broker_disabled_is_not_traded(env):
    _, _, broker, _, _, _, risk, _ = env
    broker.spec = lambda symbol: SymbolSpec(0.01, 100.0, 0.01, 0.0, 2, tradable=False)
    decision = risk.check("XAUUSD", "BUY", 2650.0, 2645.0, 2660.0)
    assert not decision.ok and "doesn't allow opening trades on XAUUSD" in decision.reason


def test_real_account_is_refused(env):
    _, _, broker, _, _, _, risk, _ = env
    broker.account = lambda: Account(1, 10_000, 10_000, "USD", demo=False)
    decision = risk.check("XAUUSD", "BUY", 2650.0, 2645.0, 2660.0)
    assert not decision.ok and "REAL" in decision.reason


def test_restart_keeps_managing_open_trades(env):
    cfg, prices, broker, bus, notifier, clock, _, executor = env
    executor.on_signal(buy_signal())
    notifier.replies.append("YES 1")
    executor.tick()
    restarted = TradeExecutor(broker, bus, notifier, cfg, clock=clock)
    assert list(restarted.tracked) == [broker.positions()[0].ticket]
    prices["XAUUSD"] = 2640.0
    restarted.tick()
    assert "Stop-loss hit" in notifier.last


def test_confirmed_levels_keep_the_stop_and_risk_reward():
    from trader.agents.analyst import confirmed_levels

    sell = Signal("XAUUSD", "SELL", 100.0, 102.0, 96.0, 90, [], "2026-10-24 15:30")  # risk 2, target 2R
    assert confirmed_levels(sell, 99.0) == (99.0, 102.0, 93.0)  # risk now 3, target still 2R away


def confirm_signal():
    signal = buy_signal()  # BUY 2650, SL 2645, TP 2660
    signal.confirm_price, signal.confirm_minutes = 2651.0, 15  # the signal candle's high
    return signal


def test_confirmation_entry_waits_for_the_break(env):
    _, prices, broker, _, notifier, _, _, executor = env
    executor.mode = "auto"
    executor.on_signal(confirm_signal())
    assert "Waiting for confirmation: buy only if price breaks above 2651.0 within 15 min" in notifier.last
    executor.tick()
    assert broker.positions() == [] and executor.waiting  # 2650.3 ask hasn't broken 2651 yet
    prices["XAUUSD"] = 2651.5  # ask 2651.8 breaks the high
    executor.tick()
    p = broker.positions()[0]
    assert (p.open_price, p.sl, p.tp) == (2651.8, 2645.0, 2665.4) and not executor.waiting  # target 2 x the new risk
    assert "Order placed: BUY" in notifier.last


def test_confirmation_entry_expires_without_a_break(env):
    _, _, broker, _, notifier, clock, _, executor = env
    executor.mode = "auto"
    executor.on_signal(confirm_signal())
    clock.now += timedelta(minutes=16)
    executor.tick()
    assert "not confirmed" in notifier.last and broker.positions() == [] and not executor.waiting


def test_time_stop_closes_a_scalp_that_goes_nowhere(env):
    cfg, _, broker, bus, notifier, clock, _, _ = env
    cfg["execution"]["mode"] = "auto"
    executor = TradeExecutor(broker, bus, notifier, cfg, clock=clock)
    signal = buy_signal()
    signal.max_hold_minutes = 60
    executor.on_signal(signal)
    clock.now += timedelta(minutes=59)
    executor.tick()
    assert len(broker.positions()) == 1  # not yet
    clock.now += timedelta(minutes=2)
    executor.tick()  # closes at market
    executor.tick()  # the closing deal is reported
    assert broker.positions() == []
    assert "⏱ Time stop: closed at market" in notifier.last and "Result:" in notifier.last


def test_trades_without_a_time_stop_stay_open(env):
    _, _, broker, _, notifier, clock, _, executor = env
    executor.on_signal(buy_signal())
    notifier.replies.append("YES 1")
    executor.tick()
    clock.now += timedelta(days=2)
    executor.tick()
    assert len(broker.positions()) == 1


def test_restart_keeps_the_time_stop(env):
    cfg, _, broker, bus, notifier, clock, _, _ = env
    cfg["execution"]["mode"] = "auto"
    executor = TradeExecutor(broker, bus, notifier, cfg, clock=clock)
    signal = buy_signal()
    signal.max_hold_minutes = 60
    executor.on_signal(signal)
    restarted = TradeExecutor(broker, bus, notifier, cfg, clock=clock)
    close_by = restarted.tracked[broker.positions()[0].ticket]["close_by"]
    assert abs((close_by - datetime.now()) - timedelta(minutes=60)) < timedelta(minutes=1)  # from when it was placed
