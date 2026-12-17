"""Phase 1 check: connects to MetaTrader 5 and prints your account and the last candle per symbol.

    python scripts/check_mt5.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from trader.config import env, load_config  # noqa: E402
from trader.data import MT5Source  # noqa: E402

cfg = load_config()
source = MT5Source(env("MT5_LOGIN", required=True), env("MT5_PASSWORD", required=True), env("MT5_SERVER", required=True), env("MT5_PATH"), env("MT5_SYMBOL_SUFFIX", ""))
try:
    account = source.mt5.account_info()
    mode = {0: "DEMO", 1: "CONTEST", 2: "REAL"}.get(account.trade_mode, "?")
    print(f"Connected: {account.name}  login={account.login}  server={account.server}  {mode} account")
    print(f"Balance: {account.balance} {account.currency}\n")
    for symbol in cfg["symbols"]:
        for tf in cfg["timeframes"]:
            df = source.candles(symbol, tf, 5)
            last = df.iloc[-1]
            print(f"{symbol:8} {tf:4} {df.index[-1]}  O={last.open} H={last.high} L={last.low} C={last.close}")
finally:
    source.close()
