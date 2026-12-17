# AI Trader

Multi-agent trading assistant for MetaTrader 5. **Current stage: places DEMO orders after you approve them.**

```
Every 5 min (just after each candle closes)
  Agent 1  Market Observer  -> loads M5 / M15 / H1 candles, draws charts/<SYMBOL>/<TF>.png
  Agent 2  Pattern Analyst  -> asks Agent 1 for trend + candles, finds setups, sets entry / SL / TP
           (optional) Claude reviews the 3 charts and can veto weak signals
  Risk Manager              -> fixed rules + lot size (1% risk), blocks anything unsafe
  Agent 3  Trade Executor   -> sends you the signal (WhatsApp / Telegram / console) and waits for "YES 3 / NO 3",
                               places the MT5 order with SL + TP,
                               moves SL to breakeven at +1R, reports when TP / SL is hit
Every 5 sec: reads your replies (YES / NO / STATUS / STOP / START) and checks open trades
All messages between agents are logged in data/bus.sqlite3
```

## Project layout

| Path | What it is |
|---|---|
| `main.py` | Runs the agents on the 5-minute schedule |
| `backtest.py` | Tests the Agent 2 rules on past data (Phase 4) |
| `trader/backtest.py` | Replay engine, trade simulation, statistics |
| `config.yaml` | Symbols, timeframes, strategy numbers, notification channel |
| `rules.yaml` | Agent 2's rules: which patterns count, their points, trade or alert only |
| `.env` | Your secrets (copy from `.env.example`) |
| `trader/agents/observer.py` | Agent 1 - candles + chart images |
| `trader/agents/analyst.py` | Agent 2 - applies the rules, entry / stop-loss / target |
| `trader/rules.py` | Rule engine: loads and checks `rules.yaml`, list of available checks |
| `trader/agents/risk.py` | Risk Manager - lot size and safety rules |
| `trader/agents/executor.py` | Agent 3 - approvals, orders, breakeven, SL/TP reports |
| `trader/agents/manager.py` | Trade Manager - moves stops, extends targets on strong moves |
| `trader/extension.py` | Target extension checks (live and backtest) |
| `trader/broker.py` | MT5 orders (and a paper broker for demo data) |
| `trader/indicators.py` | EMA, RSI, ATR, engulfing, pin bar, breakout, strong candle |
| `trader/ai_review.py` | Optional Claude chart review |
| `trader/bus.py` | How agents talk to each other (and the log) |
| `trader/notify.py` | WhatsApp (WhatsApp Web), Telegram, console |
| `trader/data.py` | MT5 price feed + demo feed for testing |
| `scripts/` | Phase 1 connection checks |

## Phase 1 - Setup

### 1. Python environment (already done on this PC)

```powershell
cd C:\Users\meet.patel\Desktop\ai-trader
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
copy .env.example .env
```

### 2. Try it in demo mode (no accounts needed)

```powershell
.\.venv\Scripts\python.exe main.py --once
```

