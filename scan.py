"""Find which pairs a strategy from rules.yaml fired on, at a time you choose.

Replays the candles with the SAME Agent 2 code that runs live (like backtest.py), but only reports
where the strategy's setup happened and how each one played out. Places no orders.
Times are broker server time (MetaQuotes-Demo = UTC+3), the same as MT5 charts.

    python scan.py bollinger_m15                          # last 24 hours, all forex pairs
    python scan.py bollinger_m15 --date 2026-12-08        # one whole day
    python scan.py trend_pullback --at "2026-12-08 16:30" # one moment (+/- 30 minutes)
    python scan.py rsi2_pullback --hours 72 --symbol EURUSD --symbol GBPUSD
    python scan.py --list                                 # names of the strategies in rules.yaml
"""
import argparse
import logging
import sys
from datetime import datetime, timedelta

import numpy as np
import pandas as pd

from backtest import warmup_days
from main import make_source
from trader.backtest import ReplayObserver, check_exit
from trader.agents.analyst import PatternAnalyst
from trader.bus import MessageBus
from trader.config import load_config
from trader.data import TIMEFRAME_MINUTES, DemoSource

# Pairs scanned when --symbol isn't given. Pairs your broker doesn't have are skipped.
FOREX_PAIRS = [
    "EURUSD", "GBPUSD", "USDJPY", "USDCHF", "USDCAD", "AUDUSD", "NZDUSD",
    "EURGBP", "EURJPY", "EURCHF", "EURCAD", "EURAUD", "GBPJPY", "GBPAUD", "GBPCAD",
    "AUDCAD", "AUDJPY", "NZDCAD", "XAUUSD", "XAGUSD",
]


def pick_strategy(cfg: dict, name: str) -> str:
    """Scan only this strategy, even if it is switched off in rules.yaml (in memory; the file is not changed)."""
    items = cfg["rules"]["strategies"]
    names = [s["name"] for s in items]
    match = next((n for n in names if n.lower() == name.lower()), None)
    if match is None:
        sys.exit(f"No strategy {name!r} in rules.yaml. Strategies: {', '.join(names)}")
    cfg["rules"]["strategies"] = [{**s, "enabled": s["name"] == match} for s in items]
    return match


def outcome(side: str, sl: float, tp: float, bars: pd.DataFrame, after: pd.Timestamp, hours: float) -> str:
    """What price did next: the target or the stop first (stop if both in one candle), or still open."""
    future = bars[bars.index >= after].iloc[: int(hours * 60 / 5)]
    for t, row in future.iterrows():
        spread = row["spread"] if "spread" in row else 0.0
        hit = check_exit(side, sl, tp, row["open"], row["high"], row["low"], spread)
        if hit:
            return f"{'TP hit' if hit[1] == 'win' else 'SL hit'} {t:%m-%d %H:%M}"
    return "open / no hit yet"


def scan_symbol(symbol, frames, cfg, strategy, start, end, alerts, hold_hours):
    entry_tf = min(cfg["timeframes"], key=lambda tf: TIMEFRAME_MINUTES[tf])
    bars = frames[entry_tf]
    closes = bars.index + pd.Timedelta(minutes=TIMEFRAME_MINUTES[entry_tf])
    bus = MessageBus(":memory:")
    observer = ReplayObserver(frames, cfg)
    bus.register(observer)
    analyst = PatternAnalyst(bus, {**cfg, "symbols": [symbol]})
    found = []
    first = int(np.searchsorted(closes.values, np.datetime64(start)))
    for i in range(first, len(bars)):
        now = closes[i]
        if now > end:
            break
        observer.set_time(now)
        if not observer.ready():
            continue
        for sig in analyst.analyse_all(symbol, [strategy]):
            if sig.action == "alert" and not alerts:
                continue
            found.append({
                "pair": symbol,
                "time": sig.candle_time,
                "side": sig.side,
                "conf": sig.confidence,
                "type": sig.action,
                "triggers": "+".join(sig.triggers),
                "entry": sig.entry,
                "sl": sig.sl,
                "tp": sig.tp,
                "result": outcome(sig.side, sig.sl, sig.tp, bars, now, hold_hours),
                "reasons": sig.reasons,
            })
    bus.close()
    return found


