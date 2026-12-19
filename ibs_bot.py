#!/usr/bin/env python3
"""
IBS Mean Reversion Paper Bot - runs in its OWN Alpaca paper account (3rd)
==========================================================================
THE RULES (tested 2020-2026 on SPY: ~+90-135% vs +95% buy & hold, about half
the drawdown, positive all 7 years, ~35% of days in the market):
  1. Once a day at ~3:47 PM ET, measure IBS = (price - today's low) / (today's high - today's low).
     0 = closing at the day's low, 1 = at the day's high.
  2. FLAT and IBS < 0.2 (a weak close)  -> BUY at the close (market-on-close).
  3. HOLDING: SELL at the close on the first day the price is above YESTERDAY's
     high, or on the 5th trading day after entry, whichever comes first.
  4. Long only. Size = 95% of the account (no leverage). No buy on a day it sold.
  Holds overnight - these are NOT day trades.

Needs the THIRD paper account's keys in APCA_API_KEY_ID / APCA_API_SECRET_KEY
(GitHub maps them from IBS_ secrets).

  python3 ibs_bot.py --dry-run     # show today's decision, place nothing
  python3 ibs_bot.py               # trade (paper)
"""
import argparse, math
from datetime import datetime, time, timedelta

import pandas as pd
import orb_bot as ob

ob.LOG_FILE = "ibs_live_log.csv"
SYMBOL = "SPY"
IBS_MAX = 0.20
MAX_HOLD = 5
DECIDE_AT = time(15, 47)      # ET
LATEST = time(15, 49, 30)     # market-on-close orders must be in before 3:50 PM ET
USE_EQUITY = 0.95


def decide(price, hi, lo, prev_high, held, has_pos):
    """Pure rule. Returns (action, ibs, reason). action in buy/sell/hold/none."""
    ibs = (price - lo) / (hi - lo) if hi > lo else 0.5
    if has_pos:
        if price > prev_high:
            return "sell", ibs, f"price {price:.2f} > yesterday's high {prev_high:.2f}"
        if held >= MAX_HOLD:
            return "sell", ibs, f"held {held} trading days (max {MAX_HOLD})"
        return "hold", ibs, f"day {held} of {MAX_HOLD}; needs > {prev_high:.2f}"
    if ibs < IBS_MAX:
        return "buy", ibs, f"IBS {ibs:.2f} < {IBS_MAX}"
    return "none", ibs, f"IBS {ibs:.2f} - not weak enough"


# ------------------------------------------------------------------ data
def _bars(data, start, end, tf, feed):
    from alpaca.data.requests import StockBarsRequest
    req = StockBarsRequest(symbol_or_symbols=SYMBOL, timeframe=tf, start=start, end=end, feed=feed)
    df = data.get_stock_bars(req).df
    if df.empty:
        return df
    if isinstance(df.index, pd.MultiIndex):
        df = df.xs(SYMBOL, level=0)
    df.index = pd.to_datetime(df.index, utc=True).tz_convert(ob.NY)
    return df


def today_range(data, today):
    """Today's high/low (SIP up to 16 min ago + IEX after) and the latest price."""
    from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
    from alpaca.data.enums import DataFeed
    from alpaca.data.requests import StockLatestTradeRequest
    one = TimeFrame(1, TimeFrameUnit.Minute)
    start = datetime.combine(today, time(9, 30), ob.NY)
    cut = ob.now_ny() - timedelta(minutes=16)
    parts = []
    try:
        parts.append(_bars(data, start, cut, one, DataFeed.SIP))
    except Exception as e:  # noqa: BLE001
        print(f"  SIP minutes unavailable ({str(e)[:80]}), using IEX only")
        cut = start
    parts.append(_bars(data, max(start, cut - timedelta(minutes=1)), None, one, DataFeed.IEX))
    df = pd.concat([p for p in parts if not p.empty])
    df = df[df.index >= start]
    if df.empty:
        raise RuntimeError("no minute data for today")
    price = float(df["close"].iloc[-1])
    try:
        t = data.get_stock_latest_trade(StockLatestTradeRequest(symbol_or_symbols=SYMBOL, feed=DataFeed.IEX))
        price = float(t[SYMBOL].price)
    except Exception:  # noqa: BLE001
        pass
    hi = max(float(df["high"].max()), price)
    lo = min(float(df["low"].min()), price)
    return price, hi, lo


def yesterday_high(data, today):
    from alpaca.data.timeframe import TimeFrame
    from alpaca.data.enums import DataFeed
    start = datetime.combine(today - timedelta(days=10), time(0, 0), ob.NY)
    end = datetime.combine(today, time(8, 0), ob.NY)
    for feed in (DataFeed.SIP, DataFeed.IEX):
        try:
            df = _bars(data, start, end, TimeFrame.Day, feed)
            df = df[df.index.date < today]
            if not df.empty:
                return float(df["high"].iloc[-1])
        except Exception as e:  # noqa: BLE001
            print(f"  daily bars {feed.value} failed: {str(e)[:80]}")
    raise RuntimeError("couldn't get yesterday's high")


