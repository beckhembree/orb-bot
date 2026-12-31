#!/usr/bin/env python3
"""
ORB Paper Bot - Beck's B_close_mid rules, live on an Alpaca PAPER account
=========================================================================

THE RULES (same as the backtest's B_close_mid):
  1. Opening range = high/low of the 9:30-9:45 (New York) 15-min candle.
  2. Each time a 15-min candle closes (10:00, 10:15, ... 11:30):
       - close ABOVE the range high AND above VWAP -> BUY
       - close BELOW the range low  AND below VWAP -> SELL SHORT
  3. Stop   = middle of the range +/- $0.15
     Target = 2R from the candle's close
     Size   = $20 risk / (distance to stop), rounded down
  4. One trade per symbol per day. No new entries after 11:30.
  5. Any position still open at 3:55 PM gets closed.

The entry, stop and target go in as ONE bracket order, so the stop and
target are live at Alpaca even if your Mac goes to sleep. The bot only
needs to be running at 3:55 to close leftovers (otherwise you can close
them by hand in the Alpaca dashboard).

SETUP (one time): same as the backtester
  pip3 install alpaca-py pandas
  export APCA_API_KEY_ID="PK..."        (paper keys only!)
  export APCA_API_SECRET_KEY="..."

RUN each trading morning, any time before 9:45 Eastern:
  caffeinate -i python3 orb_bot.py
  ("caffeinate -i" keeps your Mac awake while it runs.)

  python3 orb_bot.py --dry-run          # watch signals, place no orders
  python3 orb_bot.py --symbols SPY      # just SPY

Leave the Terminal window open. Press Ctrl+C to stop it.
Every decision is written to orb_live_log.csv in the same folder.
"""

import argparse
import csv
import math
import os
import sys
import time as _time
import urllib.request
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import pandas as pd

# ---------------------------------------------------------------- settings
RISK_DOLLARS = 20.0     # $ lost if the stop is hit
RR = 2.0                # target = 2R
STOP_BUFFER = 0.15      # stop this far past the middle of the range
CUTOFF = time(11, 30)   # last 15-min close that can trigger an entry
FLATTEN_AT = time(15, 55)
MAX_NOTIONAL = 0        # cap $ per trade (0 = no cap, same as backtest)
MAX_RISK = 25.0         # rounding up never risks more than this per trade


def size_shares(risk):
    """Round shares to the NEAREST whole share (not down), but never risk more than MAX_RISK."""
    if risk <= 0:
        return 0
    n = round(RISK_DOLLARS / risk)
    while n > 0 and n * risk > MAX_RISK:
        n -= 1
    return n
DATA_DELAY_SEC = 20     # wait this long after each 15-min close for data
ENTRY_LIMIT = 0.05      # entry = LIMIT order at the candle close + 5c (long) / - 5c (short)
ENTRY_WAIT_SEC = 300    # if not filled within 5 min of the close, switch to a market order (never skip)
LOG_FILE = "orb_live_log.csv"
NY = ZoneInfo("America/New_York")


# --------------------------------------------------------------- helpers
def notify(msg, title="ORB bot", high=False):
    """Phone alert through ntfy (set NTFY_TOPIC). Never stops the bot if it fails."""
    topic = os.environ.get("NTFY_TOPIC")
    if not topic:
        return
    try:
        req = urllib.request.Request(f"https://ntfy.sh/{topic}", data=msg.encode(), method="POST",
                                     headers={"Title": title, "Priority": "high" if high else "default"})
        urllib.request.urlopen(req, timeout=10)
    except Exception as e:  # noqa: BLE001
        print(f"  (alert failed: {str(e)[:80]})")


# ------------------------------------------------- volume profile tag (Dec 26, 2026 test)
# Backtest 2020-26: ORB trades whose path to 1R crossed a THIN part of the volume profile
# (yesterday + today so far) made ~$19/trade on 1 MNQ in both periods; THICK ones lost.
# The paper bot still takes every trade; the tag is logged and sent as an alert.
VP_BUCKET = 0.0005      # bucket width = 0.05% of today's first price

