"""
Gold Evening Breakout bot
Runs every weekday evening. Works out tonight's two pending orders for Gold (XAU/USD)
and sends them to your phone on Telegram.

Rules (tested on 2023-2026 data):
  - Day range  = gold's high and low from 23:00 last night to 21:00 tonight (UK time)
  - ATR        = average daily high-low range over the last 14 weekdays (not counting today)
  - BUY STOP   at the day high.  Stop loss = 1 x ATR below entry. Take profit = 2 x ATR above.
  - SELL STOP  at the day low.   Stop loss = 1 x ATR above entry. Take profit = 2 x ATR below.
  - Leave both orders on. At 21:00 next weekday: close anything open, cancel unfilled, place new ones.
  - NO-TREND FILTER: if gold is within 1 ATR of its 50-day average (no clear trend), skip the night.
    In the 2023-2026 tests this cut the worst losing run from -9R to about -6R and raised total profit.
"""
import os, sys
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import requests

UK = ZoneInfo("Europe/London")

# ---- Settings (secrets come from GitHub, never written in this file) ----
TELEGRAM_TOKEN   = os.environ["TELEGRAM_TOKEN"]
TELEGRAM_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]
TWELVEDATA_KEY   = os.environ["TWELVEDATA_KEY"]
ACCOUNT_GBP      = float(os.environ.get("ACCOUNT_GBP", "250"))   # your T212 CFD account size
RISK_PCT         = float(os.environ.get("RISK_PCT", "1"))        # % of account risked per order
MIN_POSITION_GBP = 100                                            # T212 minimum position value
STOP_ATR, TARGET_R, ATR_DAYS = 1.0, 2.0, 14
SMA_DAYS, MIN_TREND_ATR = 50, 1.0   # skip nights when |price - 50-day avg| < 1 ATR


def send(text):
    r = requests.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
                      data={"chat_id": TELEGRAM_CHAT_ID, "text": text}, timeout=30)
    print("Telegram:", r.status_code, r.text[:200])