def main() -> None:
    p = argparse.ArgumentParser(description="Find the pairs where a rules.yaml strategy fired")
    p.add_argument("strategy", nargs="?", help="strategy name from rules.yaml")
    p.add_argument("--list", action="store_true", help="show the strategy names and stop")
    p.add_argument("--date", help="scan one whole day, YYYY-MM-DD (server time)")
    p.add_argument("--at", help='scan around one moment, "YYYY-MM-DD HH:MM" (server time)')
    p.add_argument("--window", type=int, default=30, help="minutes either side of --at (default 30)")
    p.add_argument("--hours", type=float, default=24, help="scan the last N hours (default 24)")
    p.add_argument("--symbol", action="append", help="pair to scan (repeat); default: the forex list in scan.py")
    p.add_argument("--config-symbols", action="store_true", help="scan the symbols in config.yaml instead")
    p.add_argument("--source", choices=["mt5", "demo", "tradingview"], help="data source; default: data_source in config")
    p.add_argument("--alerts", action="store_true", help="also show alert-only triggers")
    p.add_argument("--details", action="store_true", help="print each signal's reasons")
    args = p.parse_args()
    logging.basicConfig(level=logging.ERROR, format="%(levelname)s %(name)s %(message)s")

    cfg = load_config()
    if args.list:
        for s in cfg["rules"]["strategies"]:
            print(f"{s['name']:<18} {'on ' if s.get('enabled', True) else 'off'}  {' '.join(str(s.get('description', '')).split())[:90]}")
        return
    if not args.strategy:
        p.error("give a strategy name (python scan.py --list shows them)")
    strategy = pick_strategy(cfg, args.strategy)
    if args.source:
        cfg["data_source"] = args.source
    symbols = args.symbol or (cfg["symbols"] if args.config_symbols else FOREX_PAIRS)

    now = pd.Timestamp(datetime.now()).floor("5min")
    if args.at:
        moment = pd.Timestamp(args.at)
        start, end = moment - pd.Timedelta(minutes=args.window), moment + pd.Timedelta(minutes=args.window)
    elif args.date:
        start = pd.Timestamp(args.date)
        end = start + pd.Timedelta(days=1)
    else:
        start, end = now - pd.Timedelta(hours=args.hours), now
    hold_hours = cfg["backtest"]["max_hold_hours"]
    data_end = min(now, end + pd.Timedelta(hours=hold_hours)).to_pydatetime()  # a bit after, to see the result
    load_from = start.to_pydatetime() - timedelta(days=warmup_days(cfg))

    if cfg["data_source"] == "demo":
        source = DemoSource(now=data_end, history_days=(data_end - load_from).days + 1)
    else:
        source = make_source(cfg)

    print(f"Scanning {strategy} on {len(symbols)} pairs, {start:%Y-%m-%d %H:%M} to {end:%Y-%m-%d %H:%M} "
          f"(server time, {cfg['data_source']} data)")
    results, skipped = [], []
    try:
        for symbol in symbols:
            try:
                frames = {tf: source.history(symbol, tf, load_from, data_end) for tf in cfg["timeframes"]}
            except RuntimeError as e:
                skipped.append(f"{symbol} ({str(e).split(':')[0]})")
                continue
            sys.stdout.write(f"\r  {symbol}...      ")
            sys.stdout.flush()
            results += scan_symbol(symbol, frames, cfg, strategy, start, end, args.alerts, hold_hours)
    finally:
        source.close()
    sys.stdout.write("\r" + " " * 30 + "\r")

    if skipped:
        print("Skipped (not at your broker or no data): " + ", ".join(skipped))
    if cfg["data_source"] == "demo":
        print("!!! DEMO DATA IS FAKE: this only shows the scanner works !!!")
    if not results:
        print(f"\n{strategy} did not fire on any pair in that time.")
        return
    results.sort(key=lambda r: (r["time"], r["pair"]))
    table = pd.DataFrame(results).drop(columns="reasons")
    print(f"\n{strategy} fired {len(results)} time(s) on {table['pair'].nunique()} pair(s):\n")
    print(table.to_string(index=False))
    if args.details:
        for r in results:
            print(f"\n{r['time']} {r['pair']} {r['side']} ({r['conf']}%)")
            for reason in r["reasons"]:
                print(f"  - {reason}")


if __name__ == "__main__":
    main()
