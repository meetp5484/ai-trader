"""AI Trader - runs the agents every 5 minutes, just after each candle closes.

    python main.py          # run forever (Ctrl+C to stop)
    python main.py --once   # run one analysis cycle now and exit (signals only, never places orders)
"""
import argparse
import logging
import time
from datetime import datetime, timedelta

from trader.agents.analyst import PatternAnalyst
from trader.agents.executor import TradeExecutor
from trader.agents.manager import TradeManager
from trader.agents.observer import MarketObserver
from trader.agents.risk import RiskManager
from trader.broker import MT5Broker, PaperBroker
from trader.bus import MessageBus
from trader.config import ROOT, env, load_config
from trader.data import DemoSource, MT5Source, TradingViewSource
from trader.notify import make_notifier

log = logging.getLogger("main")


def setup_logging() -> None:
    (ROOT / "logs").mkdir(exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)-9s %(message)s",
        handlers=[logging.StreamHandler(), logging.FileHandler(ROOT / "logs" / "trader.log", encoding="utf-8")],
    )


def make_source(cfg: dict):
    if cfg["data_source"] == "mt5":
        return MT5Source(
            env("MT5_LOGIN", required=True),
            env("MT5_PASSWORD", required=True),
            env("MT5_SERVER", required=True),
            env("MT5_PATH"),
            env("MT5_SYMBOL_SUFFIX", ""),
        )
    if cfg["data_source"] == "tradingview":
        tv = cfg.get("tradingview", {})
        return TradingViewSource(
            env("TV_USERNAME"),
            env("TV_PASSWORD"),
            symbols=tv.get("symbols"),
            exchange=tv.get("exchange", "OANDA"),
            server_timezone=tv.get("server_timezone", "NY+7"),
            idle_retry_minutes=tv.get("idle_retry_minutes", 30),
        )
    if cfg["data_source"] == "demo":
        return DemoSource()
    raise ValueError(f"Unknown data_source {cfg['data_source']!r} (use demo, mt5 or tradingview)")


def execution_mode(cfg: dict, once: bool = False) -> str:
    """off / approval / auto. Without MT5 there is no account to trade on, so TradingView data means signals only."""
    mode = cfg["execution"]["mode"]
    if mode is False or once:
        mode = "off"  # YAML reads a bare `off` as False
    mode = str(mode).strip().lower()
    if mode not in ("off", "approval", "auto"):
        raise SystemExit(f"execution.mode must be off, approval or auto, got {cfg['execution']['mode']!r}")
    if cfg["data_source"] == "tradingview" and mode != "off":
        log.warning("data_source: tradingview can't place orders - running signals only (execution.mode: off)")
        mode = "off"
    cfg["execution"]["mode"] = mode
    return mode


def make_broker(cfg: dict, source):
    ex = cfg["execution"]
    if isinstance(source, MT5Source):
        return MT5Broker(source.mt5, ex["magic"], ex["deviation_points"], source.symbol_suffix)
    return PaperBroker(
        lambda symbol: source.candles(symbol, "M5", 1)["close"].iloc[-1],
        balance=ex["paper_balance"],
        spreads=cfg["backtest"]["spread"],
    )


def make_reviewer(cfg: dict):
    if not cfg["ai_review"]["enabled"]:
        return None
    if cfg["ai_review"].get("provider", "anthropic") == "ollama":
        from trader.ai_review import OllamaChartReviewer

        return OllamaChartReviewer(cfg)  # free local model, no API key
    from trader.ai_review import ChartReviewer

    env("ANTHROPIC_API_KEY", required=True)
    return ChartReviewer(cfg["ai_review"]["model"], cfg["ai_review"]["effort"])


def make_ai_levels(cfg: dict):
    if not cfg.get("ai_levels", {}).get("enabled"):
        return None
    from trader.ai_levels import AILevels

    return AILevels(cfg)


def make_trade_manager(cfg: dict, broker, bus: MessageBus, notifier):
    tm = cfg.get("trade_manager", {})
    if not tm.get("enabled"):
        return None
    advisor = None
    if tm.get("use_ai"):
        from trader.ai_levels import AIStopAdvisor

        advisor = AIStopAdvisor(cfg, "trade_manager" if tm.get("model") else "ai_levels")
    return TradeManager(broker, bus, notifier, cfg, advisor=advisor)


def seconds_until_next_run(now: datetime, every_minutes: int, delay_seconds: int) -> float:
    """Seconds until the next candle close (e.g. :00, :05, :10 ...) plus a small delay."""
    base = now.replace(second=0, microsecond=0)
    next_close = base + timedelta(minutes=every_minutes - base.minute % every_minutes)
    return (next_close + timedelta(seconds=delay_seconds) - now).total_seconds()