def get_hourly_bars():
    """Last ~600 hourly gold candles, timestamps in UK time."""
    r = requests.get("https://api.twelvedata.com/time_series", timeout=30, params={
        "symbol": "XAU/USD", "interval": "1h", "outputsize": 600,
        "timezone": "Europe/London", "apikey": TWELVEDATA_KEY})
    data = r.json()
    if data.get("status") != "ok":
        raise RuntimeError(f"Twelve Data error: {data}")
    bars = []
    for v in data["values"]:
        t = datetime.strptime(v["datetime"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=UK)
        bars.append((t, float(v["high"]), float(v["low"]), float(v["close"])))
    return sorted(bars)


def get_daily_closes(today):
    """Closing prices of the last completed weekdays (for the 50-day average)."""
    r = requests.get("https://api.twelvedata.com/time_series", timeout=30, params={
        "symbol": "XAU/USD", "interval": "1day", "outputsize": 90,
        "timezone": "Europe/London", "apikey": TWELVEDATA_KEY})
    data = r.json()
    if data.get("status") != "ok":
        raise RuntimeError(f"Twelve Data daily error: {data}")
    closes = {}
    for v in data["values"]:
        d = datetime.strptime(v["datetime"][:10], "%Y-%m-%d").date()
        if d < today and d.weekday() < 5:        # completed weekdays only (skips Sunday stubs and today)
            closes[d] = float(v["close"])
    return [closes[d] for d in sorted(closes)]


def compute_levels(bars, now):
    today = now.date()
    # 1) Today's range: 23:00 last night up to 21:00 tonight (bar start times)
    start = datetime.combine(today - timedelta(days=1), datetime.min.time(), UK).replace(hour=23)
    end = datetime.combine(today, datetime.min.time(), UK).replace(hour=21)
    todays = [b for b in bars if start <= b[0] < end]
    if len(todays) < 10:
        raise RuntimeError(f"Only {len(todays)} hourly candles for today - market closed or data missing")
    hi = max(b[1] for b in todays); lo = min(b[2] for b in todays); last = todays[-1][3]
    # 2) ATR: mean (high-low) of the last 14 completed weekdays, each day = 00:00-24:00 UK
    days = {}
    for t, h, l, c in bars:
        d = t.date()
        if d < today and d.weekday() < 5:
            dh, dl = days.get(d, (h, l)); days[d] = (max(dh, h), min(dl, l))
    ordered = sorted(days)
    if len(ordered) < ATR_DAYS:
        raise RuntimeError("Not enough history for ATR")
    atr = sum(days[d][0] - days[d][1] for d in ordered[-ATR_DAYS:]) / ATR_DAYS
    return hi, lo, last, atr


def position_size(atr, price):
    stop_pct = STOP_ATR * atr / price                 # how far the stop is, as a % move
    risk_gbp = ACCOUNT_GBP * RISK_PCT / 100
    pos = risk_gbp / stop_pct
    pos = max(pos, MIN_POSITION_GBP)
    return round(pos), round(pos * stop_pct, 2)        # position value, £ lost if stopped


def main():
    now = datetime.now(UK)
    force = "--force" in sys.argv
    # GitHub's timer runs in UTC, so it fires twice; only the run in the UK 21:xx hour continues.
    if not force and (now.weekday() >= 5 or now.hour != 21):
        print("Not 21:xx UK on a weekday - exiting.", now); return
    try:
        bars = get_hourly_bars()
        hi, lo, last, atr = compute_levels(bars, now)
    except Exception as e:
        send(f"⚠️ Gold bot error tonight - no orders. ({e})"); raise
    # 50-day trend check (if it can't be done, still send orders but say so)
    trend, trend_note = None, ""
    try:
        closes = get_daily_closes(now.date())
        print("daily closes received:", len(closes))
        if len(closes) >= SMA_DAYS:
            sma = sum(closes[-SMA_DAYS:]) / SMA_DAYS
            trend = (last - sma) / atr
        else:
            trend_note = f"⚠️ Trend check unavailable (only {len(closes)} days of data) - orders sent anyway"
    except Exception as e:
        trend_note = f"⚠️ Trend check unavailable ({e}) - orders sent anyway"
    if trend is not None and abs(trend) < MIN_TREND_ATR:
        msg = (f"⏸ GOLD - NO TRADE tonight ({now:%a %d %b})\n"
               f"Close any open gold trade + cancel old orders, but place nothing new.\n\n"
               f"Reason: no clear trend. Gold {last:.2f} is only {abs(trend):.2f} ATR from its "
               f"50-day average {sma:.2f} (needs 1.00+). These nights lost money in the tests.")
        print(msg); send(msg); return
    sd = STOP_ATR * atr
    pos, risk = position_size(atr, last)
    msg = (
        f"🟡 GOLD orders for {now:%a %d %b}\n"
        f"(close any open gold trade + cancel old orders first)\n\n"
        f"🟢 BUY STOP  @ {hi:.2f}\n"
        f"   Stop loss   {hi - sd:.2f}\n"
        f"   Take profit {hi + TARGET_R * sd:.2f}\n\n"
        f"🔴 SELL STOP @ {lo:.2f}\n"
        f"   Stop loss   {lo + sd:.2f}\n"
        f"   Take profit {lo - TARGET_R * sd:.2f}\n\n"
        f"Size: £{pos} position on EACH order (risk ≈ £{risk} each)\n"
        f"Gold now ≈ {last:.2f} | ATR ${atr:.1f}\n"
        + (f"Trend: {'UP' if trend > 0 else 'DOWN'} {abs(trend):.1f} ATR from 50-day avg - OK to trade"
           if trend is not None else trend_note)
    )
    print(msg); send(msg)


if __name__ == "__main__":
    main()
