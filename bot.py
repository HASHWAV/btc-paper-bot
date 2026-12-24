"""BTC trend-pullback PAPER bot.

Runs every 5 minutes on GitHub Actions. Reads live BTC-USD candles from
Coinbase's free public feed, follows the "BTC Trend Pullback Checklist",
and trades two $100 VIRTUAL accounts. No real money, no exchange account.

Rules (both accounts):
  Bias (1-hour):  up   = 5m close above the 1h EMA 50 and that EMA rising
                  down = 5m close below the 1h EMA 50 and that EMA falling
  Setup (5-min):  up:   previous candle closed above EMA 20, this candle's low
                        touches EMA 20 and it closes back above  -> buy next open
                  down: mirror image                             -> sell next open
  Exit:           take profit / stop loss set at entry, stop checked first,
                  close after 24 hours if neither is hit
  Safety:         one trade at a time per account, 2 losses in a Toronto day
                  = no new trades that day, fees counted on every trade

Usage:
  python bot.py run                # normal 5-minute check (used by the workflow)
  python bot.py backtest 120       # replay the last N days, print results
  python bot.py test-message       # send a Telegram test message
"""
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

TZ = ZoneInfo("America/Toronto")
API = "https://api.exchange.coinbase.com/products/BTC-USD/candles"
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json")
BAR = 300                 # 5 minutes
HOUR = 3600
TIME_CAP = 24 * 3600      # close after 24 hours
FEE_PCT = 0.10            # round-trip fee, percent of the trade
MAX_LOSSES_PER_DAY = 2
SUMMARY_HOUR = 21         # daily summary after 9 PM Toronto
START_BALANCE = 100.0

ACCOUNTS = {
    "A": {"name": "Checklist rule (+1.5% / -0.75%)", "tp": 1.5, "sl": 0.75},
    "B": {"name": "Wider rule (+2% / -1%)", "tp": 2.0, "sl": 1.0},
}


# ---------------------------------------------------------------- data
def http_json(url, tries=4):
    for k in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "btc-paper-bot"})
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read().decode())
        except Exception:
            if k == tries - 1:
                raise
            time.sleep(2 + 2 * k)


def candles(gran, start=None, end=None):
    """Coinbase returns [time, low, high, open, close, volume], newest first."""
    q = {"granularity": gran}
    if start is not None:
        q["start"] = datetime.fromtimestamp(start, timezone.utc).isoformat()
        q["end"] = datetime.fromtimestamp(end, timezone.utc).isoformat()
    rows = http_json(API + "?" + urllib.parse.urlencode(q))
    return [{"t": int(r[0]), "l": r[1], "h": r[2], "o": r[3], "c": r[4]} for r in rows]


def history(gran, seconds):
    """Paginated history, oldest first, de-duplicated."""
    out, end = {}, int(time.time())
    start_all = end - seconds
    while end > start_all:
        start = max(start_all, end - 300 * gran)
        for c in candles(gran, start, end):
            out[c["t"]] = c
        end = start
        time.sleep(0.15)
    return [out[k] for k in sorted(out)]


def closed_only(rows, gran, now):
    return [c for c in sorted(rows, key=lambda c: c["t"]) if c["t"] + gran <= now]


def ema_series(values, period):
    k = 2 / (period + 1)
    out = []
    for i, v in enumerate(values):
        out.append(v if i == 0 else v * k + out[-1] * (1 - k))
    return out


