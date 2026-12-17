"""Brokers: where Agent 3's orders go.

MT5Broker   - real orders in your MetaTrader 5 terminal.
PaperBroker - pretend orders on demo prices, to try the whole flow without MT5 (and for tests).

Both expose the same methods, so the Risk Manager and Agent 3 don't care which one they use.
"""
import itertools
import math
from dataclasses import dataclass
from datetime import datetime, timedelta


@dataclass
class Account:
    login: int
    balance: float
    equity: float
    currency: str
    demo: bool


@dataclass
class Tick:
    bid: float
    ask: float


@dataclass
class SymbolSpec:
    volume_min: float
    volume_max: float
    volume_step: float
    min_stop_distance: float  # in price units
    digits: int
    tradable: bool = True  # False when the broker has set the symbol to disabled or close-only


@dataclass
class Position:
    ticket: int
    symbol: str
    side: str  # BUY or SELL
    volume: float
    open_price: float
    sl: float
    tp: float
    profit: float
    open_time: datetime


@dataclass
class OrderResult:
    ok: bool
    ticket: int = 0
    price: float = 0.0
    volume: float = 0.0
    message: str = ""


@dataclass
class ClosedTrade:
    ticket: int
    symbol: str
    side: str
    volume: float
    close_price: float
    profit: float  # including commission and swap
    reason: str  # tp | sl | manual | stop_out | other


