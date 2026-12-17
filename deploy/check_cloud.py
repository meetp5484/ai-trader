"""Check the cloud setup before starting the bot.

    python deploy/check_cloud.py          # last closed candle of every symbol + timeframe from TradingView
    python deploy/check_cloud.py --send   # ...and send ONE test message (Telegram or WhatsApp)

Compare the printed prices and candle times with your MT5 chart: they should be within a few cents/pips and
show the same candle times (server time). If the times are off by whole hours, change
tradingview.server_timezone in config.yaml.
"""
import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from main import make_source  # noqa: E402
from trader.config import load_config  # noqa: E402
from trader.notify import make_notifier  # noqa: E402


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", default=str(ROOT / "config.cloud.yaml"))
    p.add_argument("--send", action="store_true", help="also send one test message to your phone")
    args = p.parse_args()

    cfg = load_config(args.config)
    source = make_source(cfg)
    print(f"Prices from {cfg['data_source']}. Server time now: {source.now():%Y-%m-%d %H:%M}"
          if hasattr(source, "now") else f"Prices from {cfg['data_source']}")
    failed = 0
    try:
        for symbol in cfg["symbols"]:
            ticker = source.ticker(symbol) if hasattr(source, "ticker") else symbol
            for tf in cfg["timeframes"]:
                try:
                    df = source.candles(symbol, tf, 3)
                    last = df.iloc[-1]
                    print(f"  {symbol:<8} {ticker:<15} {tf:<4} {df.index[-1]:%Y-%m-%d %H:%M}  "
                          f"O {last.open:<10g} H {last.high:<10g} L {last.low:<10g} C {last.close:<10g} vol {last.volume:g}")
                except Exception as e:
                    failed += 1
                    print(f"  {symbol:<8} {ticker:<15} {tf:<4} FAILED: {e}")
    finally:
        source.close()

    if args.send:
        notifier = make_notifier(cfg)
        notifier.send(f"✅ AI Trader cloud test: {cfg['notify']['channel']} works. You'll get signals here.")
        if hasattr(notifier, "close"):
            notifier.close()
        print(f"Test message sent - check {cfg['notify']['channel']} on your phone.")

    print("\nAll good." if not failed else f"\n{failed} check(s) failed - see above.")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
