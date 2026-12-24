# BTC paper bot

A paper-trading bot for Bitcoin. It follows the BTC Trend Pullback Checklist and trades two $100 virtual accounts on live Coinbase prices. **No real money and no exchange account.**

- **[A]** Checklist rule: +1.5% target, 0.75% stop
- **[B]** Wider rule: +2% target, 1% stop

GitHub runs it every 5 minutes. It sends every trade, plus a daily summary after 9 PM Toronto time, to Telegram.

## Setup

1. Add the repository secret `TELEGRAM_TOKEN` with the bot token from BotFather (Settings → Secrets and variables → Actions).
2. Send `/start` to the bot in Telegram.
3. Actions tab → BTC paper bot → Run workflow → mode `test-message`.

## Modes

- `run`: the normal 5-minute check
- `backtest`: replays the last 120 days and prints the results in the run log
- `test-message`: sends a Telegram test message

`state.json` holds the balances, the open trades and the trade history.