class MT5Broker:
    """Places real orders through the MetaTrader 5 terminal.

    Every order is tagged with `magic`, and only positions with that tag are managed,
    so the bot never touches trades you open by hand.
    Symbols are given without the broker's `symbol_suffix` (e.g. XAUUSD for XAUUSDm); it is added here.
    """

    def __init__(self, mt5, magic: int, deviation_points: int = 20, symbol_suffix: str = ""):
        self.mt5 = mt5
        self.magic = magic
        self.deviation = deviation_points
        self.suffix = symbol_suffix or ""

    def _name(self, symbol: str) -> str:
        """The symbol's name at the broker."""
        return symbol + self.suffix

    def _plain(self, name: str) -> str:
        """The broker's symbol name without the suffix, as used in config.yaml."""
        return name[: -len(self.suffix)] if self.suffix and name.endswith(self.suffix) else name

    def account(self) -> Account:
        a = self.mt5.account_info()
        if a is None:
            raise RuntimeError(f"MT5 account info unavailable: {self.mt5.last_error()}")
        return Account(a.login, a.balance, a.equity, a.currency, a.trade_mode == self.mt5.ACCOUNT_TRADE_MODE_DEMO)

    def tick(self, symbol: str) -> Tick:
        t = self.mt5.symbol_info_tick(self._name(symbol))
        if t is None:
            raise RuntimeError(f"No price for {symbol}: {self.mt5.last_error()}")
        return Tick(t.bid, t.ask)

    def spec(self, symbol: str) -> SymbolSpec:
        i = self._info(symbol)
        closed = (self.mt5.SYMBOL_TRADE_MODE_DISABLED, self.mt5.SYMBOL_TRADE_MODE_CLOSEONLY)
        return SymbolSpec(
            i.volume_min, i.volume_max, i.volume_step, i.trade_stops_level * i.point, i.digits, i.trade_mode not in closed
        )

    def loss_per_lot(self, symbol: str, side: str, price: float, sl: float) -> float:
        """Money lost on 1.0 lot if the stop-loss is hit (MT5 handles contract size and currency conversion)."""
        order_type = self.mt5.ORDER_TYPE_BUY if side == "BUY" else self.mt5.ORDER_TYPE_SELL
        profit = self.mt5.order_calc_profit(order_type, self._name(symbol), 1.0, price, sl)
        if profit is None:
            raise RuntimeError(f"Could not calculate risk for {symbol}: {self.mt5.last_error()}")
        return abs(profit)

    def positions(self) -> list[Position]:
        mt5 = self.mt5
        return [
            Position(
                p.ticket,
                self._plain(p.symbol),
                "BUY" if p.type == mt5.POSITION_TYPE_BUY else "SELL",
                p.volume,
                p.price_open,
                p.sl,
                p.tp,
                p.profit,
                datetime.fromtimestamp(p.time),
            )
            for p in (mt5.positions_get() or [])
            if p.magic == self.magic
        ]

    def open_trades_on(self, symbol: str) -> int:
        """All open trades on this symbol, including ones you opened yourself (any magic number)."""
        return len(self.mt5.positions_get(symbol=self._name(symbol)) or [])

    def market_order(self, symbol: str, side: str, volume: float, sl: float, tp: float, comment: str = "") -> OrderResult:
        mt5 = self.mt5
        tick = self.tick(symbol)
        return self._send(
            {
                "action": mt5.TRADE_ACTION_DEAL,
                "symbol": self._name(symbol),
                "volume": float(volume),
                "type": mt5.ORDER_TYPE_BUY if side == "BUY" else mt5.ORDER_TYPE_SELL,
                "price": tick.ask if side == "BUY" else tick.bid,
                "sl": float(sl),
                "tp": float(tp),
                "deviation": self.deviation,
                "magic": self.magic,
                "comment": comment[:31],
                "type_time": mt5.ORDER_TIME_GTC,
                "type_filling": self._filling(symbol),
            }
        )

    def modify_sl(self, position: Position, sl: float) -> OrderResult:
        return self.modify_levels(position, sl, position.tp)

    def modify_levels(self, position: Position, sl: float, tp: float) -> OrderResult:
        """Move the stop-loss and the target of an open position in one request."""
        mt5 = self.mt5
        return self._send(
            {
                "action": mt5.TRADE_ACTION_SLTP,
                "position": position.ticket,
                "symbol": self._name(position.symbol),
                "sl": float(sl),
                "tp": float(tp),
                "magic": self.magic,
            }
        )

    def close_position(self, position: Position) -> OrderResult:
        mt5 = self.mt5
        tick = self.tick(position.symbol)
        return self._send(
            {
                "action": mt5.TRADE_ACTION_DEAL,
                "position": position.ticket,
                "symbol": self._name(position.symbol),
                "volume": float(position.volume),
                "type": mt5.ORDER_TYPE_SELL if position.side == "BUY" else mt5.ORDER_TYPE_BUY,
                "price": tick.bid if position.side == "BUY" else tick.ask,
                "deviation": self.deviation,
                "magic": self.magic,
                "comment": "ai-trader close",
                "type_time": mt5.ORDER_TIME_GTC,
                "type_filling": self._filling(position.symbol),
            }
        )

    def closed_trade(self, ticket: int) -> ClosedTrade | None:
        """Result of a position that has closed, or None if MT5 hasn't recorded the closing deal yet."""
        mt5 = self.mt5
        deals = mt5.history_deals_get(position=ticket) or []
        exits = [d for d in deals if d.entry in (mt5.DEAL_ENTRY_OUT, mt5.DEAL_ENTRY_OUT_BY)]
        if not exits:
            return None
        entry = next((d for d in deals if d.entry == mt5.DEAL_ENTRY_IN), exits[0])
        reasons = {
            mt5.DEAL_REASON_SL: "sl",
            mt5.DEAL_REASON_TP: "tp",
            mt5.DEAL_REASON_SO: "stop_out",
            mt5.DEAL_REASON_CLIENT: "manual",
            mt5.DEAL_REASON_MOBILE: "manual",
            mt5.DEAL_REASON_WEB: "manual",
        }
        return ClosedTrade(
            ticket,
            self._plain(entry.symbol),
            "BUY" if entry.type == mt5.DEAL_TYPE_BUY else "SELL",
            entry.volume,
            exits[-1].price,
            sum(d.profit + d.commission + d.swap for d in deals),
            reasons.get(exits[-1].reason, "other"),
        )

    def closed_profit_since(self, since: datetime) -> float:
        """Profit of this bot's deals since `since`. Note: MT5 history uses broker server time."""
        deals = self.mt5.history_deals_get(since, datetime.now() + timedelta(days=1)) or []
        return sum(d.profit + d.commission + d.swap for d in deals if d.magic == self.magic)

    def _info(self, symbol: str):
        info = self.mt5.symbol_info(self._name(symbol))
        if info is None:
            raise RuntimeError(f"Symbol {self._name(symbol)} not found: {self.mt5.last_error()}")
        return info

    def _filling(self, symbol: str) -> int:
        """Pick an order filling mode the broker supports for this symbol."""
        mode = self._info(symbol).filling_mode
        if mode & 1:  # SYMBOL_FILLING_FOK
            return self.mt5.ORDER_FILLING_FOK
        if mode & 2:  # SYMBOL_FILLING_IOC
            return self.mt5.ORDER_FILLING_IOC
        return self.mt5.ORDER_FILLING_RETURN

    def _send(self, request: dict) -> OrderResult:
        result = self.mt5.order_send(request)
        if result is None:
            return OrderResult(False, message=f"order_send failed: {self.mt5.last_error()}")
        if result.retcode != self.mt5.TRADE_RETCODE_DONE:
            return OrderResult(False, message=f"retcode {result.retcode}: {result.comment}")
        return OrderResult(True, result.order or request.get("position", 0), result.price, result.volume)


