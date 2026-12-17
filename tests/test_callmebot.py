"""CallMeBot WhatsApp channel - no network: a fake HTTP GET."""
import logging
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from trader.notify import CallMeBotNotifier, make_notifier  # noqa: E402

KEY = "123456"


class Resp:
    def __init__(self, status=200, text="Message queued. You will receive it in a few seconds."):
        self.status_code = status
        self.text = text


class FakeGet:
    def __init__(self, responses=None):
        self.calls = []
        self.responses = list(responses or [])

    def __call__(self, url, params, timeout):
        self.calls.append((url, dict(params)))
        if self.responses:
            r = self.responses.pop(0)
            if isinstance(r, Exception):
                raise r
            return r
        return Resp()


def notifier(get, **kw):
    return CallMeBotNotifier("+919800000000", KEY, http_get=get, sleep=lambda s: None, retry_delay=0, **kw)


def test_sends_text_to_your_number():
    get = FakeGet()
    n = notifier(get)
    n.send("🟢 BUY XAUUSD @ 2650.5\nSL 2645 & TP 2660")
    n.close()
    url, params = get.calls[0]
    assert url == "https://api.callmebot.com/whatsapp.php"
    assert params == {"phone": "+919800000000", "text": "🟢 BUY XAUUSD @ 2650.5\nSL 2645 & TP 2660", "apikey": KEY}


def test_messages_go_out_in_order():
    get = FakeGet()
    n = notifier(get)
    for i in range(3):
        n.send(f"message {i}")
    n.close()
    assert [p["text"] for _, p in get.calls] == ["message 0", "message 1", "message 2"]


def test_long_message_is_split_into_numbered_parts():
    text = "\n".join(f"line {i} " + "x" * 80 for i in range(40))  # ~3,500 characters
    parts = CallMeBotNotifier.split(text)
    assert len(parts) > 1
    assert all(len(p) <= CallMeBotNotifier.MAX_CHARS for p in parts)
    assert parts[0].startswith(f"(1/{len(parts)}) line 0")
    assert "line 39" in parts[-1]
    assert CallMeBotNotifier.split("short") == ["short"]


def test_retries_and_never_logs_the_key(caplog):
    get = FakeGet([ConnectionError(f"failed for url ...apikey={KEY}"), Resp(203, f"APIKey {KEY} is invalid. Error")])
    n = notifier(get, retries=3)
    with caplog.at_level(logging.WARNING):
        n.send("hello")
        n.close()
    assert len(get.calls) == 3  # two failures, then success
    assert KEY not in caplog.text
    assert "***" in caplog.text


def test_gives_up_after_retries(caplog):
    get = FakeGet([Resp(500, "down")] * 5)
    n = notifier(get, retries=2)
    with caplog.at_level(logging.ERROR):
        n.send("hello")
        n.close()
    assert len(get.calls) == 2
    assert "Gave up" in caplog.text


def test_cannot_read_replies():
    assert notifier(FakeGet()).inbox() == []


def test_number_needs_country_code():
    with pytest.raises(ValueError):
        CallMeBotNotifier("9800000000", KEY)


def test_make_notifier(monkeypatch):
    monkeypatch.setenv("WHATSAPP_TO", "+919800000000")
    monkeypatch.setenv("CALLMEBOT_APIKEY", KEY)
    monkeypatch.delenv("CALLMEBOT_PHONE", raising=False)
    n = make_notifier({"notify": {"channel": "callmebot"}})
    assert isinstance(n, CallMeBotNotifier)
    assert n.phone == "+919800000000"
    monkeypatch.setenv("CALLMEBOT_PHONE", "+919811111111")
    assert make_notifier({"notify": {"channel": "callmebot"}}).phone == "+919811111111"
    monkeypatch.setenv("CALLMEBOT_APIKEY", "")
    with pytest.raises(RuntimeError, match="CALLMEBOT_APIKEY"):
        make_notifier({"notify": {"channel": "callmebot"}})
