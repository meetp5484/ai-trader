"""Draws candlestick chart images (PNG) with EMAs, Bollinger Bands and recent high/low lines."""
import logging
from pathlib import Path

import matplotlib

matplotlib.use("Agg")  # draw to files, no window
logging.getLogger("matplotlib.font_manager").setLevel(logging.ERROR)  # harmless "semibold font" warnings
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.lines import Line2D  # noqa: E402
import mplfinance as mpf  # noqa: E402
import pandas as pd  # noqa: E402

from .indicators import bollinger, ema  # noqa: E402

BAND_COLOR = "#8e44ad"


def render_chart(
    df: pd.DataFrame,
    symbol: str,
    timeframe: str,
    path: str | Path,
    bars: int = 100,
    ema_fast: int = 20,
    ema_slow: int = 50,
    level_lookback: int = 20,
    bb_period: int = 20,
    bb_upper_std: float = 2.0,
    bb_lower_std: float = 2.0,
) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)

    # Indicators are calculated on all candles so the first visible values are accurate.
    fast = ema(df["close"], ema_fast).tail(bars)
    slow = ema(df["close"], ema_slow).tail(bars)
    middle, upper, lower = (band.tail(bars) for band in bollinger(df["close"], bb_period, bb_upper_std, bb_lower_std))
    view = df.tail(bars)
    recent = df.iloc[-level_lookback - 1:-1]

    fig, _ = mpf.plot(
        view,
        type="candle",
        style="yahoo",
        volume=True,
        addplot=[
            mpf.make_addplot(upper, color=BAND_COLOR, width=0.9,
                             fill_between=dict(y1=upper.values, y2=lower.values, alpha=0.07, color=BAND_COLOR)),
            mpf.make_addplot(lower, color=BAND_COLOR, width=0.9),
            mpf.make_addplot(middle, color=BAND_COLOR, width=0.7, linestyle="--"),
            mpf.make_addplot(fast, color="#1f77b4", width=1.0),
            mpf.make_addplot(slow, color="#ff7f0e", width=1.2),
        ],
        hlines=dict(hlines=[recent["high"].max(), recent["low"].min()], colors=["#888888"], linestyle="--", linewidths=0.8),
        title=f"{symbol} {timeframe}  |  last close {view['close'].iloc[-1]:.5g}  |  {view.index[-1]:%Y-%m-%d %H:%M}",
        ylabel="Price",
        figsize=(12, 6.5),
        returnfig=True,
    )
    fig.legend(
        handles=[
            Line2D([], [], color="#1f77b4", label=f"EMA {ema_fast}"),
            Line2D([], [], color="#ff7f0e", label=f"EMA {ema_slow}"),
            Line2D([], [], color=BAND_COLOR, label=f"Bollinger ({bb_period}, {bb_upper_std:g})" if bb_upper_std == bb_lower_std
                   else f"Bollinger ({bb_period}, +{bb_upper_std:g}/-{bb_lower_std:g})"),
            Line2D([], [], color="#888888", linestyle="--", label=f"{level_lookback}-candle high/low"),
        ],
        loc="upper left",
        fontsize=8,
    )
    fig.savefig(path, dpi=100, bbox_inches="tight")
    plt.close(fig)
    return path
