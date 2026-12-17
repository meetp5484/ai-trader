"""Phase 4 - Backtester.

Replays history one M5 candle at a time through the SAME Agent 2 code that runs live.
A stand-in for Agent 1 (ReplayObserver) only ever shows candles that had already
closed at that moment, so the rules can't peek into the future.

Each signal becomes a simulated trade that is closed when the stop-loss or target is hit,
or after max_hold_hours. Results are measured in R: +1R = won the amount risked, -1R = lost it.
"""
import logging
from dataclasses import asdict, dataclass
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from .agents.analyst import PatternAnalyst, Signal, confirmed_levels, price_digits  # noqa: E402
from .bus import MessageBus
from .extension import plan_extension  # noqa: E402
from .data import TIMEFRAME_MINUTES  # noqa: E402
from .indicators import trend  # noqa: E402

log = logging.getLogger("backtest")


class ReplayObserver:
    """Stands in for Agent 1 during a backtest: answers with only the candles closed at the replay time."""

    name = "observer"

    def __init__(self, frames: dict[str, pd.DataFrame], cfg: dict):
        self.frames = frames
        self.window = cfg["candles"]
        self.ema_fast = cfg["strategy"]["ema_fast"]
        self.ema_slow = cfg["strategy"]["ema_slow"]
        self._close_times = {
            tf: (df.index + pd.Timedelta(minutes=TIMEFRAME_MINUTES[tf])).values for tf, df in frames.items()
        }
        self._ends: dict[str, int] = {}
        self._trend_cache: dict[tuple[str, int], str] = {}

    def set_time(self, now) -> None:
        """Move the replay clock: from now on only candles that closed at or before `now` are visible."""
        now = np.datetime64(now)
        for tf, closes in self._close_times.items():
            self._ends[tf] = int(np.searchsorted(closes, now, side="right"))

    def ready(self) -> bool:
        return all(end >= self.window for end in self._ends.values())

    def answer(self, question: str, symbol: str, timeframe: str | None = None):
        if question == "candles":
            return self._view(timeframe)
        if question == "trend":
            # The trend only changes when a new candle of that timeframe closes, so cache it.
            key = (timeframe, self._ends[timeframe])
            if key not in self._trend_cache:
                self._trend_cache[key] = trend(self._view(timeframe), self.ema_fast, self.ema_slow)
            return self._trend_cache[key]
        if question == "charts":
            return {}
        raise ValueError(f"ReplayObserver can't answer {question!r}")

    def _view(self, timeframe: str) -> pd.DataFrame:
        end = self._ends[timeframe]
        return self.frames[timeframe].iloc[max(0, end - self.window):end]


@dataclass
class Trade:
    symbol: str
    side: str
    confidence: int
    triggers: str
    signal_time: pd.Timestamp
    entry: float  # signal price (chart / bid price)
    sl: float
    tp: float
    fill: float  # price actually paid: a BUY pays the ask (entry + spread)
    exit_time: pd.Timestamp | None = None
    exit_price: float | None = None
    outcome: str = "open"  # win | loss | timeout | open_at_end
    r: float = 0.0
    strategy: str = ""  # which strategy in rules.yaml took the trade
    initial_sl: float = 0.0  # the first stop-loss: 1R is measured from it even after the stop moves
    base_rr: float = 0.0  # the first target, in R
    extensions: int = 0  # how many times the target was pushed further
    max_hold: pd.Timedelta | None = None  # the strategy's time stop (None = backtest.max_hold_hours)

    @property
    def risk(self) -> float:
        return abs(self.entry - (self.initial_sl or self.sl))

    def close(self, when: pd.Timestamp, price: float, outcome: str) -> None:
        moved = price - self.fill if self.side == "BUY" else self.fill - price
        self.r = moved / self.risk
        if outcome == "loss" and self.r > 0:
            outcome = "locked"  # stop hit after it was moved into profit
        self.exit_time, self.exit_price, self.outcome = when, price, outcome


def check_exit(side: str, sl: float, tp: float, o: float, h: float, l: float, spread: float) -> tuple[float, str] | None:
    """Was the stop-loss or target hit inside this candle? Returns (exit price, outcome) or None.

    Chart prices are bid prices; a SELL is closed by buying at the ask (bid + spread).
    If the candle opens beyond a level (a gap), the exit is at the open, not the level.
    If both levels are touched in one candle we can't know which came first, so we assume the stop (worst case).
    """
    if side == "BUY":
        if o <= sl:
            return o, "loss"
        if o >= tp:
            return o, "win"
        if l <= sl:
            return sl, "loss"
        if h >= tp:
            return tp, "win"
        return None
    o, h, l = o + spread, h + spread, l + spread
    if o >= sl:
        return o, "loss"
    if o <= tp:
        return o, "win"
    if h >= sl:
        return sl, "loss"
    if l <= tp:
        return tp, "win"
    return None