# ---------------------------------------------------------------- engine
class Engine:
    """Replays closed 5m candles one at a time. Same code for live and backtest."""

    def __init__(self, state):
        self.s = state
        self.events = []          # messages to send

    def hour_trend(self, h_closes, h_times, ema50, t_close):
        """EMA 50 of 1h closes known at time t_close (the 5m candle's close)."""
        # index of the last 1h candle that has closed by t_close
        lo, hi = 0, len(h_times) - 1
        idx = -1
        while lo <= hi:
            mid = (lo + hi) // 2
            if h_times[mid] + HOUR <= t_close:
                idx, lo = mid, mid + 1
            else:
                hi = mid - 1
        if idx < 51:
            return None, None
        return ema50[idx], ema50[idx - 1]

    def step(self, bars, i, e20, hourly):
        """Process 5m bar i (bars[i] has just closed)."""
        b = bars[i]
        day = datetime.fromtimestamp(b["t"], TZ).date().isoformat()
        for key, cfg in ACCOUNTS.items():
            a = self.s["accounts"][key]
            if a.get("loss_day") != day:
                a["loss_day"], a["losses_today"] = day, 0
            # 1) enter a pending signal at this bar's open
            if a.get("pending"):
                p = a.pop("pending")
                e = b["o"]
                d = p["dir"]
                a["pos"] = {
                    "dir": d, "entry": e, "t": b["t"],
                    "tp": e * (1 + d * cfg["tp"] / 100),
                    "sl": e * (1 - d * cfg["sl"] / 100),
                }
                self.events.append(("entry", key, dict(a["pos"])))
            # 2) manage an open position on this bar (stop checked first)
            pos = a.get("pos")
            if pos:
                d = pos["dir"]
                hit_sl = b["l"] <= pos["sl"] if d > 0 else b["h"] >= pos["sl"]
                hit_tp = b["h"] >= pos["tp"] if d > 0 else b["l"] <= pos["tp"]
                exit_px, why = None, None
                if hit_sl:
                    exit_px, why = pos["sl"], "Stop loss"
                elif hit_tp:
                    exit_px, why = pos["tp"], "Take profit"
                elif b["t"] + BAR - pos["t"] >= TIME_CAP:
                    exit_px, why = b["c"], "24h time limit"
                if exit_px is not None:
                    pct = d * (exit_px - pos["entry"]) / pos["entry"] * 100 - FEE_PCT
                    pnl = a["balance"] * pct / 100
                    a["balance"] = round(a["balance"] + pnl, 4)
                    trade = {"dir": d, "entry": round(pos["entry"], 2), "exit": round(exit_px, 2),
                             "t_in": pos["t"], "t_out": b["t"] + BAR, "pct": round(pct, 3),
                             "pnl": round(pnl, 4), "why": why, "balance": a["balance"]}
                    a["trades"].append(trade)
                    a["pos"] = None
                    if pnl < 0:
                        a["losses_today"] += 1
                    self.events.append(("exit", key, trade))
                continue  # one trade at a time: no new signal on a bar we were in a trade
            # 3) look for a new signal on this closed bar
            if a["losses_today"] >= MAX_LOSSES_PER_DAY or i < 1:
                continue
            h_now, h_prev = self.hour_trend(*hourly, b["t"] + BAR)
            if h_now is None:
                continue
            c, pc = b["c"], bars[i - 1]["c"]
            up = c > h_now and h_now > h_prev
            down = c < h_now and h_now < h_prev
            if up and b["l"] <= e20[i] and c > e20[i] and pc > e20[i - 1]:
                a["pending"] = {"dir": 1, "t": b["t"]}
            elif down and b["h"] >= e20[i] and c < e20[i] and pc < e20[i - 1]:
                a["pending"] = {"dir": -1, "t": b["t"]}


def new_state():
    return {
        "started": None, "last_bar": None, "chat_id": None, "last_summary": None,
        "accounts": {k: {"balance": START_BALANCE, "trades": [], "pos": None,
                         "losses_today": 0, "loss_day": None} for k in ACCOUNTS},
    }


def prep(bars5, bars1h):
    e20 = ema_series([b["c"] for b in bars5], 20)
    h_times = [h["t"] for h in bars1h]
    ema50 = ema_series([h["c"] for h in bars1h], 50)
    return e20, (None, h_times, ema50)


# ---------------------------------------------------------------- telegram
def tg(state, text):
    token = os.environ.get("TELEGRAM_TOKEN")
    if not token:
        print("[telegram off]", text)
        return
    base = f"https://api.telegram.org/bot{token}/"
    chat = os.environ.get("TELEGRAM_CHAT_ID") or state.get("chat_id")
    if not chat:
        try:
            upd = http_json(base + "getUpdates")
            msgs = [u.get("message") or u.get("my_chat_member") for u in upd.get("result", [])]
            chats = [m["chat"]["id"] for m in msgs if m and "chat" in m]
            if chats:
                chat = state["chat_id"] = chats[-1]
        except Exception as e:
            print("getUpdates failed:", e)
    if not chat:
        print("No chat id yet: send /start to the bot in Telegram.")
        print("[message]", text)
        return
    data = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
    try:
        urllib.request.urlopen(base + "sendMessage", data=data, timeout=20).read()
    except Exception as e:
        print("sendMessage failed:", e)


def fmt_time(t):
    return datetime.fromtimestamp(t, TZ).strftime("%b %d %I:%M %p").replace(" 0", " ")


def event_text(kind, key, x):
    side = "BUY" if x["dir"] > 0 else "SELL"
    if kind == "entry":
        return (f"{'🟢' if x['dir'] > 0 else '🔴'} [{key}] {side} BTC at {x['entry']:,.0f}\n"
                f"Stop {x['sl']:,.0f} · Target {x['tp']:,.0f}\n"
                f"{ACCOUNTS[key]['name']} · paper only")
    mark = "✅" if x["pnl"] >= 0 else "❌"
    return (f"{mark} [{key}] {x['why']}: {side} {x['entry']:,.0f} → {x['exit']:,.0f}\n"
            f"{x['pct']:+.2f}% after fees = {x['pnl']:+.2f} · balance ${x['balance']:.2f}")


