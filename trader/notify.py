"""Sends updates to your phone and reads your replies: WhatsApp (via WhatsApp Web or CallMeBot), Telegram, or the console.

send(text, images) - send a message
inbox()            - new messages from you since the last call (used for YES/NO approvals and commands)
"""
import logging
import os
import queue
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path
from urllib.parse import quote

import requests

from .config import env

log = logging.getLogger("notify")


class ConsoleNotifier:
    """Prints messages; replies are typed into the same window (e.g. YES 1 + Enter)."""

    def __init__(self):
        self._replies: queue.Queue[str] = queue.Queue()
        self._reader = None

    def send(self, text: str, images: list[str] | None = None) -> None:
        print("\n" + "=" * 60 + f"\n{text}\n" + "=" * 60, flush=True)
        for path in images or []:
            print(f"  chart: {path}")

    def inbox(self) -> list[str]:
        if self._reader is None:
            self._reader = threading.Thread(target=self._read_stdin, daemon=True)
            self._reader.start()
        replies = []
        while not self._replies.empty():
            replies.append(self._replies.get())
        return replies

    def _read_stdin(self) -> None:
        for line in sys.stdin:
            if line.strip():
                self._replies.put(line.strip())


class UnconfirmedSend(Exception):
    """The message may have gone out, so it must not be retried (that could send it twice)."""


class WhatsAppWeb:
    """Sends through WhatsApp Web in your browser (Chrome, else Edge), where you are already logged in.

    For each message it opens a new browser window on the chat with the text filled in, waits for WhatsApp to
    load, presses Enter, waits for the message to go out, then closes that window - only that one. Enter is
    pressed a few times in case the chat loads late; Enter in an empty message box does nothing, so a message
    can't go out twice. Keys are only pressed while the new window (or a box it owns) is in front, so they
    never land in another program.

    Closing a window while a message is still going out makes Chrome ask "Leave site?". Waiting
    `settle_seconds` first avoids that; if the box still appears, Enter picks its highlighted Leave button.
    A window that still won't close is retried before the next message, so they don't pile up.
    """

    BROWSER_PATHS = (
        r"%ProgramFiles%\Google\Chrome\Application\chrome.exe",
        r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe",
        r"%LocalAppData%\Google\Chrome\Application\chrome.exe",
        r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe",
        r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe",
    )

    def __init__(self, wait_seconds: int = 15, presses: int = 3, gap: float = 3, settle_seconds: float = 6):
        self.wait_seconds = wait_seconds
        self.presses = presses
        self.gap = gap
        self.settle_seconds = settle_seconds  # after sending: time for the message to leave before closing
        self.close_attempts, self.close_wait = 5, 1.0  # tries to get past "Leave site?" when closing the window
        self.stuck: list = []  # windows that would not close; retried before the next message
        self.browser = next((p for p in map(os.path.expandvars, self.BROWSER_PATHS) if os.path.exists(p)), None)

    def send(self, phone: str, text: str) -> None:
        import pyautogui
        import pygetwindow

        if self.browser is None:
            raise RuntimeError("Chrome or Edge not found - WhatsApp messages need one of them")
        for old in list(self.stuck):  # a window left open by an earlier "Leave site?" box
            if self._close(pygetwindow, pyautogui, old):
                self.stuck.remove(old)
        before = {w._hWnd for w in pygetwindow.getAllWindows()}
        url = f"https://web.whatsapp.com/send?phone={phone.lstrip('+')}&text={quote(text)}"
        subprocess.Popen([self.browser, "--new-window", url])
        time.sleep(self.wait_seconds)
        window = self._new_window(pygetwindow, before)
        if window is None:
            raise RuntimeError("the WhatsApp browser window didn't open")
        try:
            for pressed in range(self.presses):
                if pressed:
                    time.sleep(self.gap)
                if not self._in_front(pygetwindow, window, activate=not pressed):
                    if pressed:
                        raise UnconfirmedSend("you switched windows while it was sending")
                    raise RuntimeError("the WhatsApp window is not in front, so Enter was not pressed")
                pyautogui.press("enter")
            time.sleep(self.settle_seconds)
        finally:
            if not self._close(pygetwindow, pyautogui, window):
                self.stuck.append(window)

    def _close(self, pygetwindow, pyautogui, window) -> bool:
        """Close only this window; confirm Chrome's "Leave site?" box if it appears. True when it is gone."""
        if not self._exists(pygetwindow, window):
            return True
        try:
            window.close()
        except Exception:
            pass
        for _ in range(self.close_attempts):
            time.sleep(self.close_wait)
            if not self._exists(pygetwindow, window):
                return True
            if self._in_front(pygetwindow, window, activate=True):
                pyautogui.press("enter")  # the box's highlighted button is "Leave"
        log.warning("Could not close a WhatsApp window (a 'Leave site?' box may be open) - will retry next message")
        return False

    @staticmethod
    def _exists(pygetwindow, window) -> bool:
        return window._hWnd in {w._hWnd for w in pygetwindow.getAllWindows()}

    @staticmethod
    def _new_window(pygetwindow, before: set):
        new = [w for w in pygetwindow.getAllWindows() if w._hWnd not in before and w.title]
        return next((w for w in new if "WhatsApp" in w.title), None)

    @staticmethod
    def _owner_of(hwnd: int) -> int | None:
        """The top window that owns `hwnd` (Chrome's "Leave site?" box is owned by its browser window)."""
        try:
            import ctypes

            return ctypes.windll.user32.GetAncestor(hwnd, 3)  # GA_ROOTOWNER
        except Exception:
            return None

    def _front(self, pygetwindow, window) -> bool:
        """True if this window, or a box it owns, is the window in front."""
        active = pygetwindow.getActiveWindow()
        if active is None:
            return False
        return active._hWnd == window._hWnd or self._owner_of(active._hWnd) == window._hWnd

    def _in_front(self, pygetwindow, window, activate: bool) -> bool:
        if self._front(pygetwindow, window) or not activate:
            return self._front(pygetwindow, window)
        try:
            window.activate()
            time.sleep(1)
        except Exception:
            pass
        return self._front(pygetwindow, window)


