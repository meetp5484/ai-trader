import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from trader.data import MT5Source  # noqa: E402


class FakeMT5:
    """Stands in for the MetaTrader5 package: symbols work only while 'connected'."""

    def __init__(self, can_reconnect=True):
        self.connected = True
        self.can_reconnect = can_reconnect
        self.initialize_calls = 0
        self.symbols = {"XAUUSD"}

    def initialize(self, **kwargs):
        self.initialize_calls += 1
        if self.initialize_calls > 1:
            self.connected = self.can_reconnect
        return self.connected

    def shutdown(self):
        self.connected = False

    def symbol_select(self, symbol, enable):
        return self.connected and symbol in self.symbols

    def terminal_info(self):
        return object() if self.connected else None

    def last_error(self):
        return (1, "Success") if self.connected else (-10004, "No IPC connection")


@pytest.fixture
def source(monkeypatch):
    def make(**kwargs):
        fake = FakeMT5(**kwargs)
        monkeypatch.setitem(sys.modules, "MetaTrader5", fake)
        return MT5Source("1", "pw", "Demo"), fake

    return make


def test_reconnects_after_mt5_restart(source):
    src, fake = source()
    fake.connected = False  # MT5 closed and reopened under the bot
    src._select("XAUUSD")
    assert fake.connected and fake.initialize_calls == 2


def test_clear_error_when_mt5_is_closed(source):
    src, fake = source(can_reconnect=False)
    fake.connected = False
    with pytest.raises(RuntimeError, match="No connection to MT5"):
        src._select("XAUUSD")


def test_unknown_symbol_still_suggests_suffix(source):
    src, _ = source()
    with pytest.raises(RuntimeError, match="MT5_SYMBOL_SUFFIX=m"):
        src._select("XAGUSD")


def test_symbol_suffix_is_added(monkeypatch):
    fake = FakeMT5()
    fake.symbols = {"XAUUSDm"}
    monkeypatch.setitem(sys.modules, "MetaTrader5", fake)
    src = MT5Source("1", "pw", "Demo", symbol_suffix="m")
    assert src._select("XAUUSD") == "XAUUSDm"


def test_broker_adds_and_strips_suffix():
    from trader.broker import MT5Broker

    broker = MT5Broker(object(), magic=1, symbol_suffix="m")
    assert broker._name("XAUUSD") == "XAUUSDm"
    assert broker._plain("XAUUSDm") == "XAUUSD"
    assert MT5Broker(object(), magic=1)._plain("XAUUSDm") == "XAUUSDm"