def run_cycle(observer: MarketObserver, analyst: PatternAnalyst, notifier, executor: TradeExecutor | None,
              manager: TradeManager | None = None) -> None:
    change = analyst.reload_rules()  # rules.yaml edited while running: strategies switched on/off etc.
    if change:
        notifier.send(change)
    observer.run()
    if manager:
        manager.run()  # tighten stops on open trades first, using the candle that just closed
    for signal in analyst.run():
        log.info(
            "%s %s %s entry=%s sl=%s tp=%s (%s%%) strategy=%s rules=%s",
            signal.action.upper(), signal.side, signal.symbol, signal.entry, signal.sl, signal.tp, signal.confidence,
            signal.strategy, "+".join(signal.triggers),
        )
        try:
            if executor:
                executor.on_signal(signal)
            else:
                images = list(signal.charts.values()) if observer.cfg["notify"].get("send_charts") else None
                notifier.send(signal.message(), images=images)
        except Exception:
            log.exception("Could not handle signal for %s", signal.symbol)


def main() -> None:
    parser = argparse.ArgumentParser(description="AI Trader")
    parser.add_argument("--once", action="store_true", help="run a single analysis cycle and exit (no orders)")
    parser.add_argument("--config", help="path to a config file (default: config.yaml)")
    args = parser.parse_args()

    setup_logging()
    cfg = load_config(args.config)
    bus = MessageBus(ROOT / "data" / "bus.sqlite3")
    source = make_source(cfg)
    observer = MarketObserver(source, bus, cfg, ROOT)
    analyst = PatternAnalyst(bus, cfg, reviewer=make_reviewer(cfg), ai_levels=make_ai_levels(cfg))
    notifier = make_notifier(cfg)
    mode = execution_mode(cfg, args.once)

    executor = None
    manager = None
    account_text = ""
    if mode != "off":
        broker = make_broker(cfg, source)
        account = broker.account()
        if not account.demo and not cfg["execution"]["allow_real_account"]:
            raise SystemExit(
                f"Refusing to start: MT5 account {account.login} is a REAL money account. "
                "Use a demo account, or set execution.allow_real_account: true once you are sure."
            )
        RiskManager(broker, bus, cfg)
        executor = TradeExecutor(broker, bus, notifier, cfg)
        manager = make_trade_manager(cfg, broker, bus, notifier)
        kind ="paper" if isinstance(broker, PaperBroker) else ("DEMO" if account.demo else "REAL")
        account_text = f" | {kind} account, balance {account.balance:,.2f} {account.currency}"
    log.info(
        "Started: source=%s symbols=%s notify=%s mode=%s ai_review=%s ai_levels=%s trade_manager=%s",
        cfg["data_source"], cfg["symbols"], cfg["notify"]["channel"], mode, cfg["ai_review"]["enabled"],
        cfg.get("ai_levels", {}).get("model") if cfg.get("ai_levels", {}).get("enabled") else False,
        ("AI + rule" if manager.advisor else "rule") if manager else False,
    )

    try:
        if args.once:
            run_cycle(observer, analyst, notifier, None)
            return
        notifier.send(
            f"🤖 AI Trader started - watching {', '.join(cfg['symbols'])}\n"
            f"Mode: {mode}{account_text}" + ("\nSend STATUS anytime, or STOP to pause trading." if executor else "")
        )
        every, delay = cfg["schedule"]["every_minutes"], cfg["schedule"]["delay_seconds"]
        poll = cfg["execution"]["poll_seconds"]
        next_run = datetime.now() + timedelta(seconds=seconds_until_next_run(datetime.now(), every, delay))
        log.info("First check at %s", next_run.strftime("%H:%M:%S"))
        while True:
            if datetime.now() >= next_run:
                try:
                    run_cycle(observer, analyst, notifier, executor, manager)
                except Exception:
                    log.exception("Cycle failed; will retry at the next candle")
                next_run = datetime.now() + timedelta(seconds=seconds_until_next_run(datetime.now(), every, delay))
            if executor:
                executor.tick()  # your replies, expired approvals, SL/TP hits, breakeven
                time.sleep(poll)
            else:
                time.sleep(max(0.0, (next_run - datetime.now()).total_seconds()))
    except KeyboardInterrupt:
        log.info("Stopped by user")
    finally:
        source.close()
        bus.close()
        if hasattr(notifier, "close"):
            notifier.close()  # WhatsApp: finish sending the queued messages


if __name__ == "__main__":
    main()