class WhatsAppNotifier:
    """WhatsApp through WhatsApp Web - no Twilio account needed.

    Messages go out one at a time on a background thread, so the bot keeps working meanwhile, and the
    program waits for unsent ones before it exits. If the chat can't be reached before Enter is
    pressed, the message is retried; after that it never is (it could arrive twice).

    Send-only: every message is also printed in the console window, and you type your replies
    (YES 1, STATUS, ...) there. Text only; charts stay in charts/."""

    def __init__(self, phone: str, wait_seconds: int = 15, retries: int = 3, retry_delay: float = 10, sender=None):
        if not phone.startswith("+"):
            raise ValueError(f"WHATSAPP_TO must start with + and the country code (e.g. +919876543210), got {phone!r}")
        self.sender = sender or WhatsAppWeb(wait_seconds)
        self.phone = phone
        self.retries = retries
        self.retry_delay = retry_delay
        self.console = ConsoleNotifier()
        self._outbox: deque[str] = deque()
        self._lock = threading.Lock()
        self._worker: threading.Thread | None = None

    def send(self, text: str, images: list[str] | None = None) -> None:
        self.console.send(text, images)
        with self._lock:
            self._outbox.append(text)
            if self._worker is None:
                # Not a daemon thread: Python finishes sending before the program exits (e.g. main.py --once).
                self._worker = threading.Thread(target=self._send_all, name="whatsapp")
                self._worker.start()

    def inbox(self) -> list[str]:
        return self.console.inbox()

    def wait(self) -> None:
        """Block until every queued message has been sent (or given up on)."""
        worker = self._worker
        if worker is not None:
            worker.join()

    def close(self) -> None:
        """Finish sending before the program exits."""
        self.wait()

    def _send_all(self) -> None:
        while True:
            with self._lock:
                if not self._outbox:
                    self._worker = None
                    return
                text = self._outbox.popleft()
            self._send_one(text)

    def _send_one(self, text: str) -> None:
        for attempt in range(1, self.retries + 1):
            try:
                self.sender.send(self.phone, text)
                return
            except UnconfirmedSend as e:
                log.warning("WhatsApp: %s - check your phone: %s", e, text.splitlines()[0])
                return
            except Exception as e:
                log.warning("WhatsApp send failed (attempt %d of %d): %s", attempt, self.retries, e)
                if attempt < self.retries:
                    time.sleep(self.retry_delay)
        log.error("Gave up sending WhatsApp message: %s", text.splitlines()[0] if text else "")


class TelegramNotifier:
    def __init__(self, bot_token: str, chat_id: str):
        self.api = f"https://api.telegram.org/bot{bot_token}"
        self.chat_id = str(chat_id)
        self._offset = None

    def send(self, text: str, images: list[str] | None = None) -> None:
        resp = requests.post(f"{self.api}/sendMessage", data={"chat_id": self.chat_id, "text": text}, timeout=20)
        if resp.status_code >= 400:
            raise RuntimeError(f"Telegram error {resp.status_code}: {resp.text}")
        for path in images or []:
            with open(path, "rb") as f:
                requests.post(
                    f"{self.api}/sendPhoto",
                    data={"chat_id": self.chat_id, "caption": Path(path).stem},
                    files={"photo": f},
                    timeout=60,
                )

    def inbox(self) -> list[str]:
        params = {"timeout": 0} if self._offset is None else {"timeout": 0, "offset": self._offset}
        resp = requests.get(f"{self.api}/getUpdates", params=params, timeout=20)
        if resp.status_code >= 400:
            raise RuntimeError(f"Telegram error {resp.status_code}: {resp.text}")
        updates = resp.json().get("result", [])
        first_call = self._offset is None
        if updates:
            self._offset = updates[-1]["update_id"] + 1
        elif first_call:
            self._offset = 0
        if first_call:
            return []  # ignore anything sent before the bot started
        # Only messages from YOUR chat are read.
        return [
            u["message"]["text"]
            for u in updates
            if "text" in u.get("message", {}) and str(u["message"]["chat"]["id"]) == self.chat_id
        ]


