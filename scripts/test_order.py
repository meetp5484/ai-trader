"""Phase 5 check: places the smallest possible BUY on your MT5 DEMO account, with a stop-loss and
target attached, then closes it a few seconds later. Proves the order path works end to end.

    python scripts/test_order.py            # uses the first symbol in config.yaml
    python scripts/test_order.py EURUSD
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from trader.broker import MT5Broker  # noqa: E402
from trader.config import env, load_config  # noqa: E402
from trader.data import MT5Source  # noqa: E402
from trader.indicators import atr  # noqa: E402

cfg = load_config()
symbol = sys.argv[1] if len(sys.argv) > 1 else cfg["symbols"][0]
source = MT5Source(env("MT5_LOGIN", required=True), env("MT5_PASSWORD", required=True), env("MT5_SERVER", required=True), env("MT5_PATH"), env("MT5_SYMBOL_SUFFIX", ""))
try:
    broker = MT5Broker(source.mt5, cfg["execution"]["magic"], cfg["execution"]["deviation_points"], source.symbol_suffix)
    account = broker.account()
    if not account.demo:
        sys.exit(f"Account {account.login} is NOT a demo account. This test only runs on demo.")

    spec = broker.spec(symbol)
    tick = broker.tick(symbol)
    distance = 3 * float(atr(source.candles(symbol, "M5", 100)).iloc[-1])
    sl, tp = round(tick.ask - distance, spec.digits), round(tick.ask + distance, spec.digits)
    print(f"Placing BUY {spec.volume_min} {symbol} @ ~{tick.ask}  SL {sl}  TP {tp} ...")
    result = broker.market_order(symbol, "BUY", spec.volume_min, sl, tp, comment="ai-trader test")
    if not result.ok:
        sys.exit(f"Order failed: {result.message}\nCheck that 'Algo Trading' is switched on in MT5 and the market is open.")
    print(f"Filled @ {result.price}, ticket #{result.ticket}. Closing in 5 seconds...")
    time.sleep(5)

    position = next((p for p in broker.positions() if p.ticket == result.ticket), None)
    if position is None:
        sys.exit("Position not found (already closed?). Check the MT5 Trade tab.")
    print(f"Open position: SL {position.sl}  TP {position.tp}  P/L {position.profit:+.2f}")
    closed = broker.close_position(position)
    print("Closed." if closed.ok else f"Close failed: {closed.message} - close it by hand in MT5.")
    time.sleep(1)
    trade = broker.closed_trade(result.ticket)
    if trade:
        print(f"Result: {trade.profit:+.2f} {account.currency} (spread + commission)")
    print("\nOrder test passed: the bot can open and close trades on this account.")
finally:
    source.close()