def summary_text(state, price, since_price):
    lines = [f"📒 BTC paper bot · {datetime.now(TZ):%b %d}"]
    for k, cfg in ACCOUNTS.items():
        a = state["accounts"][k]
        tr = a["trades"]
        wins = sum(1 for t in tr if t["pnl"] > 0)
        wr = f"{100 * wins / len(tr):.0f}%" if tr else "-"
        today = datetime.now(TZ).date()
        n_today = sum(1 for t in tr if datetime.fromtimestamp(t["t_out"], TZ).date() == today)
        open_txt = ""
        if a.get("pos"):
            p = a["pos"]
            open_txt = f" · open {'BUY' if p['dir'] > 0 else 'SELL'} {p['entry']:,.0f}"
        lines.append(f"[{k}] ${a['balance']:.2f} · {len(tr)} trades ({n_today} today) · win {wr}{open_txt}")
    if since_price:
        lines.append(f"Just holding BTC since start: {(price / since_price - 1) * 100:+.1f}%")
    lines.append("Paper only. No real money.")
    return "\n".join(lines)


# ---------------------------------------------------------------- modes
def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE) as f:
            s = json.load(f)
        if s.get("accounts"):
            return s
    return new_state()


def save_state(s):
    for a in s["accounts"].values():
        a["trades"] = a["trades"][-500:]
    with open(STATE_FILE, "w") as f:
        json.dump(s, f, indent=1)


def run():
    s = load_state()
    now = int(time.time())
    bars5 = closed_only(candles(BAR), BAR, now)
    bars1h = closed_only(candles(HOUR), HOUR, now)
    if len(bars5) < 50 or len(bars1h) < 60:
        print("Not enough data from Coinbase this run.")
        return
    e20, hourly = prep(bars5, bars1h)
    eng = Engine(s)
    if s["last_bar"] is None:
        # first ever run: start fresh from the latest closed bar
        s["last_bar"] = bars5[-1]["t"]
        s["started"] = now
        s["start_price"] = bars5[-1]["c"]
        tg(s, "🤖 BTC paper bot is live.\nTwo $100 virtual accounts:\n"
              f"[A] {ACCOUNTS['A']['name']}\n[B] {ACCOUNTS['B']['name']}\n"
              "I'll message you on every trade and once a day after 9 PM. Paper only.")
    else:
        new = [i for i, b in enumerate(bars5) if b["t"] > s["last_bar"]]
        for i in new:
            eng.step(bars5, i, e20, hourly)
        if new:
            s["last_bar"] = bars5[new[-1]]["t"]
        print(f"Processed {len(new)} new 5m candles, last close {bars5[-1]['c']:,.2f}")
    for kind, key, x in eng.events:
        tg(s, event_text(kind, key, x))
    local = datetime.now(TZ)
    if local.hour >= SUMMARY_HOUR and s.get("last_summary") != local.date().isoformat():
        tg(s, summary_text(s, bars5[-1]["c"], s.get("start_price")))
        s["last_summary"] = local.date().isoformat()
    save_state(s)


def backtest(days):
    print(f"Downloading {days} days of BTC candles...")
    bars5 = history(BAR, days * 86400)
    bars1h = history(HOUR, (days + 5) * 86400)
    e20, hourly = prep(bars5, bars1h)
    s = new_state()
    eng = Engine(s)
    for i in range(1, len(bars5)):
        eng.step(bars5, i, e20, hourly)
    half = bars5[len(bars5) // 2]["t"]
    print(f"Bars: {len(bars5)}  from {fmt_time(bars5[0]['t'])} to {fmt_time(bars5[-1]['t'])}")
    print(f"BTC: {bars5[0]['c']:,.0f} -> {bars5[-1]['c']:,.0f} "
          f"({(bars5[-1]['c'] / bars5[0]['c'] - 1) * 100:+.1f}%)")
    for k, cfg in ACCOUNTS.items():
        tr = s["accounts"][k]["trades"]
        for label, part in (("all", tr), ("1st half", [t for t in tr if t["t_in"] < half]),
                            ("2nd half", [t for t in tr if t["t_in"] >= half])):
            if not part:
                print(f"[{k}] {label}: no trades")
                continue
            w = sum(1 for t in part if t["pct"] > 0)
            print(f"[{k}] {label}: {len(part)} trades, win {100 * w / len(part):.0f}%, "
                  f"sum {sum(t['pct'] for t in part):+.1f}% after fees")
        print(f"[{k}] {cfg['name']}: $100 -> ${s['accounts'][k]['balance']:.2f}")


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "run"
    if mode == "run":
        run()
    elif mode == "backtest":
        backtest(int(sys.argv[2]) if len(sys.argv) > 2 else 120)
    elif mode == "test-message":
        st = load_state()
        tg(st, "✅ Test message from your BTC paper bot.")
        save_state(st)
    else:
        print(__doc__)