CONTRACT_SIZES = {"XAUUSD": 100.0, "EURUSD": 100_000.0, "GBPUSD": 100_000.0, "BTCUSD": 1.0}


class PaperBroker:
    """Pretend broker: fills at the latest demo price and closes positions when SL or TP is crossed.

    `price_feed(symbol)` returns the current bid. Profit is in USD (fine for XAUUSD, EURUSD, GBPUSD).
    """

    def __init__(self, price_feed, balance: float = 10_000.0, spreads: dict | None = None):
        self.price_feed = price_feed
        self.balance = balance
        self.spreads = spreads or {}
        self._positions: dict[int, Position] = {}
        self._closed: dict[int, tuple[datetime, ClosedTrade]] = {}
        self._tickets = itertools.count(1)

    def account(self) -> Account:
        floating = sum(p.profit for p in self.positions())
        return Account(0, self.balance, self.balance + floating, "USD", demo=True)

    def tick(self, symbol: str) -> Tick:
        bid = float(self.price_feed(symbol))
        return Tick(bid, bid + self.spreads.get(symbol, 0.0))

    def spec(self, symbol: str) -> SymbolSpec:
        price = self.tick(symbol).bid
        digits = 2 if price >= 1000 else 3 if price >= 10 else 5
        return SymbolSpec(0.01, 100.0, 0.01, 0.0, digits)

    def loss_per_lot(self, symbol: str, side: str, price: float, sl: float) -> float:
        return abs(price - sl) * CONTRACT_SIZES.get(symbol, 1.0)

    def positions(self) -> list[Position]:
        for p in list(self._positions.values()):
            tick = self.tick(p.symbol)
            exit_price = tick.bid if p.side == "BUY" else tick.ask
            p.profit = self._pnl(p, exit_price)
            if p.side == "BUY" and exit_price <= p.sl or p.side == "SELL" and exit_price >= p.sl:
                self._close(p, p.sl, "sl")
            elif p.side == "BUY" and exit_price >= p.tp or p.side == "SELL" and exit_price <= p.tp:
                self._close(p, p.tp, "tp")
        return list(self._positions.values())

    def open_trades_on(self, symbol: str) -> int:
        return sum(p.symbol == symbol for p in self.positions())

    def market_order(self, symbol: str, side: str, volume: float, sl: float, tp: float, comment: str = "") -> OrderResult:
        tick = self.tick(symbol)
        price = round(tick.ask if side == "BUY" else tick.bid, self.spec(symbol).digits)
        ticket = next(self._tickets)
        self._positions[ticket] = Position(ticket, symbol, side, volume, price, sl, tp, 0.0, datetime.now())
        return OrderResult(True, ticket, price, volume)

    def modify_sl(self, position: Position, sl: float) -> OrderResult:
        return self.modify_levels(position, sl, position.tp)

    def modify_levels(self, position: Position, sl: float, tp: float) -> OrderResult:
        self._positions[position.ticket].sl = sl
        self._positions[position.ticket].tp = tp
        return OrderResult(True, position.ticket)

    def close_position(self, position: Position) -> OrderResult:
        tick = self.tick(position.symbol)
        price = tick.bid if position.side == "BUY" else tick.ask
        self._close(self._positions[position.ticket], price, "manual")
        return OrderResult(True, position.ticket, price, position.volume)

    def closed_trade(self, ticket: int) -> ClosedTrade | None:
        return self._closed[ticket][1] if ticket in self._closed else None

    def closed_profit_since(self, since: datetime) -> float:
        return sum(trade.profit for when, trade in self._closed.values() if when >= since)

    def _pnl(self, p: Position, price: float) -> float:
        move = price - p.open_price if p.side == "BUY" else p.open_price - price
        return move * p.volume * CONTRACT_SIZES.get(p.symbol, 1.0)

    def _close(self, p: Position, price: float, reason: str) -> None:
        profit = self._pnl(p, price)
        self.balance += profit
        del self._positions[p.ticket]
        self._closed[p.ticket] = (datetime.now(), ClosedTrade(p.ticket, p.symbol, p.side, p.volume, price, profit, reason))


def floor_to_step(volume: float, step: float) -> float:
    return round(math.floor(volume / step + 1e-9) * step, 8)
