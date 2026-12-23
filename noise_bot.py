#!/usr/bin/env python3
"""
Noise-Boundary Momentum Paper Bot (replaces Gap and Go in the 2nd paper account)
================================================================================
Based on Zarattini, Aziz & Barbon (2024). Tested Dec 22 2026 on QQQ 2020-26 at 1 MNQ size
after futures costs: +$28k, worst drawdown $2.9k, profitable 7/7 years, holdout 2025-26 +$10.2k.

THE RULES (QQQ, checked once an hour at 10:00, 11:00 ... 15:00 ET = 9:00 ... 2:00 CT):
  1. Noise = average |price / day's open - 1| at this time of day over the last 14 days.
  2. Upper band = max(today's open, yesterday's close) x (1 + noise)
     Lower band = min(today's open, yesterday's close) x (1 - noise)
  3. Holding LONG and price < max(upper band, VWAP)  -> exit.
     Holding SHORT and price > min(lower band, VWAP) -> exit.
  4. Flat (incl. just exited): price > upper band -> go LONG; price < lower band -> go SHORT.
  5. Flat by 15:55 ET. Skips early-close days.
Size: 82 shares of QQQ = the same $ per $1 move as 1 MNQ, so P&L reads as "1 MNQ".

Each run handles ONE hourly check (started by cron-job.org at :00:30), or --flatten at 15:55.
Optional phone alerts: set NTFY_TOPIC (install the free ntfy app, subscribe to that topic).

  python3 noise_bot.py --dry-run        # show this hour's decision, place nothing
  python3 noise_bot.py --dry-run --now  # use the latest minute (testing any time)
  python3 noise_bot.py                  # trade (paper)
  python3 noise_bot.py --flatten        # close everything (3:55 PM ET run)
"""
import argparse, os, json, urllib.request
from datetime import datetime, time, timedelta
import pandas as pd
from zoneinfo import ZoneInfo
import orb_bot as ob
CT = ZoneInfo("America/Chicago")

ob.LOG_FILE = "noise_live_log.csv"
SYMBOL = "QQQ"
SHARES = 82
LOOK = 14
CHECK_HOURS = [10, 11, 12, 13, 14, 15]      # ET
MNQ_PER_QQQ = 41.0                          # rough NQ/QQQ ratio, only for the alert text


def bands(open_today, prev_close, noise):
    return max(open_today, prev_close) * (1 + noise), min(open_today, prev_close) * (1 - noise)


def decide(pos, price, vwap, ub, lb):
    """Pure rule. pos: +1 long, -1 short, 0 flat. Returns list of actions in order."""
    acts = []
    if pos == 1 and price < max(ub, vwap):
        acts.append("exit_long"); pos = 0
    elif pos == -1 and price > min(lb, vwap):
        acts.append("exit_short"); pos = 0
    if pos == 0:
        if price > ub: acts.append("go_long")
        elif price < lb: acts.append("go_short")
    if acts in (["exit_long", "go_long"], ["exit_short", "go_short"]):
        return []          # backtest exits and re-enters at the same price - just hold (saves costs)
    return acts


def notify(msg):
    topic = os.environ.get("NTFY_TOPIC")
    if not topic:
        return
    try:
        req = urllib.request.Request(f"https://ntfy.sh/{topic}", data=msg.encode(), method="POST",
                                     headers={"Title": "Noise bot", "Priority": "high" if ("GO" in msg or "EXIT" in msg) else "default"})
        urllib.request.urlopen(req, timeout=10)
    except Exception as e:  # noqa: BLE001
        print(f"  (alert failed: {str(e)[:80]})")


def minutes(data, start, end, feed):
    from alpaca.data.requests import StockBarsRequest
    from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
    req = StockBarsRequest(symbol_or_symbols=SYMBOL, timeframe=TimeFrame(1, TimeFrameUnit.Minute),
                           start=start, end=end, feed=feed)
    df = data.get_stock_bars(req).df
    if df.empty:
        return df
    if isinstance(df.index, pd.MultiIndex):
        df = df.xs(SYMBOL, level=0)
    df.index = pd.to_datetime(df.index, utc=True).tz_convert(ob.NY)
    return df.between_time("09:30", "15:59")


def noise_at(hist, minute_idx):
    """hist: prior days' RTH minute bars. Mean |close at minute_idx / day open - 1| over last LOOK days."""
    vals = []
    for day, g in hist.groupby(hist.index.date):            # every trading day, like the backtest
        t = datetime.combine(day, time(9, 30), ob.NY) + timedelta(minutes=minute_idx)
        upto = g[g.index <= t]                               # nearest minute at/before (fills gaps, half days)
        if len(upto):
            vals.append(abs(upto["close"].iloc[-1] / g["open"].iloc[0] - 1))
    vals = vals[-LOOK:]
    if len(vals) < LOOK - 2:
        raise RuntimeError(f"only {len(vals)} days of history")
    return sum(vals) / len(vals), hist[hist.index.date == max(hist.index.date)]["close"].iloc[-1]


def position(trading):
    try:
        return int(float(trading.get_open_position(SYMBOL).qty))
    except Exception:  # noqa: BLE001
        return 0