# --------------------------------------------------------------- account
def position_qty(trading):
    try:
        return int(float(trading.get_open_position(SYMBOL).qty))
    except Exception:  # noqa: BLE001
        return 0


def days_held(trading, today):
    """Trading days since the last filled buy (entry day = 0)."""
    from alpaca.trading.requests import GetOrdersRequest, GetCalendarRequest
    from alpaca.trading.enums import QueryOrderStatus, OrderSide
    orders = trading.get_orders(GetOrdersRequest(status=QueryOrderStatus.CLOSED, symbols=[SYMBOL],
                                                 side=OrderSide.BUY, limit=50))
    fills = [o.filled_at for o in orders if o.filled_at]
    if not fills:
        return 0
    entry = max(fills).astimezone(ob.NY).date()
    cal = trading.get_calendar(GetCalendarRequest(start=entry, end=today))
    return max(len(cal) - 1, 0)


def sold_today(trading, today):
    from alpaca.trading.requests import GetOrdersRequest
    from alpaca.trading.enums import QueryOrderStatus, OrderSide
    start = datetime.combine(today, time(0, 0), ob.NY)
    orders = trading.get_orders(GetOrdersRequest(status=QueryOrderStatus.ALL, symbols=[SYMBOL],
                                                 side=OrderSide.SELL, after=start, limit=10))
    return len(orders) > 0


def open_orders(trading):
    from alpaca.trading.requests import GetOrdersRequest
    from alpaca.trading.enums import QueryOrderStatus
    return trading.get_orders(GetOrdersRequest(status=QueryOrderStatus.OPEN, symbols=[SYMBOL]))


def submit(trading, qty, side):
    """Market-on-close; if the broker refuses, a plain market order now."""
    from alpaca.trading.requests import MarketOrderRequest
    from alpaca.trading.enums import OrderSide, TimeInForce
    s = OrderSide.BUY if side == "buy" else OrderSide.SELL
    try:
        o = trading.submit_order(MarketOrderRequest(symbol=SYMBOL, qty=qty, side=s, time_in_force=TimeInForce.CLS))
        return str(o.id), "market-on-close"
    except Exception as e:  # noqa: BLE001
        print(f"  MOC refused ({str(e)[:120]}) - sending a market order instead")
        o = trading.submit_order(MarketOrderRequest(symbol=SYMBOL, qty=qty, side=s, time_in_force=TimeInForce.DAY))
        return str(o.id), "market (MOC refused)"


# ------------------------------------------------------------------ main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--now", action="store_true", help="don't wait for 3:47 (testing)")
    args = ap.parse_args()
    trading, data = ob.connect()

    clock = trading.get_clock()
    today = ob.now_ny().date()
    if not clock.is_open:
        print("Market is closed now - nothing to do.")
        return
    close_t = clock.next_close.astimezone(ob.NY)
    if close_t.time() < time(16, 0):
        ob.log("no_trade", SYMBOL, note=f"early close ({close_t:%H:%M}) - skipping today")
        return
    if not args.now:
        ob.sleep_until(datetime.combine(today, DECIDE_AT, ob.NY))
        if ob.now_ny().time() > LATEST and not args.dry_run:
            ob.log("missed", SYMBOL, note=f"started too late ({ob.now_ny():%H:%M:%S} ET)")
            return
    if open_orders(trading):
        ob.log("skip", SYMBOL, note="already has an open order today")
        return

    price, hi, lo = today_range(data, today)
    ph = yesterday_high(data, today)
    qty = position_qty(trading)
    held = days_held(trading, today) if qty > 0 else 0
    action, ibs, why = decide(price, hi, lo, ph, held, qty > 0)
    if action == "buy" and sold_today(trading, today):
        action, why = "none", why + " - but sold today, no same-day re-entry"
    info = {"close": round(price, 2), "or_high": round(hi, 2), "or_low": round(lo, 2),
            "note": f"IBS {ibs:.2f} | yday high {ph:.2f} | {why}"}

    if action in ("hold", "none"):
        ob.log("hold" if action == "hold" else "no_trade", SYMBOL, **info)
        return
    if action == "buy":
        equity = float(trading.get_account().equity)
        qty = math.floor(equity * USE_EQUITY / price)
    if args.dry_run:
        ob.log(f"{action.upper()}_dry_run", SYMBOL, side="long", shares=qty, **info)
        return
    oid, how = submit(trading, qty, action)
    ob.log("entry" if action == "buy" else "exit", SYMBOL, side="long", shares=qty,
           order_id=oid, **{**info, "note": info["note"] + f" | {how}"})


if __name__ == "__main__":
    main()
