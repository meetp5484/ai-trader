"""Agent 3 - Trade Executor.

For every signal from Agent 2:
  1. asks the Risk Manager whether the trade is allowed and how big it may be;
  2. mode "approval": sends it to you and waits for "YES <id>" / "NO <id>";
     mode "auto": places it straight away;
  3. right before sending the order, checks again that price hasn't run away and the rules still allow it;
  4. places a market order with the stop-loss and target attached;
  5. watches open trades: moves the stop to breakeven at +1R and tells you when SL or TP is hit.

Your replies: YES <id>, NO <id>, STATUS, STOP (pause new trades), START (resume).
"""
import itertools
import logging
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta

from ..broker import Position
from ..bus import MessageBus
from .analyst import Signal, confirmed_levels

log = logging.getLogger("executor")

HELP = "Commands: YES <id> = place trade, NO <id> = skip it, STATUS, STOP = pause new trades, START = resume"


@dataclass
class PendingTrade:
    id: int
    signal: Signal
    created: datetime


@dataclass
class WaitingTrade:
    """A signal waiting for the next candle to break the signal candle's low (SELL) / high (BUY)."""

    signal: Signal
    until: datetime


class TradeExecutor:
    name = "executor"

    def __init__(self, broker, bus: MessageBus, notifier, cfg: dict, clock=datetime.now):
        ex = cfg["execution"]
        self.broker = broker
        self.bus = bus
        self.notifier = notifier
        self.mode = ex["mode"]
        self.timeout = timedelta(minutes=ex["approval_timeout_minutes"])
        self.max_drift_r = ex["max_entry_drift_r"]
        self.breakeven_at_r = ex.get("breakeven_at_r")
        self.send_charts = cfg["notify"].get("send_charts", False)
        self.clock = clock
        self.currency = broker.account().currency
        self.pending: dict[int, PendingTrade] = {}
        self.waiting: list[WaitingTrade] = []  # confirmation entries
        self.tracked: dict[int, dict] = {}
        self._ids = itertools.count(1)
        bus.register(self)
        self._adopt_open_positions()

    # ---- signals from Agent 2 -------------------------------------------------

    def on_signal(self, signal: Signal) -> None:
        if signal.action == "alert":  # rules.yaml says: tell me, don't trade
            self._send(signal.message(), signal)
            return
        decision = self._check_risk(signal, self._market_price(signal))
        if not decision.ok:
            self.bus.publish(self.name, "trade_blocked", {"signal": asdict(signal), "reason": decision.reason})
            self._send(signal.message(footer=f"⛔ Not traded: {decision.reason}"), signal)
            return
        if signal.confirm_price is not None:
            self.waiting.append(WaitingTrade(signal, self.clock() + timedelta(minutes=signal.confirm_minutes)))
            self.bus.publish(self.name, "confirmation_waiting", {"signal": asdict(signal)})
            direction = "below" if signal.side == "SELL" else "above"
            self._send(signal.message(footer=(
                f"⏳ Waiting for confirmation: {signal.side.lower()} only if price breaks {direction} "
                f"{signal.confirm_price} within {signal.confirm_minutes} min."
            )), signal)
            return
        self._act(signal, decision)

    def _act(self, signal: Signal, decision) -> None:
        """Auto mode: place the order. Approval mode: ask YES/NO."""
        if self.mode == "auto":
            self._send(signal.message(footer="⚡ Auto mode: placing the order now."), signal)
            self._execute(signal)
            return
        pending = PendingTrade(next(self._ids), signal, self.clock())
        self.pending[pending.id] = pending
        self.bus.publish(self.name, "approval_requested", {"id": pending.id, "signal": asdict(signal)})
        minutes = int(self.timeout.total_seconds() // 60)
        footer = (
            f"Lot size {decision.volume} | risk {decision.risk_money:.2f} {self.currency}\n"
            f"👉 Reply YES {pending.id} to place this order or NO {pending.id} to skip (expires in {minutes} min)."
        )
        self._send(signal.message(footer=footer), signal)

    # ---- called every few seconds by main.py ----------------------------------

    def tick(self) -> None:
        try:
            for text in self.notifier.inbox():
                self.handle(text)
        except Exception:
            log.exception("Could not read replies")
        self._expire()
        self._check_confirmations()
        self.monitor()

    def _check_confirmations(self) -> None:
        now = self.clock()
        for waiting in list(self.waiting):
            signal = waiting.signal
            try:
                price = self._market_price(signal)
            except Exception:
                log.exception("Could not read the price of %s", signal.symbol)
                continue
            broke = price <= signal.confirm_price if signal.side == "SELL" else price >= signal.confirm_price
            if broke:
                self.waiting.remove(waiting)
                signal.entry, signal.sl, signal.tp = confirmed_levels(signal, price)
                self.bus.publish(self.name, "confirmed", {"signal": asdict(signal), "price": price})
                log.info("Confirmed %s %s at %s (broke %s)", signal.side, signal.symbol, price, signal.confirm_price)
                decision = self._check_risk(signal, price)
                if not decision.ok:
                    self.bus.publish(self.name, "trade_blocked", {"signal": asdict(signal), "reason": decision.reason})
                    self.notifier.send(f"⛔ {signal.side} {signal.symbol} confirmed but not traded: {decision.reason}")
                    continue
                if self.mode == "auto":
                    self._execute(signal)  # its "Order placed" message is the confirmation
                else:
                    self._act(signal, decision)
            elif now >= waiting.until:
                self.waiting.remove(waiting)
                self.bus.publish(self.name, "confirmation_expired", {"signal": asdict(signal)})
                self.notifier.send(
                    f"⌛ {signal.side} {signal.symbol} not confirmed: price didn't break {signal.confirm_price} "
                    f"within {signal.confirm_minutes} min - no trade."
                )

    def handle(self, text: str) -> None:
        words = text.strip().upper().split()
        if not words:
            return
        command, arg = words[0], (words[1].lstrip("#") if len(words) > 1 else None)
        self.bus.publish(self.name, "command", {"text": text})
        log.info("Command received: %s", text.strip())

        if command in ("YES", "Y", "NO", "N"):
            pending = self._find_pending(arg)
            if pending is None:
                waiting = ", ".join(f"#{p.id} {p.signal.side} {p.signal.symbol}" for p in self.pending.values())
                question = f"No waiting trade #{arg}." if arg else "Which trade?"
                self.notifier.send(question + (f" Waiting: {waiting}" if waiting else " Nothing is waiting."))
                return
            del self.pending[pending.id]
            if command in ("YES", "Y"):
                self._execute(pending.signal)
            else:
                self.bus.publish(self.name, "approval_declined", {"id": pending.id})
                self.notifier.send(f"👍 Skipped #{pending.id} {pending.signal.side} {pending.signal.symbol}.")
        elif command in ("STOP", "PAUSE"):
            self.bus.ask(self.name, "risk", "pause")
            dropped = len(self.pending) + len(self.waiting)
            self.pending.clear()
            self.waiting.clear()
            self.notifier.send(
                "⏸ Trading paused. No new trades until you send START. "
                f"Open trades keep their stop-loss and target.{f' Dropped {dropped} waiting signal(s).' if dropped else ''}"
            )
        elif command in ("START", "RESUME"):
            self.bus.ask(self.name, "risk", "resume")
            self.notifier.send("▶️ Trading resumed.")
        elif command == "STATUS":
            self.notifier.send(self.status_text())
        else:
            self.notifier.send(HELP)

    # ---- placing orders --------------------------------------------------------

    def _execute(self, signal: Signal) -> None:
        price = self._market_price(signal)
        stop = abs(signal.entry - signal.sl)
        if abs(price - signal.entry) > self.max_drift_r * stop:
            return self._fail(signal, f"price moved to {price} since the signal ({signal.entry})")
        decision = self._check_risk(signal, price)
        if not decision.ok:
            return self._fail(signal, decision.reason)

        result = self.broker.market_order(
            signal.symbol, signal.side, decision.volume, signal.sl, signal.tp, comment=f"ai-trader {signal.side}"
        )
        if not result.ok:
            return self._fail(signal, f"broker rejected the order ({result.message})")

        self.tracked[result.ticket] = {
            "symbol": signal.symbol,
            "side": signal.side,
            "risk": abs(result.price - signal.sl),
            "breakeven_done": False,
            "close_by": self.clock() + timedelta(minutes=signal.max_hold_minutes) if signal.max_hold_minutes else None,
        }
        self.bus.publish(
            self.name,
            "order_opened",
            {"ticket": result.ticket, "price": result.price, "volume": result.volume, "risk": abs(result.price - signal.sl), "signal": asdict(signal)},
        )
        log.info("Order placed: %s %s %s @ %s ticket %s", signal.side, result.volume, signal.symbol, result.price, result.ticket)
        self.notifier.send(
            f"✅ Order placed: {signal.side} {result.volume} {signal.symbol} @ {result.price}\n"
            f"{self._money_lines(signal, result, decision)}\n"
            f"Ticket #{result.ticket}"
        )

    def _money_lines(self, signal: Signal, result, decision) -> str:
        """What the trade earns at the target and loses at the stop, from the actual fill price and lot size."""
        try:
            win = self.broker.loss_per_lot(signal.symbol, signal.side, result.price, signal.tp) * result.volume
            loss = self.broker.loss_per_lot(signal.symbol, signal.side, result.price, signal.sl) * result.volume
            balance = self.broker.account().balance
            digits = self.broker.spec(signal.symbol).digits
        except Exception:
            log.exception("Could not work out the profit at target for %s", signal.symbol)
            return f"Stop-loss {signal.sl} | Target {signal.tp} | risk {decision.risk_money:.2f} {self.currency}"
        pct = lambda money: f" ({money / balance:.2%})" if balance else ""  # noqa: E731
        rr = abs(signal.tp - result.price) / abs(result.price - signal.sl)
        return (
            f"🎯 Target {round(signal.tp, digits)} → +{win:,.2f} {self.currency}{pct(win)}\n"
            f"🛑 Stop-loss {round(signal.sl, digits)} → -{loss:,.2f} {self.currency}{pct(loss)}\n"
            f"Risk-reward 1:{rr:.2f}"
        )

    def _fail(self, signal: Signal, reason: str) -> None:
        self.bus.publish(self.name, "order_failed", {"signal": asdict(signal), "reason": reason})
        log.warning("Not placed %s %s: %s", signal.side, signal.symbol, reason)
        self.notifier.send(f"❌ {signal.side} {signal.symbol} not placed: {reason}")

    def _check_risk(self, signal: Signal, price: float):
        return self.bus.ask(
            self.name, "risk", "check", symbol=signal.symbol, side=signal.side, price=price, sl=signal.sl, tp=signal.tp
        )

    def _market_price(self, signal: Signal) -> float:
        tick = self.broker.tick(signal.symbol)
        return tick.ask if signal.side == "BUY" else tick.bid

    # ---- watching open trades --------------------------------------------------

    def monitor(self) -> None:
        try:
            open_now = {p.ticket: p for p in self.broker.positions()}
        except Exception:
            log.exception("Could not read open positions")
            return
        for ticket, info in list(self.tracked.items()):
            position = open_now.get(ticket)
            if position is not None:
                if info.get("close_by") and self.clock() >= info["close_by"] and not info.get("time_stopped"):
                    self._time_stop(position, info)
                else:
                    self._maybe_breakeven(position, info)
                continue
            closed = self.broker.closed_trade(ticket)
            if closed is None:
                continue  # closing deal not in the history yet; try again next tick
            del self.tracked[ticket]
            self.bus.publish(self.name, "position_closed", asdict(closed))
            if info.get("time_stopped"):
                icon, label = "⏱", "Time stop: closed at market"
            elif closed.reason == "sl" and closed.profit > 0:
                icon, label = "🔒", "Stop-loss hit in profit (profit locked)"
            elif closed.reason == "sl" and info["breakeven_done"]:
                icon, label = "🔒", "Closed at breakeven"
            else:
                icon, label = {
                    "tp": ("✅", "Target hit"),
                    "sl": ("❌", "Stop-loss hit"),
                    "manual": ("✋", "Closed manually"),
                    "stop_out": ("⚠️", "Closed by broker (margin stop-out)"),
                }.get(closed.reason, ("ℹ️", "Trade closed"))
            self.notifier.send(
                f"{icon} {label}: {closed.side} {closed.volume} {closed.symbol} closed @ {closed.close_price}\n"
                f"Result: {closed.profit:+.2f} {self.currency}"
            )

    def _maybe_breakeven(self, p: Position, info: dict) -> None:
        if self.breakeven_at_r is None or info["breakeven_done"]:
            return
        tick = self.broker.tick(p.symbol)
        progress = tick.bid - p.open_price if p.side == "BUY" else p.open_price - tick.ask
        if progress < self.breakeven_at_r * info["risk"]:
            return
        already = p.sl >= p.open_price if p.side == "BUY" else p.sl <= p.open_price
        if not already:
            result = self.broker.modify_sl(p, p.open_price)
            if not result.ok:
                log.warning("Could not move stop to breakeven on #%s: %s", p.ticket, result.message)
                return
            self.notifier.send(
                f"🔒 {p.side} {p.symbol} is +{self.breakeven_at_r:g}R: stop-loss moved to entry ({p.open_price}). "
                "This trade can no longer lose (except for gaps)."
            )
        info["breakeven_done"] = True

    def _time_stop(self, p: Position, info: dict) -> None:
        """The strategy's max_hold_minutes is up and neither the stop nor the target was hit: close at market."""
        result = self.broker.close_position(p)
        if not result.ok:
            log.warning("Time stop: could not close #%s %s %s: %s", p.ticket, p.side, p.symbol, result.message)
            if not info.get("time_stop_failed"):
                info["time_stop_failed"] = True
                self.notifier.send(f"⚠️ Time stop: could not close {p.side} {p.symbol} #{p.ticket} ({result.message}). "
                                   "Close it in MT5, the bot keeps trying.")
            return
        info["time_stopped"] = True  # the result message comes when the closing deal is recorded
        log.info("Time stop: closed #%s %s %s at %s", p.ticket, p.side, p.symbol, result.price)

    def _adopt_open_positions(self) -> None:
        """After a restart, keep managing the bot's trades that are still open."""
        opened = {m["payload"]["ticket"]: m for m in self.bus.latest("order_opened", 500)}
        for p in self.broker.positions():
            message = opened.get(p.ticket)
            info = message["payload"] if message else {}
            hold = (info.get("signal") or {}).get("max_hold_minutes")
            close_by = None
            if hold:  # the clock started when the order was placed (bus times are UTC)
                placed = datetime.fromisoformat(message["created_at"]).astimezone().replace(tzinfo=None)
                close_by = placed + timedelta(minutes=hold)
            at_entry = p.sl >= p.open_price if p.side == "BUY" else 0 < p.sl <= p.open_price
            self.tracked[p.ticket] = {
                "symbol": p.symbol,
                "side": p.side,
                "risk": info.get("risk") or abs(p.open_price - p.sl),
                "breakeven_done": at_entry,
                "close_by": close_by,
            }
        if self.tracked:
            log.info("Managing %d open trade(s) from before the restart", len(self.tracked))

    # ---- helpers -----------------------------------------------------------------

    def _expire(self) -> None:
        now = self.clock()
        for pending in list(self.pending.values()):
            if now - pending.created > self.timeout:
                del self.pending[pending.id]
                self.bus.publish(self.name, "approval_expired", {"id": pending.id})
                self.notifier.send(f"⌛ #{pending.id} {pending.signal.side} {pending.signal.symbol} expired - not traded.")

    def _find_pending(self, arg: str | None) -> PendingTrade | None:
        if arg is None:
            return next(iter(self.pending.values())) if len(self.pending) == 1 else None
        return self.pending.get(int(arg)) if arg.isdigit() else None

    def _send(self, text: str, signal: Signal) -> None:
        images = list(signal.charts.values()) if self.send_charts and signal.charts else None
        self.notifier.send(text, images=images)

    def status_text(self) -> str:
        s = self.bus.ask(self.name, "risk", "status")
        a = s["account"]
        lines = [
            f"📊 Status - mode {self.mode}, trading {'PAUSED' if s['paused'] else 'ACTIVE'}",
            f"Account {'PAPER' if a.login == 0 else 'DEMO' if a.demo else 'REAL'} {a.login or ''}: "
            f"balance {a.balance:,.2f} {a.currency}, equity {a.equity:,.2f}",
            f"Today: {s['trades_today']} trade(s), P/L {s['pnl_today']:+.2f}",
        ]
        if s["positions"]:
            lines.append("Open trades:")
            lines += [
                f"• {p.side} {p.volume} {p.symbol} @ {p.open_price}  SL {p.sl}  TP {p.tp}  P/L {p.profit:+.2f}"
                for p in s["positions"]
            ]
        else:
            lines.append("No open trades.")
        if self.waiting:
            lines.append("Waiting for confirmation: " + ", ".join(
                f"{w.signal.side} {w.signal.symbol} (break {w.signal.confirm_price})" for w in self.waiting))
        if self.pending:
            lines.append("Waiting for your reply: " + ", ".join(f"#{p.id} {p.signal.side} {p.signal.symbol}" for p in self.pending.values()))
        return "\n".join(lines)

    def answer(self, question: str, **kwargs):
        if question == "status":
            return self.status_text()
        raise ValueError(f"Executor can't answer {question!r}")