Charts appear in `charts\`, and any signal prints in the console.

### 3. MetaTrader 5 demo account

1. Install MetaTrader 5 from your broker's website (or metatrader5.com).
2. Open a **demo** account (File -> Open an Account).
3. In MT5: Tools -> Options -> Expert Advisors -> tick **Allow algorithmic trading**.
4. Put the login, password and server in `.env` (`MT5_LOGIN`, `MT5_PASSWORD`, `MT5_SERVER`).
5. Check the connection:
   ```powershell
   .\.venv\Scripts\python.exe scripts\check_mt5.py
   ```
   It should say `DEMO account`. If a symbol isn't found, your broker may use a suffix
   (e.g. `XAUUSDm`): use that exact name in `config.yaml`.
6. In `config.yaml`, set `data_source: mt5`.

The MT5 terminal must stay open and logged in while the bot runs.

### 4. WhatsApp notifications (WhatsApp Web, free)

The bot sends through WhatsApp Web in **your Chrome** (or Edge if Chrome isn't installed), where you are
already logged in. For each message it opens a new browser window on the chat with the text filled in,
waits `whatsapp_wait_seconds` (15) for it to load, presses Enter, then closes that window - only that one,
your other windows and tabs stay as they are (about 25 seconds per message). The bot keeps checking
prices meanwhile.

1. In Chrome open web.whatsapp.com and scan the QR code (stay logged in).
2. Put the number to send to in `.env` as `WHATSAPP_TO`, with + and country code (e.g. `+919876543210`).
3. In `config.yaml`, set `notify.channel: whatsapp`, then test:
   ```powershell
   .\.venv\Scripts\python.exe scripts\test_notify.py
   ```

Good to know:
- While a message is sending, its window comes to the front and gets the key presses. The PC must stay
  unlocked and awake; avoid clicking or typing at that moment. Keys are only pressed while that window is
  in front, so they never land in another program.
- If the text is left in the box without sending, raise `whatsapp_wait_seconds` (e.g. 25) - the chat
  took longer to load than that.
- **Replies are typed into the console window, not WhatsApp.** Every message is also printed in the
  console; type `YES 1`, `STATUS` etc. there. To reply from your phone, use Telegram (below).
- If the WhatsApp window isn't in front before Enter (e.g. you clicked elsewhere), the window is closed
  and the message retried, 3 times in all, then a warning
  goes in `logs\trader.log`. Once Enter has been pressed it is never retried, so you can't get doubles.
- Messages you send to your own number show up under "Message yourself" but don't make your phone
  ring. For a proper alert, link WhatsApp Web with a second number and set `WHATSAPP_TO` to your own.
- Text only; chart images stay in `charts\`.

**Telegram alternative (free, sends chart images too):** message @BotFather -> `/newbot` -> copy the
token into `TELEGRAM_BOT_TOKEN`. Send your bot any message, then open
`https://api.telegram.org/bot<TOKEN>/getUpdates` and copy `chat.id` into `TELEGRAM_CHAT_ID`.
Set `notify.channel: telegram`.

### 5. Optional: Claude chart review

Put `ANTHROPIC_API_KEY` in `.env` and set `ai_review.enabled: true`. Claude only sees charts when the
rules already found a signal (a few times a day), so the cost stays small. If the API is down, the
signal still goes out with "AI review unavailable".

## Running

```powershell
.\.venv\Scripts\python.exe main.py          # runs forever, checks at :00:05, :05:05, :10:05 ...
.\.venv\Scripts\python.exe main.py --once   # one check right now
.\.venv\Scripts\python.exe -m pytest -q     # tests
```

Logs: `logs\trader.log`. Every snapshot, signal, veto and error: `data\bus.sqlite3`.

### Run 24/7 in the cloud (free)

Your PC can be off: the bot runs on a free Oracle Cloud Linux server with **your same strategies** (rules.yaml),
prices from **TradingView** (`data_source: tradingview`) and messages through a **Telegram** bot
(`notify.channel: telegram`; or WhatsApp through CallMeBot, `callmebot`).
It is **signals only**; you place the trades yourself. `config.cloud.yaml` holds just those changes (`base: config.yaml`
brings in everything else):

```bash
python main.py --config config.cloud.yaml
```

