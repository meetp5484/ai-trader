# Run AI Trader 24/7 for free on Oracle Cloud

Your PC can be off. The bot runs on a free Linux server in Oracle's cloud:

```
Oracle Cloud Always Free (Ubuntu, 24/7)
  └─ python main.py --config config.cloud.yaml
       ├─ your strategies from rules.yaml (same as on your PC)
       ├─ prices: TradingView (tvdatafeed), e.g. OANDA:XAUUSD
       └─ messages: Telegram bot (free; or WhatsApp via CallMeBot)
You place the trades yourself (FundedNext: manual trading only).
```

**What's different from your PC:**
- **Signals only.** There's no MT5 on the server, so the bot can't place orders. It forces `execution.mode: off` even if you change it.
- **Messages go to Telegram** (with chart images). There are no YES/NO approvals or STATUS replies in signals-only mode.
- **Prices come from TradingView's OANDA feed**, not your broker. Gold can differ by a few cents, so check the entry in your MT5 before placing.

**Risks you accepted:**
- `tvdatafeed` is unofficial and against TradingView's terms. **Use a spare TradingView account**, not your main one.
- It can stop working when TradingView changes its site. If prices stop, the log shows "No ... candles ... from TradingView".

---

## 1. Create your Telegram bot (5 minutes, on your phone)
1. In Telegram, search **@BotFather** (blue tick) → send `/newbot` → choose a name (e.g. `My AI Trader`) and a username ending in `bot` (e.g. `meet_ai_trader_bot`).
2. BotFather replies with a **token** like `123456789:AAH...`. Keep it secret: anyone with it can control the bot.
3. Open your new bot (tap the link BotFather gives) and press **Start** / send `hi`.
4. In a browser open `https://api.telegram.org/bot<YOUR_TOKEN>/getUpdates` (put your token in place of `<YOUR_TOKEN>`).
   Find `"chat":{"id":123456789` - that number is your **chat id**. Keep both for step 5.
   - Shows `"result":[]`? Send the bot another message and reload the page.

WhatsApp instead? Set `notify.channel: callmebot` in `config.cloud.yaml` and put `CALLMEBOT_APIKEY` in `.env`
(key from <https://www.callmebot.com/blog/free-api-whatsapp-messages/>, when they have free slots).

## 2. Spare TradingView account
1. Sign up at tradingview.com with a different email, using **email + password**, not Google login (the library needs a password).
2. Keep the username and password for step 5.

## 3. Oracle Cloud account and server
1. Go to <https://www.oracle.com/cloud/free/> → **Start for free**.
   - The card is only for identity; Always Free resources are not charged.
   - Pick a **home region** close to you (e.g. India West (Mumbai) or India South (Hyderabad)). It can't be changed later.
2. Console → **Compute → Instances → Create instance**:
   - **Image:** Canonical **Ubuntu 22.04 or 24.04**
   - **Shape:** Ampere → **VM.Standard.A1.Flex**, **2 OCPU, 12 GB** (Always Free eligible)
     - "Out of capacity"? Try another availability domain, or try again later.
   - **SSH keys:** "Generate a key pair for me" → **download the private key** (e.g. `ssh-key.key`) and keep it safe.
   - **Create.** Wait until it's **Running** and note the **Public IP address**.
3. **Stop Oracle from reclaiming your server.** Oracle may take back Always Free servers that stay almost idle for 7 days, and this bot uses very little CPU. Upgrade the account to **Pay As You Go** (Billing → Upgrade). You still pay **nothing** while you stay within the Always Free limits, and idle servers are no longer reclaimed.
   - Optional: set a budget alert (Billing → Budgets, e.g. $1) so you'd get an email if anything ever cost money.

## 4. Connect to the server (from your PC, PowerShell)
```powershell
ssh -i C:\path\to\ssh-key.key ubuntu@YOUR_PUBLIC_IP
```
If Windows complains the key file is "too open":
```powershell
icacls C:\path\to\ssh-key.key /inheritance:r /grant:r "$($env:USERNAME):R"
```

## 5. Put the bot on the server
On the server:
```bash
git clone -b meet https://github.com/meetp5484/ai-trader.git
cd ai-trader
```
A private repo asks for your GitHub username and a **Personal Access Token** as the password.

**Copy `.env` by hand. Never put it on GitHub.** From your PC (PowerShell):
```powershell
scp -i C:\path\to\ssh-key.key C:\Users\meetp\Desktop\ai-trader\.env ubuntu@YOUR_PUBLIC_IP:~/ai-trader/.env
```
Then on the server open it (`nano .env`) and fill in:
```
TV_USERNAME=your spare TradingView username
TV_PASSWORD=its password
TELEGRAM_BOT_TOKEN=the token from step 1
TELEGRAM_CHAT_ID=the chat id from step 1
```
Save with Ctrl+O, Enter, Ctrl+X. The MT5 lines can stay; they're not used on the server.

## 6. Install
```bash
bash deploy/setup_oracle.sh
```
This installs Python and the packages, then sets up the `ai-trader` service, which starts at boot and restarts after a crash.

## 7. Check prices and Telegram
```bash
.venv/bin/python deploy/check_cloud.py          # prices only
.venv/bin/python deploy/check_cloud.py --send   # + one Telegram test message
```
Compare the printed candle times and prices with your MT5 chart (same symbol and timeframe).
- **Times off by whole hours:** set `tradingview.server_timezone` in `config.yaml` (e.g. `UTC`, or `Etc/GMT-3` for a fixed UTC+3).
- **A symbol fails:** fix its TradingView name under `tradingview.symbols` (search the symbol on tradingview.com; the name is `EXCHANGE:SYMBOL`).

## 8. Start
```bash
sudo systemctl start ai-trader
```
You get "🤖 AI Trader started" in Telegram. Then signals arrive as they happen.

## Daily commands
| What | Command |
|---|---|
| Is it running? | `sudo systemctl status ai-trader` |
| Watch the log | `tail -f logs/trader.log` (Ctrl+C stops watching, not the bot) |
| Stop / start / restart | `sudo systemctl stop ai-trader` / `start` / `restart` |
| Update after you push changes to GitHub | `git pull && sudo systemctl restart ai-trader` |
| Change strategies | Edit `rules.yaml` and push from your PC, then `git pull` on the server. The bot reloads rules.yaml by itself; restart after code or config changes |

## Important
- **Run only one copy.** If the bot also runs on your PC, you get every signal twice.
- **Requests to TradingView are kept low:** each timeframe is fetched only when a new candle has closed (about 400 small requests a day per symbol, mostly M5), and only every 30 minutes while the market is closed.
- **Backtests** still work best on your PC with MT5, which has years of data and real spreads. TradingView gives at most 5,000 candles per timeframe.