# ------------------------------------------------- strong-candle tag (Dec 31, 2026 test)
# Backtest 2020-26 (1 MNQ): signals whose 15-min candle had a body of at least 60% of its
# high-low range made more in both periods; weak-candle signals lost on average.
# Same deal: the paper bot still takes every trade, the tag is only logged and sent.
STRONG_BODY = 0.60


def candle_tag(plan):
    """('strong' or 'weak', body as a whole-number %), or ('unknown', None)."""
    b = plan.get("body")
    if b is None:
        return "unknown", None
    return ("strong" if b >= STRONG_BODY else "weak"), int(b * 100 + 1e-6)


def tradeify_verdict(tag, candle, pct):
    c = f"{candle.upper()} candle ({pct}% body)" if pct is not None else "candle check failed"
    if tag == "thick":
        return f"SKIP on Tradeify: THICK ahead, {c}"
    if candle == "weak":
        lead = "THIN ahead but" if tag == "thin" else "volume check failed,"
        return f"SKIP on Tradeify: {lead} {c}"
    if tag == "unknown":
        return f"YOUR CALL: volume check failed, {c}"
    if candle == "unknown":
        return f"TAKE on Tradeify: THIN ahead ({c})"
    return f"TAKE on Tradeify: THIN ahead + {c}"


def prev_trading_day(trading, today):
    from alpaca.trading.requests import GetCalendarRequest
    cal = trading.get_calendar(GetCalendarRequest(start=today - timedelta(days=10),
                                                  end=today - timedelta(days=1)))
    return cal[-1].date