Step by step: [deploy/ORACLE_SETUP.md](deploy/ORACLE_SETUP.md). TradingView data uses the unofficial `tvdatafeed`
library (against TradingView's terms), so use a spare TradingView account.

## How Agent 2 decides

**Switching strategies on and off:** every strategy in `rules.yaml` starts with `enabled: true` or
`enabled: false`. Change it and save: the running bot picks it up before the next candle check (within 5
minutes, no restart) and sends "📋 rules.yaml reloaded - strategies on: ...". If the file has a mistake, the
previous rules stay active and you get "⚠️ rules.yaml has a mistake ..." with the reason.

`rules.yaml` holds a list of **strategies**. Each one is checked on its own every 5 minutes and gives its
own signal ("Strategy: bollinger_m15" in the message, `strategy=` in the log). The Risk Manager
applies to all of them together (1 trade per pair, max open trades, daily loss limit); if two fire on the
same pair, the stronger one reaches it first and the other is blocked. Each strategy can have its own
`min_confidence`, `cooldown_minutes`, stop-loss / target settings (`levels`), and `action: alert` to only
send messages. Backtests report every strategy separately; `backtest.py --strategy NAME` tests one alone.
`confirm_candles: 1` on a strategy waits for the next candle to break the signal candle's low (SELL) / high
(BUY) before entering ("⏳ Waiting for confirmation", then "Order placed" or "⌛ not confirmed"); it is off in
both strategies because it lowered their win rate in the backtest.

`max_hold_minutes: 120` on a strategy is a **time stop**: if neither the stop-loss nor the target is hit within
that time, the trade is closed at market ("⏱ Time stop: closed at market"). The signal message says so too, for
trades you place by hand. The backtest uses it as well (other strategies keep `backtest.max_hold_hours`).

**Strategy `momentum_scalp`** (off until backtested) - M5 scalp on **high volume and momentum**, with the trend:
M15 EMA 50/200 picks the side and H1 must agree, M15 ADX 25+ pointing the trade's way, then a big M5 candle
(body 60%+ of the candle and 1 ATR+) on **1.5x the average tick volume**, close to the M5 EMA 20 (no chasing),
in London / New York hours. Stop behind the last 3 M5 candles (at least 1 ATR), target 1:1, time stop 2 hours.
Best on gold and silver: FundedNext's $5/lot commission eats small EURUSD stops. MT5 has no real traded volume
for CFDs; `volume_above_avg` uses tick volume (number of price changes), the usual stand-in.

**Strategy `bollinger_m15`** - trade with the trend after a pullback to the Bollinger band (20, 2), on **M15**
candles. M15 gives the entry, the stop-loss and the target; H1, H4 and M5 only build confidence in the trend.
The bands are set in `config.yaml` → `strategy.bollinger` (`period`, `upper_std` for the top band, `lower_std`
for the bottom band); the strategy and the chart images both use them, so the chart shows exactly the bands
the strategy trades. Wider bands (e.g. 2.5) = fewer, more stretched touches.

| Rule | Timeframe | Check | Points |
|---|---|---|---|
| Direction (trend flow) | H1 | EMA 50 vs EMA 200 picks the side (stays put through pullbacks) | 30 |
| `h4_flow` | H4 | the 4-hour trend flow agrees | +15 / -10 |
| `m5_flow` | M5 | the 5-minute trend flow has turned back the trade's way | +10 |
| `m15_band_touch` (required) | M15 | SELL: touched the upper band in the last 2 candles and closed back inside; BUY: the lower band | +15 |
| `m15_session` (required) | M15 | only 15:00-20:00 server time (UTC+3) = London / New York overlap | |
| `m15_no_squeeze` (required) | M15 | bands at least 2 ATR wide (skip squeezes) | |
| `m15_rsi_stretched` | M15 | RSI >= 55 for SELL / <= 45 for BUY (the pullback stretched it) | +10 |
| `m15_strong_candle` (trigger) | M15 | strong red (SELL) / green (BUY) candle: body >= 60% of the candle and >= 0.6 ATR, closing near its low/high | +20 |

Needs 90 points: so H4 must agree, plus M5 flow or a stretched RSI. Stop-loss just beyond the last 3 M15
candles (+0.3 ATR, at least 1 ATR), target 2 x the stop. A strategy picks its own candles with
`entry_timeframe:` in `rules.yaml`. Backtest on MT5 (XAUUSD + XAGUSD): 180 days 68 trades, 45.6% win,
+18.0R; last 30 days 14 trades, 57.1% win, +10.7R.

**How the filters were chosen:** on 180 days of MT5 history (XAUUSD + XAGUSD), candidate filters (ADX,
trading session, not chasing, volume, two triggers) were picked on the first 120 days only and then checked
on the last 60 days they were never fitted to. Only filters that improved both periods were kept: the
session for the Bollinger strategy, ADX for `trend_pullback`. Moving the Bollinger entries from M5 to M15
(142 trades, 39.4% win, +24.6R -> 68 trades, 45.6% win, +18.0R) and the 90-point threshold were chosen the
same way. Stacking many filters looked great on the fitted days and failed on the unseen ones, so it wasn't
used. Re-check this every few months.

**Strategy `trend_pullback`** (the original rules):

| Rule | Timeframe | Check | Points | Action |
|---|---|---|---|---|
| Direction | H1 | price > fast EMA > slow EMA and slow EMA rising = BUY only (mirror for SELL); otherwise no trade | 40 | |
| `m15_trend_side` | M15 | price on the trend side of the slow EMA | +15 / -10 | |
| `m15_rsi_room` | M15 | RSI below 70 for BUY / above 30 for SELL | +10 / -15 | |
| `m15_adx_trending` (required) | M15 | ADX >= 25 and +DI/-DI pointing the trade's way | | |
| `engulfing` (trigger) | M5 | engulfing candle | +20 | trade |
| `pin_bar` (trigger) | M5 | pin bar / rejection wick | +15 | trade |
| `breakout` (trigger) | M5 | close beyond the 20-candle high/low | +15 | trade |
| `strong_candle` (trigger) | M5 | share market rule: swallows the previous opposite candle, body > wick | +20 | **alert only** |

- A signal needs at least one trigger and `min_confidence` (60) points.
- `action: alert` triggers send you a "👀 Pattern alert" message but never place an order, and their
  points are never added to a tradeable signal - so an alert rule can't change which trades are taken.
- The same strategy, symbol, direction and action is not repeated within `cooldown_minutes`.
- Stop-loss goes behind the last `swing_lookback` candles' swing (plus 0.3 ATR), at least 1 ATR from entry.
- Target = stop distance x 2.

**Optional: a free local AI picks the stop-loss and target** (`ai_levels:` in `config.yaml`). With
`enabled: true`, every signal is sent to [Ollama](https://ollama.com) running on this PC (default model
`gemma3:4b`) with the recent H1/M15/M5 candles and the 3 chart images, and it answers with a stop-loss,
target and a one-line reason. The bot checks every answer - right side of the entry, stop 1-5 ATR away,
target 1:1.5 to 1:4 - and uses the formula above whenever the answer fails, Ollama isn't running, or it
takes longer than `timeout_seconds`. The message says which was used ("Levels: AI ..." / "Levels: formula
(...)"). The lot size still risks 1%. Backtests always use the formula (an AI call per candle would be far
too slow), so judge the AI on demo trades. Setup: install Ollama, run `ollama pull gemma3:4b`, keep Ollama
running (it starts with Windows), set `enabled: true`.

**Changing the rules:** edit `rules.yaml` (points, timeframes, `enabled: false`, `action: alert` /
`signal`, settings under `params`) and restart the bot. A mistake (unknown check, wrong timeframe...)
stops the bot at start-up with a message saying what to fix. The checks you can use are listed at the
top of `rules.yaml`. A new kind of pattern needs code: a function in `trader/indicators.py`, plus an
entry in `CHECKS` in `trader/rules.py`.

**Before trading a new rule:** keep it on `action: alert`, backtest it with `--trade-alerts` on MT5
history, and only switch to `action: signal` if its own line in "By entry trigger" holds up.

Strategy numbers (EMA periods, stop-loss, risk-reward, min_confidence) are in `config.yaml`.

## Phase 4 - Backtesting

The backtester replays past candles one M5 candle at a time through the **same Agent 2 code** that
runs live. It only lets the rules see candles that had already closed at each moment, so they can't
"see the future". Every signal becomes a simulated trade.

```powershell
.\.venv\Scripts\python.exe backtest.py                              # config symbols, backtest.days, data_source
.\.venv\Scripts\python.exe backtest.py --symbol XAUUSD --days 730   # one symbol, 2 years
.\.venv\Scripts\python.exe backtest.py --source demo --days 60      # try it without MT5 (fake prices!)
.\.venv\Scripts\python.exe backtest.py --trade-alerts               # also trade the alert-only rules
```

**Before testing on MT5 data:** in MT5 set Tools -> Options -> Charts -> **Max. bars in chart** to
Unlimited, then restart MT5. Otherwise MT5 only returns about 100,000 candles (around one year of M5),
and the backtester warns you that the data starts late. A year of one symbol takes about a minute.

**How trades are simulated**
- Entry at the close of the signal candle. A BUY pays the spread on entry; a SELL pays it on exit.
  MT5 history includes the broker's real spread for each candle; demo data uses `backtest.spread`.
- Exit when the stop-loss or target is hit. If both are touched in the same candle, it counts as a
  **loss** (worst case). If price gaps past a level, the exit is at the gap price.
- Trades still open after `max_hold_hours` are closed at market.
- With `one_trade_at_a_time`, new signals on a symbol are ignored while a trade on it is open.

**Reading the report** (results are in R: +1R = won the amount risked, -1R = lost it)

| Line | Meaning |
|---|---|
| Win rate vs break-even win rate | With 1:2 risk-reward you only need about 34% wins to break even |
| Actual risk-reward | Average win / average loss after spread and gaps |
| Expectancy | Average R per trade. Above 0 = the rules made money in this period |
| Profit factor | Total won / total lost. Under 1.0 loses; 1.3+ is worth a closer look |
| Longest losing run | Prepare for this many losses in a row; it will happen live too |
| Max drawdown | Worst peak-to-bottom drop, at `risk_per_trade` |
| By entry trigger / month | Shows which triggers work and whether results are steady over time |

Files in `reports\`: `*_summary.txt`, `*_trades.csv` (every trade, opens in Excel) and `*_equity.png`.

**Avoid fooling yourself:** if you tune settings until last year looks great, test the new
settings on a *different* period (e.g. tune on 2025, check on 2026) before trusting them.
Demo-data results are meaningless: the fake prices have built-in trends.

## Phase 5 - Risk Manager + Agent 3 (orders)

Set in `config.yaml` -> `execution.mode`:

| Mode | What happens on a signal |
|---|---|
| `off` | Alert only, like Phase 3 |
| `approval` (default) | You get the signal with lot size and risk, plus "Reply YES 3 / NO 3". Unanswered after 10 min = skipped |
| `auto` | Order is placed straight away and you are told. Only switch to this after weeks of approval mode |

**Your replies** (Telegram, or typed into the console window - also with WhatsApp, which can only send):

| Reply | Effect |
|---|---|
| `YES 3` / `NO 3` | Place / skip waiting trade #3 (`YES` alone works if only one is waiting) |
| `STATUS` | Balance, today's P/L, open trades, waiting signals |
| `STOP` | Kill switch: no new trades until `START`. Open trades keep their SL/TP |
| `START` | Resume |

**Risk Manager rules** (`risk:` in config) - checked when the signal arrives AND again right before the order:
- Lot size so that hitting the stop-loss loses `risk_per_trade_pct` (1%) of the balance, rounded *down*.
  If even the smallest lot would risk more, the trade is skipped.
- Max 2 open trades, 1 per symbol, 6 per day (these count only the bot's own trades).
- `one_trade_per_symbol: true` (off by default): no new trade on a pair while **any** trade runs on it,
  including ones you opened yourself in MT5.
- Daily loss limit: no new trades once today's closed + open P/L reaches -3%.
- Skip when the spread is more than 20% of the stop distance, or the stop is closer than the broker allows.
- Skip if price moved more than 0.3R from the signal price while waiting for your YES.
- **Refuses to run on a real-money account** unless you set `execution.allow_real_account: true`.

**After the order:** the stop-loss and target are attached to the order inside MT5, so they work
even if this program or your PC stops. Agent 3 also moves the stop to entry once the trade is +1R
(`breakeven_at_r`) and messages you when the target or stop-loss is hit. Orders are tagged with
`execution.magic`, so the bot never touches trades you place yourself, and after a restart it picks up
its own open trades again.

**Trade Manager (optional, `trade_manager.enabled: true`):** after every candle it looks at the bot's open
trades and tightens the stop-loss when
- a **big candle** closes (at least `big_candle_atr` x ATR tall), for or against the trade, or
- the trade is **near its target** (at least `near_target_pct` % of the way there).

With `use_ai: true` the local AI (the `ai_levels` model in Ollama) decides where the stop goes. If Ollama
isn't running or its answer fails the checks, a simple rule is used: near the target, lock
`lock_profit_pct` % of the open profit; after a big candle in your favour, put the stop just behind that
candle; after a big candle against you, leave it. A new stop only ever moves **closer** (never further
away) and stays at least `min_gap_atr` x ATR from the price. You get a message each time it moves
("🔒 ... stop-loss moved 110.0 → 92.0"), and a trade closed at a stop in profit is reported as
"Stop-loss hit in profit".

**Target extension (optional, `target_extension.enabled: true`):** once a trade is `trigger_pct` % of the
way to its target, the Trade Manager checks whether the move is still strong. All of these must pass:
- H1 and H4 trend flow (EMA 50/200) points the trade's way
- M15 ADX at least `min_adx`, with +DI/-DI in the trade's direction
- the last M15 candle closed toward the target
- no recent H1 high (BUY) / low (SELL) between the price and the new target
- not Friday after `friday_cutoff_hour` (server time)

If they pass, the target moves 1R further and the stop locks profit, in one change: 1:2 -> **1:3 with the
stop at +1R**, then 1:3 -> **1:4 with the stop at +2R** (`lock_rr: [1, 2]`, never beyond `max_rr`).
Example, BUY at 100 with the stop at 95 (1R = 5) and target 110: at 109 the target becomes 115 and the stop
105; at 114 the target becomes 120 and the stop 110. You get "🎯 Target extended ..." each time.
The backtester simulates the same thing (`backtest.py` uses the same flag), so you can compare first.

**First time on MT5:**
1. In MT5 click **Algo Trading** in the toolbar so it's green (otherwise orders are rejected).
2. Run the order test. It places the smallest BUY on your demo account with SL/TP, then closes it:
   ```powershell
   .\.venv\Scripts\python.exe scripts\test_order.py
   ```
3. Start the bot: `.\.venv\Scripts\python.exe main.py`. Keep MT5 open and logged in.

With `data_source: demo` the same flow runs on a **paper account** (pretend money, fake prices), so you
can practise the YES/NO replies without MT5. `main.py --once` never places orders.

## Roadmap

- [x] Phase 1 - setup, MT5 connection check, notification test
- [x] Phase 2 - Agent 1: candles + chart images every 5 minutes
- [x] Phase 3 - Agent 2: pattern rules + alerts (signals only)
- [x] Phase 4 - Backtester (`backtest.py`)
- [x] Phase 5 - Risk Manager + Agent 3: MT5 orders with SL/TP, WhatsApp approval first
- [ ] **Now: backtest on MT5 history, then run approval mode on the MT5 demo account**
- [ ] Phase 6 - 2-3 months on demo, compare with the backtest
- [ ] Phase 7 - small live account, only if demo results hold up

> No strategy guarantees profit. Keep this on a demo account until the backtest and demo results
> prove it works. Make sure your broker is legal in your country.
#   a i - t r a d e r  
 