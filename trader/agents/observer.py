"""Agent 1 - Market Observer.

Every cycle it loads the latest closed candles for each symbol and timeframe,
draws a chart image for each, and announces a "snapshot" on the bus.
Other agents can ask it for candles, trend or chart paths.
"""
import logging
import shutil
from pathlib import Path

import pandas as pd

from ..bus import MessageBus
from ..charts import render_chart
from ..indicators import trend

log = logging.getLogger("observer")


class MarketObserver:
    name = "observer"

    def __init__(self, source, bus: MessageBus, cfg: dict, root: Path):
        self.source = source
        self.bus = bus
        self.cfg = cfg
        self.chart_dir = root / cfg["charts"]["dir"]
        self.frames: dict[tuple[str, str], pd.DataFrame] = {}
        self.charts: dict[str, dict[str, str]] = {}
        bus.register(self)

    def run(self) -> dict[str, dict]:
        """Refresh candles and charts for every symbol. Returns {symbol: snapshot}."""
        snapshots = {}
        for symbol in self.cfg["symbols"]:
            try:
                snapshots[symbol] = self._observe(symbol)
            except Exception as e:  # one broken symbol shouldn't stop the others
                log.exception("Failed to observe %s", symbol)
                self.bus.publish(self.name, "error", {"symbol": symbol, "error": str(e)})
        return snapshots

    def _observe(self, symbol: str) -> dict:
        strategy = self.cfg["strategy"]
        charts_cfg = self.cfg["charts"]
        bands = strategy.get("bollinger") or {}
        snapshot = {"symbol": symbol, "timeframes": {}}
        self.charts[symbol] = {}
        for tf in self.cfg["timeframes"]:
            df = self.source.candles(symbol, tf, self.cfg["candles"])
            self.frames[(symbol, tf)] = df
            path = render_chart(
                df,
                symbol,
                tf,
                self.chart_dir / symbol / f"{tf}.png",
                bars=charts_cfg["bars"],
                ema_fast=strategy["ema_fast"],
                ema_slow=strategy["ema_slow"],
                level_lookback=strategy["breakout_lookback"],
                bb_period=bands.get("period", 20),
                bb_upper_std=bands.get("upper_std", 2.0),
                bb_lower_std=bands.get("lower_std", 2.0),
            )
            if charts_cfg.get("keep_history"):
                stamp = df.index[-1].strftime("%Y%m%d_%H%M")
                archive = self.chart_dir / "history" / symbol / f"{stamp}_{tf}.png"
                archive.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, archive)
            self.charts[symbol][tf] = str(path)
            snapshot["timeframes"][tf] = {
                "last_candle": df.index[-1].isoformat(),
                "close": float(df["close"].iloc[-1]),
                "trend": trend(df, strategy["ema_fast"], strategy["ema_slow"]),
                "chart": str(path),
            }
        self.bus.publish(self.name, "snapshot", snapshot)
        log.info(
            "%s  %s",
            symbol,
            "  ".join(f"{tf}:{v['trend']}" for tf, v in snapshot["timeframes"].items()),
        )
        return snapshot

    def answer(self, question: str, symbol: str, timeframe: str | None = None):
        if question == "candles":
            return self.frames[(symbol, timeframe)]
        if question == "trend":
            s = self.cfg["strategy"]
            return trend(self.frames[(symbol, timeframe)], s["ema_fast"], s["ema_slow"])
        if question == "charts":
            return dict(self.charts.get(symbol, {}))
        raise ValueError(f"Observer can't answer {question!r}")
