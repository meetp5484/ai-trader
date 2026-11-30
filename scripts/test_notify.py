"""Phase 1 check: sends a "hello" to the channel set in config.yaml (notify.channel).

    python scripts/test_notify.py
"""
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)-9s %(message)s")

from trader.config import load_config  # noqa: E402
from trader.notify import make_notifier  # noqa: E402

cfg = load_config()
notifier = make_notifier(cfg)
notifier.send("👋 Hello from AI Trader! Notifications are working.")
if hasattr(notifier, "close"):
    notifier.close()  # WhatsApp: wait until it has been sent (or a warning is logged)
print(f"Done via {cfg['notify']['channel']}.")