class CallMeBotNotifier:
    """WhatsApp through CallMeBot (https://www.callmebot.com) - a free web API, no browser or screen needed,
    so it works on a cloud server. It only sends to your own number (get the API key by sending
    "I allow callmebot to send me messages" to their WhatsApp number).

    Text only, send-only: messages go out one by one on a background thread, a few seconds apart, and long
    ones are split into parts. Replies can't be read, so use it with execution.mode: off (signals only)."""

    URL = "https://api.callmebot.com/whatsapp.php"
    MAX_CHARS = 1000  # per part; the text travels in the URL

    def __init__(self, phone: str, apikey: str, gap_seconds: float = 3, retries: int = 3, retry_delay: float = 15,
                 http_get=None, sleep=time.sleep):
        phone = phone.strip()
        if not phone.startswith("+"):
            raise ValueError(f"The WhatsApp number must start with + and the country code (e.g. +919876543210), got {phone!r}")
        self.phone = phone
        self._apikey = apikey
        self.gap_seconds = gap_seconds
        self.retries = retries
        self.retry_delay = retry_delay
        self._get = http_get or requests.get
        self._sleep = sleep
        self.console = ConsoleNotifier()
        self._outbox: deque[str] = deque()
        self._lock = threading.Lock()
        self._worker: threading.Thread | None = None

    def send(self, text: str, images: list[str] | None = None) -> None:
        self.console.send(text, images)  # also in the log / console
        with self._lock:
            self._outbox.extend(self.split(text))
            if self._worker is None:
                self._worker = threading.Thread(target=self._send_all, name="callmebot")
                self._worker.start()

    def inbox(self) -> list[str]:
        return []  # CallMeBot can't read your replies

    def wait(self) -> None:
        worker = self._worker
        if worker is not None:
            worker.join()

    def close(self) -> None:
        self.wait()

    @classmethod
    def split(cls, text: str) -> list[str]:
        """Split a long message at line breaks into parts of at most MAX_CHARS, numbered (1/2) (2/2)."""
        if len(text) <= cls.MAX_CHARS:
            return [text]
        parts, current = [], ""
        for line in text.splitlines(keepends=True):
            while len(line) > cls.MAX_CHARS - 10:  # one very long line
                if current:
                    parts.append(current)
                    current = ""
                parts.append(line[: cls.MAX_CHARS - 10])
                line = line[cls.MAX_CHARS - 10:]
            if len(current) + len(line) > cls.MAX_CHARS - 10:
                parts.append(current)
                current = ""
            current += line
        if current:
            parts.append(current)
        return [f"({i}/{len(parts)}) {part.rstrip()}" for i, part in enumerate(parts, 1)]

    def _send_all(self) -> None:
        first = True
        while True:
            with self._lock:
                if not self._outbox:
                    self._worker = None
                    return
                text = self._outbox.popleft()
            if not first:
                self._sleep(self.gap_seconds)  # CallMeBot refuses messages sent too fast
            first = False
            self._send_one(text)

    def _send_one(self, text: str) -> None:
        params = {"phone": self.phone, "text": text, "apikey": self._apikey}
        for attempt in range(1, self.retries + 1):
            try:
                resp = self._get(self.URL, params=params, timeout=30)
                body = (resp.text or "")[:200]
                if resp.status_code < 400 and "error" not in body.lower():
                    return
                problem = f"HTTP {resp.status_code}: {self._mask(body)}"
            except Exception as e:
                problem = self._mask(str(e))
            log.warning("CallMeBot send failed (attempt %d of %d): %s", attempt, self.retries, problem)
            if attempt < self.retries:
                self._sleep(self.retry_delay)
        log.error("Gave up sending WhatsApp message: %s", text.splitlines()[0] if text else "")

    def _mask(self, text: str) -> str:
        """Never log the API key (it can appear in error texts that include the URL)."""
        return text.replace(self._apikey, "***") if self._apikey else text


def make_notifier(cfg: dict):
    channel = cfg["notify"]["channel"]
    if channel == "whatsapp":
        return WhatsAppNotifier(env("WHATSAPP_TO", required=True), cfg["notify"].get("whatsapp_wait_seconds", 15))
    if channel == "telegram":
        return TelegramNotifier(env("TELEGRAM_BOT_TOKEN", required=True), env("TELEGRAM_CHAT_ID", required=True))
    if channel == "callmebot":
        phone = env("CALLMEBOT_PHONE") or env("WHATSAPP_TO", required=True)
        return CallMeBotNotifier(phone, env("CALLMEBOT_APIKEY", required=True),
                                 cfg["notify"].get("callmebot_gap_seconds", 3))
    if channel == "console":
        return ConsoleNotifier()
    raise ValueError(f"Unknown notify.channel {channel!r} (use console, whatsapp, callmebot or telegram)")