def run_backtest(
    symbol: str,
    frames: dict[str, pd.DataFrame],
    cfg: dict,
    test_start: pd.Timestamp,
    spread: float = 0.0,
    progress=None,
    trade_alerts: bool = False,
    strategies: list[str] | None = None,
    extend_targets: bool | None = None,
) -> list[Trade]:
    """Replay every entry-timeframe candle from test_start onwards. Earlier candles are only used as warm-up.

    `spread` (price units) is used when the data has no recorded per-candle spread.
    `trade_alerts` = also trade the rules whose action is "alert", to see how they would have done.
    `strategies` = only test these strategies from rules.yaml (default: all enabled ones).
    `extend_targets` = push targets further on strong moves (target_extension); None = as in config.yaml.
    """
    bt = cfg["backtest"]
    # Step through the smallest timeframe, so every strategy (M5 or M15 entries) is checked when its candle closes
    entry_tf = min(cfg["timeframes"], key=lambda tf: TIMEFRAME_MINUTES[tf])
    bars = frames[entry_tf]
    closes = bars.index + pd.Timedelta(minutes=TIMEFRAME_MINUTES[entry_tf])
    o, h, l, c = (bars[col].to_numpy() for col in ("open", "high", "low", "close"))
    spreads = bars["spread"].to_numpy() if "spread" in bars else np.full(len(bars), spread)
    max_hold = pd.Timedelta(hours=bt["max_hold_hours"])

    bus = MessageBus(":memory:")
    observer = ReplayObserver(frames, cfg)
    bus.register(observer)
    analyst = PatternAnalyst(bus, {**cfg, "symbols": [symbol]})
    if trade_alerts:
        analyst.strategies = [st.trades_alerts() for st in analyst.strategies]
    ext = cfg.get("target_extension") or {}
    if extend_targets is None:
        extend_targets = bool(ext.get("enabled"))
    candles = lambda tf: observer.answer("candles", symbol, tf)  # noqa: E731

    trades: list[Trade] = []
    open_trades: list[Trade] = []
    waiting: list[tuple[Signal, pd.Timestamp]] = []  # confirmation entries: (signal, deadline)

    def open_trade(signal: Signal, entry: float, sl: float, tp: float, when: pd.Timestamp, spread_now: float) -> Trade | None:
        trade = Trade(
            symbol=symbol,
            side=signal.side,
            confidence=signal.confidence,
            triggers=f"{signal.strategy}: {'+'.join(signal.triggers)}",
            strategy=signal.strategy,
            signal_time=when,
            entry=entry,
            sl=sl,
            tp=tp,
            fill=entry + (spread_now if signal.side == "BUY" else 0.0),
            initial_sl=sl,
            base_rr=abs(tp - entry) / abs(entry - sl) if entry != sl else 0.0,
            max_hold=pd.Timedelta(minutes=signal.max_hold_minutes) if signal.max_hold_minutes else None,
        )
        if trade.risk <= 0:
            return None
        trades.append(trade)
        open_trades.append(trade)
        return trade

    first = int(np.searchsorted(closes.values, np.datetime64(test_start)))
    total = len(bars) - first
    for i in range(first, len(bars)):
        now = closes[i]
        for trade in list(open_trades):
            hit = check_exit(trade.side, trade.sl, trade.tp, o[i], h[i], l[i], spreads[i])
            if hit is None and now - trade.signal_time >= (trade.max_hold or max_hold):
                hit = (c[i] + (spreads[i] if trade.side == "SELL" else 0.0), "timeout")
            if hit:
                trade.close(now, *hit)
                open_trades.remove(trade)

        # Target extension: a trade near its target with the move still strong gets a further target
        if extend_targets and open_trades:
            observer.set_time(now)
            if observer.ready():
                for trade in open_trades:
                    price = c[i] if trade.side == "BUY" else c[i] + spreads[i]  # where it would close now
                    plan, _ = plan_extension(trade.side, trade.entry, trade.risk, trade.base_rr, trade.tp, trade.sl,
                                             price, candles, ext, cfg["strategy"], price_digits(trade.entry))
                    if plan:
                        trade.tp, trade.sl = plan.tp, plan.sl
                        trade.extensions += 1

        # Confirmation entries: did this candle break the signal candle's low (SELL) / high (BUY) in time?
        for signal, deadline in list(waiting):
            if now > deadline:
                waiting.remove((signal, deadline))
                continue
            sell = signal.side == "SELL"
            if (l[i] <= signal.confirm_price) if sell else (h[i] >= signal.confirm_price):
                waiting.remove((signal, deadline))
                price = min(o[i], signal.confirm_price) if sell else max(o[i], signal.confirm_price)  # a gap fills at the open
                trade = open_trade(signal, *confirmed_levels(signal, price), now, spreads[i])
                # The rest of this candle may already hit the stop or target; counted the worst way
                hit = trade and check_exit(trade.side, trade.sl, trade.tp, price, h[i], l[i], spreads[i])
                if hit:
                    trade.close(now, *hit)
                    open_trades.remove(trade)

        if progress and (i - first) % 2000 == 0:
            progress(i - first, total)
        if (open_trades or waiting) and bt["one_trade_at_a_time"]:
            continue
        observer.set_time(now)
        if not observer.ready():
            continue
        signal = analyst.analyse(symbol, strategies)
        if signal is None or signal.action != "signal":
            continue
        if signal.confirm_price is not None:
            waiting.append((signal, now + pd.Timedelta(minutes=signal.confirm_minutes)))
            continue
        open_trade(signal, signal.entry, signal.sl, signal.tp, now, spreads[i])

    for trade in open_trades:  # still running when the data ends: value it at the last close
        trade.close(closes[-1], c[-1] + (spreads[-1] if trade.side == "SELL" else 0.0), "open_at_end")
    bus.close()
    if progress:
        progress(total, total)
    return trades


