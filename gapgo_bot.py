#!/usr/bin/env python3
"""
Gap-and-Go Paper Bot - runs in its OWN Alpaca paper account
===========================================================
THE RULES (tested on 2 years of SPY/QQQ: +30.9R, positive both years):
  1. Gap = today's 9:30 open vs yesterday's last price. Trade only if |gap| >= 0.3%.
  2. Look at the first 15-min candle (9:30-9:45 ET).
       gap UP   and it closes ABOVE the open  -> BUY
       gap DOWN and it closes BELOW the open  -> SELL SHORT
  3. Stop = 5 cents past the other end of that candle. Target = 2R.
     Size = $20 risk / (distance to stop), rounded down.
  4. One trade per ticker per day. Leftovers are closed at 3:55 PM ET.

Uses the same helpers as orb_bot.py. Needs the SECOND paper account's keys in
APCA_API_KEY_ID / APCA_API_SECRET_KEY (GitHub maps them from GAP_ secrets).

  python3 gapgo_bot.py --dry-run      # show the signal, place nothing
  python3 gapgo_bot.py                # trade (paper)
  python3 gapgo_bot.py --flatten-only # close leftovers (3:40-4:00 PM ET only)
"""
import argparse, math
from datetime import datetime, time, timedelta

import orb_bot as ob

ob.LOG_FILE = "gapgo_live_log.csv"
GAP_MIN = 0.003
STOP_BUFFER = 0.05
RR = 2.0
SIGNAL_AT = time(9, 45)
LATE_LIMIT = timedelta(minutes=3)


def gap_plan(minutes, today):
    """minutes: several days of 1-min bars (NY). Returns (plan, info)."""
    reg = minutes.between_time("09:30", "15:59")
    prev = reg[reg.index.date < today]
    cur = reg[reg.index.date == today]
    if prev.empty or cur.empty or cur.index[0].time() != time(9, 30):
        return None, {"note": "no data yet"}
    pc = float(prev["close"].iloc[-1])
    first = cur[cur.index < datetime.combine(today, SIGNAL_AT, ob.NY)]
    if len(first) < 14:
        return None, {"note": "first candle not finished"}
    o, h, l, c = (float(first["open"].iloc[0]), float(first["high"].max()),
                  float(first["low"].min()), float(first["close"].iloc[-1]))
    gap = o / pc - 1
    base = {"close": round(c, 2), "or_high": round(h, 2), "or_low": round(l, 2),
            "note": f"gap {gap:+.2%} (prev close {pc:.2f}, open {o:.2f})"}
    if abs(gap) < GAP_MIN:
        return None, {**base, "note": base["note"] + " - too small"}
    if gap > 0 and c > o:
        side, stop = "long", l - STOP_BUFFER
    elif gap < 0 and c < o:
        side, stop = "short", h + STOP_BUFFER
    else:
        return None, {**base, "note": base["note"] + " - first candle went against the gap"}
    risk = abs(c - stop)
    if risk < 0.10:
        return None, {**base, "note": base["note"] + " - stop too tight"}
    target = c + RR * risk if side == "long" else c - RR * risk
    return {**base, "side": side, "entry": round(c, 2), "stop": round(stop, 2),
            "target": round(target, 2), "shares": math.floor(ob.RISK_DOLLARS / risk)}, None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbols", nargs="+", default=["SPY", "QQQ"])
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--flatten-only", action="store_true")
    args = ap.parse_args()
    trading, data = ob.connect()

    if args.flatten_only:
        t = ob.now_ny().time()
        if not (time(15, 40) <= t < time(16, 0)) or not trading.get_clock().is_open:
            print(f"Not flatten time ({t:%H:%M} ET) or market closed - nothing to do.")
            return
        ob.flatten(trading, set(args.symbols))
        ob.log("flatten_check", note=f"paper equity ${float(trading.get_account().equity):,.2f}")
        return

    clock = trading.get_clock()
    today = ob.now_ny().date()
    if clock.next_open.astimezone(ob.NY).date() != today and not clock.is_open:
        print("Market isn't open today.")
        return
    signal_time = datetime.combine(today, SIGNAL_AT, ob.NY)
    if ob.now_ny() > signal_time + LATE_LIMIT:
        for sym in args.symbols:
            ob.log("missed", sym, note="started after 9:48 ET - too late for today's signal")
        return
    print(f"Gap-and-Go paper bot | {', '.join(args.symbols)} | "
          f"{'DRY RUN' if args.dry_run else 'placing PAPER orders'} | waiting for the 9:45 close...")
    ob.sleep_until(signal_time + timedelta(seconds=ob.DATA_DELAY_SEC))
    day_start = datetime.combine(today, time(9, 30), ob.NY)
    pending = {}
    for sym in args.symbols:
        try:
            if not args.dry_run and ob.traded_today(trading, sym, day_start):
                ob.log("skip", sym, note="already has an order today")
                continue
            mins = ob.get_minutes(data, sym, day_start - timedelta(days=6))
            plan, info = gap_plan(mins, today)
        except Exception as e:  # noqa: BLE001
            ob.log("error", sym, note=str(e)[:200]); continue
        if plan is None:
            ob.log("no_trade", sym, **info); continue
        if plan["shares"] < 1:
            ob.log("skip", sym, **plan); continue
        if args.dry_run:
            ob.log("SIGNAL_dry_run", sym, **plan); continue
        try:
            oid, limit = ob.place_bracket(trading, sym, plan)   # limit entry, close +/- 5c
            pending[sym] = (oid, plan, limit)
        except Exception as e:  # noqa: BLE001
            ob.log("order_failed", sym, **ob._p(plan), note=str(e)[:200])
    if pending:
        ob.wait_for_fills(trading, pending, signal_time + timedelta(seconds=ob.ENTRY_WAIT_SEC))
    ob.log("done", note="entries done; stop/target live at Alpaca, close job handles leftovers")


if __name__ == "__main__":
    main()