def market(trading, qty, side):
    from alpaca.trading.requests import MarketOrderRequest
    from alpaca.trading.enums import OrderSide, TimeInForce
    o = trading.submit_order(MarketOrderRequest(symbol=SYMBOL, qty=qty,
                             side=OrderSide.BUY if side == "buy" else OrderSide.SELL, time_in_force=TimeInForce.DAY))
    return str(o.id)


def main():
    from alpaca.data.enums import DataFeed
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--now", action="store_true", help="use the latest minute instead of the hourly check")
    ap.add_argument("--flatten", action="store_true")
    a = ap.parse_args()
    trading, data = ob.connect()
    clock = trading.get_clock(); now = ob.now_ny(); today = now.date()
    if not clock.is_open:
        print("Market is closed now - nothing to do."); return
    early = clock.next_close.astimezone(ob.NY).time() < time(16, 0)
    if a.flatten or early:
        if not a.dry_run:
            ob.flatten(trading, [SYMBOL])
        msg = "2:55 CT flatten" if a.flatten else "early-close day - flat, no trades"
        try:
            eq = f" | paper equity ${float(trading.get_account().equity):,.2f}"
        except Exception:  # noqa: BLE001
            eq = ""
        ob.log("flatten", SYMBOL, note=msg + eq); notify(f"Noise bot: {msg}. Close any MNQ noise position."); return

    if a.now:
        check = now.replace(second=0, microsecond=0)
    else:
        hrs = [h for h in CHECK_HOURS if datetime.combine(today, time(h, 0), ob.NY) <= now < datetime.combine(today, time(h, 10), ob.NY)]
        if not hrs:
            ob.log("missed", SYMBOL, note=f"not within 10 min after a check hour ({now:%H:%M:%S} ET)"); return
        check = datetime.combine(today, time(hrs[0], 0), ob.NY)
        ob.sleep_until(check + timedelta(seconds=20))
    idx = int((check - datetime.combine(today, time(9, 30), ob.NY)).total_seconds() // 60) - 1   # bar ending at check

    day0 = datetime.combine(today, time(9, 30), ob.NY)
    iex = minutes(data, day0, None, DataFeed.IEX)
    iex = iex[iex.index < check]
    if iex.empty:
        raise RuntimeError("no IEX minutes for today")
    price = float(iex["close"].iloc[-1])
    tp = (iex["high"] + iex["low"] + iex["close"]) / 3
    vwap = float((tp * iex["volume"]).sum() / iex["volume"].sum())
    try:
        sip_today = minutes(data, day0, now - timedelta(minutes=16), DataFeed.SIP)
        open_today = float(sip_today["open"].iloc[0])
    except Exception:  # noqa: BLE001
        open_today = float(iex["open"].iloc[0])
    try:
        hist = minutes(data, day0 - timedelta(days=35), day0, DataFeed.SIP)
    except Exception:  # noqa: BLE001
        hist = minutes(data, day0 - timedelta(days=35), day0, DataFeed.IEX)
    noise, prev_close = noise_at(hist, idx)
    ub, lb = bands(open_today, prev_close, noise)
    qty = position(trading); pos = (qty > 0) - (qty < 0)
    acts = decide(pos, price, vwap, ub, lb)
    info = dict(close=round(price, 2), vwap=round(vwap, 2), or_high=round(ub, 2), or_low=round(lb, 2),
                note=f"check {check:%H:%M} ET | noise {noise*100:.2f}% | open {open_today:.2f} prevclose {prev_close:.2f} | pos {qty}")
    side_now = {1: "LONG", -1: "SHORT", 0: "FLAT"}[pos]
    if not acts:
        ob.log("hold" if pos else "no_trade", SYMBOL, **info)
        notify(f"{check.astimezone(CT):%-I:%M} CT check: no change - stay {side_now}. QQQ {price:.2f}, bands {lb:.2f}-{ub:.2f}, VWAP {vwap:.2f}")
        return
    lines = []
    for act in acts:
        if act.startswith("exit"):
            lines.append("EXIT your MNQ noise position now")
            if not a.dry_run:
                oid = market(trading, abs(qty), "sell" if qty > 0 else "buy"); ob.log(act, SYMBOL, shares=abs(qty), order_id=oid, **info)
            else:
                ob.log(act + "_dry_run", SYMBOL, **info)
        else:
            s = "buy" if act == "go_long" else "sell"
            lines.append(f"GO {'LONG' if s=='buy' else 'SHORT'} 1 MNQ now (market)")
            if not a.dry_run:
                oid = market(trading, SHARES, s); ob.log(act, SYMBOL, side="long" if s == "buy" else "short", shares=SHARES, order_id=oid, **info)
            else:
                ob.log(act + "_dry_run", SYMBOL, side="long" if s == "buy" else "short", **info)
    notify(f"{check.astimezone(CT):%-I:%M} CT: " + " + ".join(lines) + f". QQQ {price:.2f}, bands {lb:.2f}-{ub:.2f}, VWAP {vwap:.2f}")


if __name__ == "__main__":
    main()
