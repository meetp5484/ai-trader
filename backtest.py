"""Phase 4 - test the Agent 2 rules on past data.

    python backtest.py                                  # symbols, period and data source from config.yaml
    python backtest.py --symbol XAUUSD --days 730       # one symbol, 2 years
    python backtest.py --source demo --days 60          # quick try without MT5
    python backtest.py --trade-alerts                   # also trade rules.yaml's alert-only rules
    python backtest.py --strategy bollinger_m15         # test one strategy from rules.yaml on its own
"""
import argparse
import logging
import math
import sys
from datetime import datetime, timedelta

import pandas as pd

from main import make_source
from trader.backtest import format_report, run_backtest, save_report, summarize
from trader.config import ROOT, load_config
from trader.data import TIMEFRAME_MINUTES, DemoSource

log = logging.getLogger("backtest")


def warmup_days(cfg: dict) -> int:
    """Calendar days needed before the test period so every timeframe has enough candles (weekends included)."""
    longest = max(TIMEFRAME_MINUTES[tf] for tf in cfg["timeframes"])
    return math.ceil(cfg["candles"] * longest / 1440 * 7 / 5) + 2


def print_progress(symbol: str):
    def show(done: int, total: int) -> None:
        sys.stdout.write(f"\r  {symbol}: {done * 100 // max(total, 1):3d}% of {total:,} candles replayed")
        sys.stdout.flush()
        if done >= total:
            sys.stdout.write("\n")

    return show


def main() -> None:
    parser = argparse.ArgumentParser(description="Backtest the Agent 2 rules on past candles")
    parser.add_argument("--symbol", action="append", help="symbol to test (repeat for several); default: config symbols")
    parser.add_argument("--days", type=int, help="days of history to test; default: backtest.days in config")
    parser.add_argument("--source", choices=["mt5", "demo"], help="data source; default: data_source in config")
    parser.add_argument("--spread", type=float, help="spread in price units, overrides config (ignored for MT5 data)")
    parser.add_argument("--config", help="path to a config file (default: config.yaml)")
    parser.add_argument("--trade-alerts", action="store_true", help="also trade the rules whose action is alert")
    parser.add_argument("--strategy", action="append", help="only test this strategy from rules.yaml (repeat for several)")
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s %(message)s")

    cfg = load_config(args.config)
    bt = cfg["backtest"]
    if args.source:
        cfg["data_source"] = args.source
    symbols = args.symbol or cfg["symbols"]
    days = args.days or bt["days"]

    end = pd.Timestamp(datetime.now()).floor("5min").to_pydatetime()
    test_start = end - timedelta(days=days)
    load_from = test_start - timedelta(days=warmup_days(cfg))
    if cfg["data_source"] == "demo":
        source = DemoSource(now=end, history_days=(end - load_from).days + 1)
    else:
        source = make_source(cfg)

    out_dir = ROOT / bt["reports_dir"]
    all_trades = []
    try:
        for symbol in symbols:
            print(f"\nLoading {symbol} history ({cfg['data_source']})...")
            frames = {tf: source.history(symbol, tf, load_from, end) for tf in cfg["timeframes"]}
            first_candle = frames[cfg["strategy"]["entry_timeframe"]].index[0]
            if first_candle > test_start:
                print(
                    f"  Warning: data only starts at {first_candle:%Y-%m-%d}. In MT5 raise "
                    "Tools -> Options -> Charts -> 'Max. bars in chart' (e.g. Unlimited), restart MT5 and run again."
                )
            spread = args.spread if args.spread is not None else bt["spread"].get(symbol, 0.0)
            trades = run_backtest(
                symbol, frames, cfg, pd.Timestamp(test_start), spread, print_progress(symbol), args.trade_alerts,
                args.strategy,
            )
            all_trades += trades

            stats = summarize(trades, cfg)
            title = f"=== {symbol} | {test_start:%Y-%m-%d} to {end:%Y-%m-%d} | {cfg['data_source']} data ==="
            if cfg["data_source"] == "demo":
                title += "\n!!! DEMO DATA IS FAKE: these numbers only show the backtester works, not that the strategy does !!!"
            report = format_report(title, stats, trades)
            print("\n" + report)
            if trades:
                paths = save_report(trades, report, stats, out_dir, f"{symbol}_{test_start:%Y%m%d}_{end:%Y%m%d}")
                print(f"\nSaved: {paths['summary'].name}, {paths['trades'].name}, {paths['equity'].name} in {out_dir}")

        if len(symbols) > 1 and all_trades:
            all_trades.sort(key=lambda t: t.exit_time)
            stats = summarize(all_trades, cfg)
            title = f"=== ALL SYMBOLS ({', '.join(symbols)}) | {test_start:%Y-%m-%d} to {end:%Y-%m-%d} ==="
            report = format_report(title, stats, all_trades)
            print("\n" + report)
            save_report(all_trades, report, stats, out_dir, f"ALL_{test_start:%Y%m%d}_{end:%Y%m%d}")
    finally:
        source.close()


if __name__ == "__main__":
    main()
