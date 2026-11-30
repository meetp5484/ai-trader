"""Risk Manager - checks every trade against fixed rules and decides the lot size.

Plain code, never AI. Agent 3 must ask it before every order, and asks again
right before sending (prices and open trades may have changed while you were deciding).
"""
import logging
from dataclasses import dataclass
from datetime import datetime, time

from ..broker import floor_to_step
from ..bus import MessageBus

log = logging.getLogger("risk")


@dataclass
class RiskDecision:
    ok: bool
    reason: str = ""
    volume: float = 0.0
    risk_money: float = 0.0


class RiskManager:
    name = "risk"

    def __init__(self, broker, bus: MessageBus, cfg: dict, clock=datetime.now):
        self.broker = broker
        self.bus = bus
        self.rules = cfg["risk"]
        self.allow_real = cfg["execution"]["allow_real_account"]
        self.clock = clock
        self.paused = False
        bus.register(self)

    def check(self, symbol: str, side: str, price: float, sl: float, tp: float) -> RiskDecision:
        r = self.rules
        if self.paused:
            return RiskDecision(False, "trading is paused (you sent STOP). Send START to resume.")

        account = self.broker.account()
        if not account.demo and not self.allow_real:
            return RiskDecision(False, "this is a REAL money account and allow_real_account is false")
        if not ((side == "BUY" and sl < price < tp) or (side == "SELL" and tp < price < sl)):
            return RiskDecision(False, f"price {price} is already outside the stop-loss / target")

        if r.get("one_trade_per_symbol") and self.broker.open_trades_on(symbol):
            return RiskDecision(False, f"a trade on {symbol} is already running (one_trade_per_symbol is on)")
        positions = self.broker.positions()
        if len(positions) >= r["max_open_trades"]:
            return RiskDecision(False, f"already {len(positions)} open trades (max {r['max_open_trades']})")
        if sum(p.symbol == symbol for p in positions) >= r["max_trades_per_symbol"]:
            return RiskDecision(False, f"a trade on {symbol} is already open")

        day_start = self.day_start()
        opened_today = self.bus.count_since("order_opened", day_start)
        if opened_today >= r["max_trades_per_day"]:
            return RiskDecision(False, f"already {opened_today} trades today (max {r['max_trades_per_day']})")
        closed_today = self.broker.closed_profit_since(day_start)
        day_pnl = closed_today + sum(p.profit for p in positions)
        start_balance = account.balance - closed_today
        if day_pnl <= -r["max_daily_loss_pct"] / 100 * start_balance:
            return RiskDecision(
                False, f"daily loss limit reached ({day_pnl:.2f} {account.currency}). No new trades until tomorrow."
            )

        spec = self.broker.spec(symbol)
        if not spec.tradable:
            return RiskDecision(False, f"your broker doesn't allow opening trades on {symbol} (disabled or close-only)")
        tick = self.broker.tick(symbol)
        spread, stop = tick.ask - tick.bid, abs(price - sl)
        if spread > r["max_spread_of_sl"] * stop:
            return RiskDecision(False, f"spread {spread:.5g} is too wide for a {stop:.5g} stop-loss")
        if stop < spec.min_stop_distance:
            return RiskDecision(False, f"stop-loss is closer than the broker allows ({spec.min_stop_distance:.5g})")

        risk_money = account.balance * r["risk_per_trade_pct"] / 100
        per_lot = self.broker.loss_per_lot(symbol, side, price, sl)
        if per_lot <= 0:
            return RiskDecision(False, "could not calculate the loss per lot")
        volume = min(floor_to_step(risk_money / per_lot, spec.volume_step), spec.volume_max)
        if volume < spec.volume_min:
            return RiskDecision(
                False,
                f"stop-loss too wide: the smallest lot ({spec.volume_min}) would risk "
                f"{spec.volume_min * per_lot:.2f} {account.currency}, more than {risk_money:.2f}",
            )
        return RiskDecision(True, volume=volume, risk_money=volume * per_lot)

    def day_start(self) -> datetime:
        return datetime.combine(self.clock().date(), time())

    def status(self) -> dict:
        account = self.broker.account()
        positions = self.broker.positions()
        day_start = self.day_start()
        return {
            "paused": self.paused,
            "account": account,
            "positions": positions,
            "trades_today": self.bus.count_since("order_opened", day_start),
            "pnl_today": self.broker.closed_profit_since(day_start) + sum(p.profit for p in positions),
        }

    def answer(self, question: str, **kwargs):
        if question == "check":
            return self.check(**kwargs)
        if question == "status":
            return self.status()
        if question == "pause":
            self.paused = True
            log.warning("Trading paused")
            return True
        if question == "resume":
            self.paused = False
            log.info("Trading resumed")
            return True
        raise ValueError(f"Risk Manager can't answer {question!r}")
