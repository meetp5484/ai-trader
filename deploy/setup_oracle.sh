#!/usr/bin/env bash
# One-time setup of AI Trader on an Ubuntu cloud server (Oracle Cloud Always Free).
# Run from the project folder:  bash deploy/setup_oracle.sh
set -euo pipefail

DIR="$(cd "$(dirname "$0")/.." && pwd)"
USER_NAME="$(whoami)"
cd "$DIR"

echo "== 1/5 System packages (python, git, time zones)"
sudo apt-get update -y
sudo apt-get install -y python3 python3-venv python3-pip git tzdata

echo "== 2/5 Python environment in $DIR/.venv"
python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -r requirements.txt   # MetaTrader5 and pyautogui are skipped on Linux

echo "== 3/5 Folders"
mkdir -p logs data charts

echo "== 4/5 Checks"
if [ ! -f .env ]; then
  echo "!! .env is missing. Copy it from your PC (see deploy/ORACLE_SETUP.md step 5), then run this again."
  exit 1
fi
CHANNEL="$(grep -E '^  channel:' config.cloud.yaml | awk '{print $2}')"
case "$CHANNEL" in
  telegram)  KEYS="TELEGRAM_BOT_TOKEN TELEGRAM_CHAT_ID" ;;
  callmebot) KEYS="CALLMEBOT_APIKEY WHATSAPP_TO" ;;
  *)         KEYS="" ;;
esac
for key in TV_USERNAME TV_PASSWORD $KEYS; do
  if ! grep -Eq "^${key}=.+" .env; then
    echo "!! $key is empty in .env"
  fi
done
chmod 600 .env   # only you can read your passwords

echo "== 5/5 Service (starts at boot, restarts after a crash)"
sed -e "s|__USER__|$USER_NAME|g" -e "s|__DIR__|$DIR|g" deploy/ai-trader.service | sudo tee /etc/systemd/system/ai-trader.service >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable ai-trader >/dev/null

echo
echo "Done. Next:"
echo "  .venv/bin/python deploy/check_cloud.py           # prices from TradingView (sends nothing)"
echo "  .venv/bin/python deploy/check_cloud.py --send    # also one test message to your phone"
echo "  sudo systemctl start ai-trader                   # start the bot"
echo "  sudo systemctl status ai-trader                  # is it running?"
echo "  tail -f logs/trader.log                          # watch it (Ctrl+C to stop watching)"