def volume_tag(trading, data, sym, today, plan, upto):
    """'thin' or 'thick': volume per bucket between entry and 1R in the trade's
    direction, vs the median bucket of yesterday's + today's (before `upto`) profile."""
    prev = prev_trading_day(trading, today)
    start = datetime.combine(prev, time(9, 30), NY)
    try:   # full-market (SIP) volume like the backtest; the free plan only serves it 15+ min old
        from alpaca.data.requests import StockBarsRequest
        from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
        from alpaca.data.enums import DataFeed
        df = data.get_stock_bars(StockBarsRequest(symbol_or_symbols=sym, timeframe=TimeFrame(1, TimeFrameUnit.Minute),
                                                  start=start, end=upto - timedelta(minutes=16), feed=DataFeed.SIP)).df
        if isinstance(df.index, pd.MultiIndex):
            df = df.xs(sym, level=0)
        df.index = pd.to_datetime(df.index, utc=True).tz_convert(NY)
        m = df[["open", "high", "low", "close", "volume"]]
        if m.empty or m.index[-1].date() != today:
            raise RuntimeError("no SIP bars for today yet")
    except Exception as e:  # noqa: BLE001
        print(f"  (SIP history unavailable, using IEX: {str(e)[:80]})")
        m = get_minutes(data, sym, start)
    t = m.index.time
    m = m[(t >= time(9, 30)) & (t < time(16, 0))]
    dts = m.index.date
    m = m[(dts == prev) | ((dts == today) & (m.index < upto))]
    if len(m) < 50:
        raise RuntimeError(f"only {len(m)} minutes of data")
    w = VP_BUCKET * float(m[m.index.date == today]["close"].iloc[0])
    lo = float(m["close"].min())
    k = ((m["close"] - lo) // w).astype(int)
    vol = m["volume"].groupby(k).sum().reindex(range(int(k.max()) + 1), fill_value=0.0)
    med = float(vol[vol > 0].median())
    e = float(plan["entry"]); risk = abs(e - float(plan["stop"]))
    a, b = (e, e + risk) if plan["side"] == "long" else (e - risk, e)
    seg = [float(vol.iloc[i]) if 0 <= i < len(vol) else 0.0 for i in range(int((a - lo) // w), int((b - lo) // w) + 1)]
    return "thin" if sum(seg) / len(seg) < med else "thick"


def now_ny():
    return datetime.now(NY)


def log(event, symbol="", **fields):
    row = {"time": now_ny().strftime("%Y-%m-%d %H:%M:%S"), "event": event,
           "symbol": symbol, **fields}
    print(" | ".join(f"{k}={v}" for k, v in row.items() if v != ""))
    new = not os.path.exists(LOG_FILE)
    keys = ["time", "event", "symbol", "side", "close", "vwap", "or_high", "or_low",
            "entry", "stop", "target", "shares", "fill", "order_id", "note"]
    with open(LOG_FILE, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=keys, extrasaction="ignore")
        if new:
            w.writeheader()
        w.writerow(row)


def build_bars(minutes):
    """1-min bars (NY time, today, regular hours) -> 15-min bars with VWAP."""
    d = minutes.between_time("09:30", "15:59").copy()
    if d.empty or d.index[0].time() != time(9, 30):
        return None
    tp = (d["high"] + d["low"] + d["close"]) / 3
    cum_v = d["volume"].cumsum().replace(0, float("nan"))
    d["vwap"] = ((tp * d["volume"]).cumsum() / cum_v).ffill().fillna(d["close"])
    b = d.resample("15min", label="left", closed="left").agg(
        {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}
    ).dropna()
    b["vwap"] = d["vwap"].resample("15min", label="left", closed="left").last()
    b["end"] = b.index + pd.Timedelta(minutes=15)
    return b


def check_signal(bars, bar_end):
    """Look at the 15-min bar that ended at bar_end. Returns a plan or None."""
    if bars is None or len(bars) < 2:
        return None, "no data yet"
    orh, orl = bars.iloc[0]["high"], bars.iloc[0]["low"]
    mid = (orh + orl) / 2
    row = bars[bars["end"] == bar_end]
    if row.empty:
        return None, "bar missing"
    bar = row.iloc[0]
    c, v = float(bar["close"]), float(bar["vwap"])
    base = {"close": round(c, 2), "vwap": round(v, 2),
            "or_high": round(orh, 2), "or_low": round(orl, 2)}

    if c > orh and c > v:
        side, stop = "long", mid - STOP_BUFFER
    elif c < orl and c < v:
        side, stop = "short", mid + STOP_BUFFER
    else:
        why = ("inside range" if orl <= c <= orh else "breakout but VWAP disagrees")
        return None, {**base, "note": why}

    rng = float(bar["high"]) - float(bar["low"])
    move = (c - float(bar["open"])) * (1 if side == "long" else -1)
    base["body"] = move / rng if rng > 0 else None   # share of the candle that is body, in the trade's direction

    risk = abs(c - stop)
    shares = size_shares(risk)
    if MAX_NOTIONAL and shares * c > MAX_NOTIONAL:
        shares = math.floor(MAX_NOTIONAL / c)
    target = c + RR * risk if side == "long" else c - RR * risk
    return {**base, "side": side, "entry": round(c, 2), "stop": round(stop, 2),
            "target": round(target, 2), "shares": shares}, None


# ---------------------------------------------------------------- alpaca
def connect():
    try:
        from alpaca.trading.client import TradingClient
        from alpaca.data.historical import StockHistoricalDataClient
    except ImportError:
        sys.exit("Missing package. Run:  pip3 install alpaca-py pandas")
    key, secret = os.environ.get("APCA_API_KEY_ID"), os.environ.get("APCA_API_SECRET_KEY")
    if not key or not secret:
        sys.exit("Set APCA_API_KEY_ID and APCA_API_SECRET_KEY first (see top of file).")
    trading = TradingClient(key, secret, paper=True)   # paper=True: never real money
    data = StockHistoricalDataClient(key, secret)
    return trading, data


def get_minutes(data, symbol, day_start):
    from alpaca.data.requests import StockBarsRequest
    from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
    from alpaca.data.enums import DataFeed
    req = StockBarsRequest(symbol_or_symbols=symbol,
                           timeframe=TimeFrame(1, TimeFrameUnit.Minute),
                           start=day_start, feed=DataFeed.IEX)  # IEX = free live data
    df = data.get_stock_bars(req).df
    if df.empty:
        return df
    if isinstance(df.index, pd.MultiIndex):
        df = df.xs(symbol, level=0)
    df.index = pd.to_datetime(df.index, utc=True).tz_convert(NY)
    return df[["open", "high", "low", "close", "volume"]]


def place_bracket(trading, symbol, plan):
    """Entry is a LIMIT order a few cents past the candle close, so a fast pop right
    after the close usually gets a pullback fill instead of a bad one. If it hasn't
    filled after 5 min, wait_for_fills switches to a market order (7-year test:
    +306R vs +221R for market orders, and no trades skipped)."""
    from alpaca.trading.requests import LimitOrderRequest, TakeProfitRequest, StopLossRequest
    from alpaca.trading.enums import OrderSide, TimeInForce, OrderClass
    long = plan["side"] == "long"
    limit = round(plan["entry"] + (ENTRY_LIMIT if long else -ENTRY_LIMIT), 2)
    order = trading.submit_order(LimitOrderRequest(
        symbol=symbol,
        qty=plan["shares"],
        side=OrderSide.BUY if long else OrderSide.SELL,
        limit_price=limit,
        time_in_force=TimeInForce.DAY,
        order_class=OrderClass.BRACKET,
        take_profit=TakeProfitRequest(limit_price=plan["target"]),
        stop_loss=StopLossRequest(stop_price=plan["stop"]),
    ))
    return str(order.id), limit


def place_market_bracket(trading, symbol, plan):
    from alpaca.trading.requests import MarketOrderRequest, TakeProfitRequest, StopLossRequest
    from alpaca.trading.enums import OrderSide, TimeInForce, OrderClass
    order = trading.submit_order(MarketOrderRequest(
        symbol=symbol, qty=plan["shares"],
        side=OrderSide.BUY if plan["side"] == "long" else OrderSide.SELL,
        time_in_force=TimeInForce.DAY, order_class=OrderClass.BRACKET,
        take_profit=TakeProfitRequest(limit_price=plan["target"]),
        stop_loss=StopLossRequest(stop_price=plan["stop"]),
    ))
    _time.sleep(3)
    o = trading.get_order_by_id(order.id)
    return str(order.id), (float(o.filled_avg_price) if o.filled_avg_price else "")


def _p(plan):
    """plan without its own note, so a log call can add a note of its own."""
    return {k: v for k, v in plan.items() if k != "note"}


def wait_for_fills(trading, pending, deadline):
    """pending: {symbol: (order_id, plan, limit)}. Polls until each entry fills or the
    deadline passes; unfilled entries are cancelled. Returns symbols that got in."""
    got = set()
    while pending:
        for sym, (oid, plan, limit) in list(pending.items()):
            o = trading.get_order_by_id(oid)
            if float(o.filled_qty or 0) >= float(plan["shares"]):
                log("ENTERED", sym, **_p(plan), fill=float(o.filled_avg_price), order_id=oid,
                    note=f"limit {limit}")
                got.add(sym); del pending[sym]
        if not pending:
            break
        if now_ny() >= deadline:
            for sym, (oid, plan, limit) in list(pending.items()):
                try:
                    trading.cancel_order_by_id(oid)
                except Exception:  # noqa: BLE001
                    pass
                _time.sleep(2)
                o = trading.get_order_by_id(oid)
                filled = float(o.filled_qty or 0)
                if filled > 0:   # partly filled: keep what we got (stop/target cover it)
                    log("ENTERED", sym, **_p({**plan, "shares": int(filled)}),
                        fill=float(o.filled_avg_price), order_id=oid, note=f"partial fill, limit {limit}")
                    got.add(sym)
                else:
                    # 7-year test: chasing with a market order here beats skipping
                    # (runaway breakouts are often winners). Never miss the trade.
                    try:
                        oid2, fill = place_market_bracket(trading, sym, plan)
                        log("ENTERED", sym, **_p(plan), fill=fill, order_id=oid2,
                            note=f"limit {limit} didn't fill in 5 min - entered at market")
                        got.add(sym)
                    except Exception as e:  # noqa: BLE001  (e.g. price already past the target)
                        log("no_fill", sym, **_p(plan), order_id=oid,
                            note=f"limit {limit} unfilled, market fallback refused: {str(e)[:120]}")
            break
        _time.sleep(5)
    return got


def first_signal(bars, upto_end):
    """Find the FIRST 15-min bar (ending at or before upto_end) that triggers,
    exactly like the backtest. Returns (plan, bar_end) or (None, last_info)."""
    info = "no data yet"
    if bars is None:
        return None, info
    for end in bars["end"].iloc[1:]:
        if end > upto_end or end.time() > CUTOFF:
            break
        plan, info = check_signal(bars, end)
        if plan is not None:
            return plan, end
    return None, info


def traded_today(trading, symbol, day_start):
    """Safety net: True if this account already has an order in `symbol` today
    (stops a second copy of the bot from doubling up)."""
    from alpaca.trading.requests import GetOrdersRequest
    from alpaca.trading.enums import QueryOrderStatus
    orders = trading.get_orders(GetOrdersRequest(status=QueryOrderStatus.ALL,
                                                 after=day_start, symbols=[symbol]))
    return len(orders) > 0


def flatten(trading, symbols):
    from alpaca.trading.requests import GetOrdersRequest
    from alpaca.trading.enums import QueryOrderStatus
    open_orders = trading.get_orders(GetOrdersRequest(status=QueryOrderStatus.OPEN,
                                                      symbols=list(symbols)))
    for o in open_orders:
        try:
            trading.cancel_order_by_id(o.id)
        except Exception:  # noqa: BLE001  (already filled/cancelled)
            pass
    # Cancels take a moment at Alpaca; until they finish the shares are still
    # "held for orders" and close_position is refused. Retry for up to ~30 s.
    for p in trading.get_all_positions():
        if p.symbol not in symbols:
            continue
        for attempt in range(15):
            try:
                trading.close_position(p.symbol)
                log("closed_at_end", p.symbol, note=f"qty {p.qty}, unrealized ${p.unrealized_pl}")
                break
            except Exception as e:  # noqa: BLE001
                if attempt == 14:
                    log("close_failed", p.symbol, note=str(e)[:200])
                _time.sleep(2)


# ------------------------------------------------------------------ main
def sleep_until(t):
    while True:
        secs = (t - now_ny()).total_seconds()
        if secs <= 0:
            return
        _time.sleep(min(secs, 30))


def main():
    ap = argparse.ArgumentParser(description="Run Beck's ORB rules on Alpaca paper.")
    ap.add_argument("--symbols", nargs="+", default=["SPY", "QQQ"])
    ap.add_argument("--dry-run", action="store_true", help="show signals, place no orders")
    ap.add_argument("--no-wait", action="store_true",
                    help="exit after the entry window instead of waiting to close at 3:55")
    ap.add_argument("--flatten-only", action="store_true",
                    help="just close any open positions in these symbols (last 20 min before the close only)")
    args = ap.parse_args()

    trading, data = connect()

    if args.flatten_only:
        # Flatten only in the last 20 minutes before today's close. Works on
        # early-close days too (1:00 PM ET): cron-job.org can call this at both
        # 3:54 PM ET and 12:52 PM ET, and only the one near the real close acts.
        clock = trading.get_clock()
        now = now_ny()
        mins_left = (clock.next_close.astimezone(NY) - now).total_seconds() / 60
        if not clock.is_open or not (0 < mins_left <= 20):
            print(f"Not flatten time ({now:%H:%M} ET, {mins_left:.0f} min to the close) "
                  "or market closed - nothing to do.")
            return
        flatten(trading, set(args.symbols))
        log("flatten_check", note=f"paper equity ${float(trading.get_account().equity):,.2f}")
        return

    acct = trading.get_account()
    clock = trading.get_clock()
    today = now_ny().date()
    if clock.next_open.astimezone(NY).date() != today and not clock.is_open:
        print("Market isn't open today. Run it on the next trading morning.")
        return

    print(f"ORB paper bot | {', '.join(args.symbols)} | paper equity ${float(acct.equity):,.2f}"
          f" | {'DRY RUN - no orders' if args.dry_run else 'placing PAPER orders'}")
    day_start = datetime.combine(today, time(9, 30), NY)
    checks = [datetime.combine(today, time(10, 0), NY) + timedelta(minutes=15 * i)
              for i in range(7)]                      # 10:00 ... 11:30
    traded = set()
    entered = set()   # symbols with a real order placed today
    pending = {}      # entry orders waiting to fill

    for bar_end in checks:
        if now_ny() > bar_end + timedelta(minutes=3):
            continue        # more than 3 min late: too late to enter at that close, skip it (first_signal still spots missed ones)
        print(f"waiting for the {bar_end:%H:%M} close...")
        sleep_until(bar_end + timedelta(seconds=DATA_DELAY_SEC))
        for sym in args.symbols:
            if sym in traded:
                continue
            try:
                if not args.dry_run and traded_today(trading, sym, day_start):
                    log("skip", sym, note="already has an order today")
                    traded.add(sym)
                    continue
                bars = build_bars(get_minutes(data, sym, day_start))
                plan, info = first_signal(bars, bar_end)
            except Exception as e:  # noqa: BLE001
                log("error", sym, note=str(e)[:200])
                continue
            if plan is None:
                log("no_trade", sym, **(info if isinstance(info, dict) else {"note": info}))
                continue
            if info != bar_end:
                # the first signal was on an earlier bar we missed (bot started late)
                log("missed", sym, **_p(plan), note=f"signal was at {info:%H:%M}, bot started late")
                traded.add(sym)
                continue
            if plan["shares"] < 1:
                log("skip", sym, **_p(plan), note="risk too big for 1 share")
                traded.add(sym)
                continue
            try:
                tag = volume_tag(trading, data, sym, today, plan, bar_end)
            except Exception as e:  # noqa: BLE001
                tag = "unknown"; print(f"  (volume tag failed: {str(e)[:120]})")
            candle, pct = candle_tag(plan)
            log("volume_tag", sym, side=plan["side"], entry=plan["entry"], stop=plan["stop"],
                note=f"{tag} ahead, {candle} candle" + (f" {pct}%" if pct is not None else ""))
            if sym == "QQQ":
                ct = (bar_end - timedelta(hours=1)).strftime("%-I:%M")
                verdict = tradeify_verdict(tag, candle, pct)
                notify(f"ORB {plan['side'].upper()} - QQQ closed {plan['close']} at {ct} CT "
                       f"(range {plan['or_low']}-{plan['or_high']}). {verdict}.",
                       title="ORB signal", high=True)
            if args.dry_run:
                log("SIGNAL_dry_run", sym, **plan)
            else:
                try:
                    oid, limit = place_bracket(trading, sym, plan)
                    pending[sym] = (oid, plan, limit)
                except Exception as e:  # noqa: BLE001
                    log("order_failed", sym, **_p(plan), note=str(e)[:200])
            traded.add(sym)
        if pending:
            entered |= wait_for_fills(trading, pending,
                                      bar_end + timedelta(seconds=ENTRY_WAIT_SEC))
            pending = {}
        if len(traded) == len(args.symbols):
            break

    if not entered or args.dry_run or args.no_wait:
        log("done", note="no more entries today")
        return
    print("Entries done. Stop/target orders are live at Alpaca. "
          "Waiting to close anything left at 3:55 PM ET (keep this window open).")
    sleep_until(datetime.combine(today, FLATTEN_AT, NY))
    if not trading.get_clock().is_open:
        # Mac was asleep and woke after the close: leave the stop/target in place
        # instead of cancelling them and queueing a close for tomorrow's open.
        log("missed_flatten", note="woke after the close - stop/target left in place; close it at the open")
        return
    flatten(trading, entered)
    log("done", note=f"paper equity ${float(trading.get_account().equity):,.2f}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nStopped. Any open bracket orders are still live in your Alpaca paper account.")