def _streak(flags: np.ndarray) -> int:
    best = run = 0
    for flag in flags:
        run = run + 1 if flag else 0
        best = max(best, run)
    return best


def summarize(trades: list[Trade], cfg: dict) -> dict:
    bt = cfg["backtest"]
    if not trades:
        return {"trades": 0}
    r = np.array([t.r for t in trades])
    wins, losses = r[r > 0], r[r <= 0]
    cum = np.concatenate([[0.0], r.cumsum()])
    balance = bt["starting_balance"] * np.cumprod(np.concatenate([[1.0], 1 + bt["risk_per_trade"] * r]))
    avg_win = float(wins.mean()) if len(wins) else 0.0
    avg_loss = float(losses.mean()) if len(losses) else 0.0
    realized_rr = avg_win / abs(avg_loss) if avg_loss else float("inf")
    hold = pd.Series([t.exit_time - t.signal_time for t in trades])
    return {
        "trades": len(trades),
        "wins": len(wins),
        "losses": len(losses),
        "timeouts": sum(t.outcome == "timeout" for t in trades),
        "win_rate": len(wins) / len(trades),
        "avg_win_r": avg_win,
        "avg_loss_r": avg_loss,
        "planned_rr": float(np.mean([abs(t.tp - t.entry) / t.risk for t in trades])),
        "realized_rr": realized_rr,
        "breakeven_win_rate": 1 / (1 + realized_rr) if realized_rr != float("inf") else 0.0,
        "expectancy_r": float(r.mean()),
        "total_r": float(r.sum()),
        "profit_factor": float(wins.sum() / abs(losses.sum())) if losses.sum() else float("inf"),
        "max_losing_streak": _streak(r <= 0),
        "max_winning_streak": _streak(r > 0),
        "max_drawdown_r": float((np.maximum.accumulate(cum) - cum).max()),
        "risk_per_trade": bt["risk_per_trade"],
        "start_balance": float(balance[0]),
        "end_balance": float(balance[-1]),
        "max_drawdown_pct": float(((np.maximum.accumulate(balance) - balance) / np.maximum.accumulate(balance)).max()),
        "avg_hold": hold.mean(),
    }


def breakdown(trades: list[Trade], by: str) -> pd.DataFrame:
    """Trades, win rate and total R grouped by 'strategy', 'side', 'triggers' or 'month'."""
    df = pd.DataFrame([asdict(t) for t in trades])
    if df.empty:
        return df
    df["month"] = pd.to_datetime(df["signal_time"]).dt.strftime("%Y-%m")
    grouped = df.groupby(by)["r"]
    return pd.DataFrame(
        {"trades": grouped.size(), "win_rate": grouped.apply(lambda x: (x > 0).mean()), "total_r": grouped.sum()}
    )


