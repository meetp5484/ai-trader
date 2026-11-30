import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from trader.notify import UnconfirmedSend, WhatsAppNotifier  # noqa: E402


class FakeSender:
    """Stands in for WhatsApp Web, so the tests never open the browser or press keys."""

    def __init__(self, failures: int = 0, unconfirmed: bool = False):
        self.failures = failures
        self.unconfirmed = unconfirmed
        self.sent: list[tuple[str, str]] = []
        self.calls = 0

    def send(self, phone, text):
        self.calls += 1
        if self.failures:
            self.failures -= 1
            raise RuntimeError("the WhatsApp browser window is not in front")
        self.sent.append((phone, text))
        if self.unconfirmed:
            raise UnconfirmedSend("the WhatsApp window lost focus after Enter was pressed")


def test_whatsapp_sends_in_order_and_prints_to_console(capsys):
    sender = FakeSender()
    notifier = WhatsAppNotifier("+919876543210", sender=sender)
    notifier.send("first")
    notifier.send("second")
    notifier.close()
    assert sender.sent == [("+919876543210", "first"), ("+919876543210", "second")]
    assert "first" in capsys.readouterr().out  # replies are typed in the console, so messages show there too


def test_whatsapp_retries_then_gives_up():
    sender = FakeSender(failures=2)
    notifier = WhatsAppNotifier("+919876543210", retry_delay=0, sender=sender)
    notifier.send("needs a retry")
    notifier.wait()
    assert sender.sent == [("+919876543210", "needs a retry")]

    sender.failures = 3
    notifier.send("never arrives")
    notifier.send("next one still goes out")
    notifier.wait()
    assert sender.sent[-1] == ("+919876543210", "next one still goes out")


def test_whatsapp_never_resends_after_enter_was_pressed():
    sender = FakeSender(unconfirmed=True)
    notifier = WhatsAppNotifier("+919876543210", retry_delay=0, sender=sender)
    notifier.send("maybe sent")
    notifier.wait()
    assert sender.calls == 1  # a retry could deliver it twice


def test_whatsapp_needs_country_code():
    with pytest.raises(ValueError, match="country code"):
        WhatsAppNotifier("9876543210", sender=FakeSender())


class FakeWindow:
    def __init__(self, hwnd, desktop):
        self._hWnd, self.title, self.desktop = hwnd, "WhatsApp - Google Chrome", desktop
        self.close_calls = 0

    def close(self):
        self.close_calls += 1
        if not self.desktop.leave_dialog:
            self.desktop.windows.remove(self)

    def activate(self):
        self.desktop.active = self


class FakeDesktop:
    """pygetwindow + pyautogui stand-ins: closing shows "Leave site?" until Enter (Leave) is pressed."""

    def __init__(self, leave_dialog=True):
        self.leave_dialog = leave_dialog
        self.windows, self.active, self.keys = [], None, []

    def getAllWindows(self):
        return list(self.windows)

    def getActiveWindow(self):
        return self.active

    def press(self, key):
        self.keys.append(key)
        if self.active in self.windows:
            self.windows.remove(self.active)  # Enter on the dialog = Leave


def close_with(desktop):
    from trader.notify import WhatsAppWeb

    web = WhatsAppWeb()
    web.close_wait = 0
    window = FakeWindow(1, desktop)
    desktop.windows.append(window)
    web._close(desktop, desktop, window)
    return window


def test_closing_confirms_the_leave_site_box():
    desktop = FakeDesktop(leave_dialog=True)
    close_with(desktop)
    assert desktop.windows == [] and desktop.keys == ["enter"]


def test_closing_without_the_box_presses_nothing():
    desktop = FakeDesktop(leave_dialog=False)
    close_with(desktop)
    assert desktop.windows == [] and desktop.keys == []