def format_report(title: str, stats: dict, trades: list[Trade]) -> str:
    if stats["trades"] == 0:
        return f"{title}\nNo trades were taken in this period."
    pct = lambda x: f"{x * 100:.1f}%"  # noqa: E731
    lines = [
        title,
        "",
        f"Trades:              {stats['trades']}  (wins {stats['wins']}, losses {stats['losses']}, closed on time limit {stats['timeouts']})",
        f"Win rate:            {pct(stats['win_rate'])}   (break-even win rate at this risk-reward: {pct(stats['breakeven_win_rate'])})",
        f"Risk-reward:         planned 1:{stats['planned_rr']:.2f}, actual 1:{stats['realized_rr']:.2f}  (avg win {stats['avg_win_r']:+.2f}R, avg loss {stats['avg_loss_r']:+.2f}R)",
        f"Expectancy:          {stats['expectancy_r']:+.3f}R per trade   (total {stats['total_r']:+.1f}R)",
        f"Profit factor:       {stats['profit_factor']:.2f}   (above 1.0 = made money)",
        f"Longest losing run:  {stats['max_losing_streak']} trades in a row   (longest winning run: {stats['max_winning_streak']})",
        f"Max drawdown:        {stats['max_drawdown_r']:.1f}R   = {pct(stats['max_drawdown_pct'])} of the account at this risk per trade",
        f"Account simulation:  {stats['start_balance']:,.0f} -> {stats['end_balance']:,.0f}",
        f"Avg time in trade:   {format_duration(stats['avg_hold'])}",
    ]
    groups = [("side", "By direction"), ("triggers", "By strategy: entry trigger"), ("month", "By month")]
    if len({t.strategy for t in trades}) > 1:
        groups.insert(0, ("strategy", "By strategy"))
    for by, label in groups:
        table = breakdown(trades, by)
        lines += ["", f"{label}:"]
        for key, row in table.iterrows():
            lines.append(f"  {key:<44} {int(row.trades):>4} trades   win {pct(row.win_rate):>6}   {row.total_r:+7.1f}R")
    lines += ["", verdict(stats)]
    return "\n".join(lines)


def format_duration(td: pd.Timedelta) -> str:
    minutes = int(td.total_seconds() // 60)
    days, minutes = divmod(minutes, 1440)
    hours, minutes = divmod(minutes, 60)
    return (f"{days}d " if days else "") + f"{hours}h {minutes:02d}m"


def verdict(stats: dict) -> str:
    if stats["trades"] < 100:
        note = f"Only {stats['trades']} trades - too few to trust. Test a longer period or more symbols."
    elif stats["expectancy_r"] <= 0:
        note = "These rules LOST money over this period. Change the rules before moving to Phase 5."
    elif stats["profit_factor"] < 1.2:
        note = "Barely profitable - small changes in spread or market conditions could turn this negative."
    else:
        note = "Profitable over this period. Next: check it holds on other periods and symbols, then run it on demo."
    return f"Verdict: {note}\n(Past results don't guarantee future results.)"


def save_report(trades: list[Trade], report: str, stats: dict, out_dir: Path, name: str) -> dict[str, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    paths = {"summary": out_dir / f"{name}_summary.txt", "trades": out_dir / f"{name}_trades.csv", "equity": out_dir / f"{name}_equity.png"}
    paths["summary"].write_text(report, encoding="utf-8")
    pd.DataFrame([asdict(t) for t in trades]).to_csv(paths["trades"], index=False)

    fig, ax = plt.subplots(figsize=(11, 5))
    if trades:
        r = np.array([t.r for t in trades])
        balance = stats["start_balance"] * np.cumprod(1 + stats["risk_per_trade"] * r)
        ax.plot([t.exit_time for t in trades], balance, color="#1f77b4")
        ax.axhline(stats["start_balance"], color="#888888", linestyle="--", linewidth=0.8)
    ax.set_title(f"{name} - account balance ({len(trades)} trades)")
    ax.set_ylabel("Balance")
    ax.grid(alpha=0.3)
    fig.autofmt_xdate()
    fig.savefig(paths["equity"], dpi=100, bbox_inches="tight")
    plt.close(fig)
    return paths
