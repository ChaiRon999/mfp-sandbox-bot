"""
MFP Sandbox Bot - Bollinger reversal (15m) on NAS100, BTC, Gold and Silver.
(c) Chai.Ron_999

Runs once per call (GitHub Actions calls it every 5 minutes). For each market:
  1. If a position is open: move the stop to break-even, then trail it behind 5m swings.
  2. If flat: check the last CLOSED 15m candle for a Bollinger + RSI(1) reversal and, if valid,
     open a position (about the notional of 1 MNQ) with stop + target attached.

Signals are computed on Hyperliquid candles (free data). Every price level is anchored to the
live MFP quote, so differences between the data feed and MFP do not shift the stop or target.

Safety:
  - Only an fp_test_ key on the SANDBOX host. A sandbox key cannot reach real accounts.
  - Locked to API Sandbox 2. DRY_RUN=true (default) only logs. Set repo variable DRY_RUN=false to trade.
  - One position per market, the whole bot stops for the day after any losing trade,
    idempotency keys prevent double entries.
"""
import json, os, sys, time, urllib.request, urllib.error, urllib.parse
from datetime import datetime, timezone, timedelta

API     = "https://sandbox.myfundedperpetuals.com/v1"
HL      = "https://api.hyperliquid.xyz/info"
KEY     = os.environ.get("MFP_TEST_KEY", "").strip()
DRY_RUN = os.environ.get("DRY_RUN", "true").strip().lower() != "false"
WINDOWS = os.environ.get("WINDOWS_ONLY", "false").strip().lower() == "true"
ACCOUNT_ID = os.environ.get("MFP_ACCOUNT_ID", "").strip() or "jh7czv60bxgzd84yxyexrv8x2h8khr1f"   # API Sandbox 2
ONLY = [s.strip().upper() for s in os.environ.get("MARKETS", "NAS100,BTC,GOLD,SILVER").split(",") if s.strip()]

# name -> (MFP market_id, Hyperliquid candle coin)
MARKETS = {
    "NAS100": ("composite|XYZ100", "xyz:XYZ100"),
    "BTC":    ("binance|BTCUSDT", "BTC"),
    "GOLD":   ("binance|XAUUSDT", "xyz:GOLD"),
    "SILVER": ("binance|XAGUSDT", "xyz:SILVER"),
}

NOTIONAL   = 53600.0   # ~ 1 MNQ (2 units of NAS100 at ~26,800). Same exposure on every market.
MAX_LEV    = 10
BB_LEN, BB_MULT = 14, 2.0
# Distances as a share of price. On NAS100 at ~26,800: stop cap 30 pts, target 60, break-even at +30.
MAX_RISK   = 0.00112   # skip if the stop would be farther than this
MIN_RISK   = 0.00037   # never closer than this
STOP_BUF   = 0.000075  # beyond the signal candle's wick
TARGET     = 0.00224
MID_MIN    = 0.00112   # use the middle band as target only if at least this far
BE_TRIGGER = 0.00112
BE_PAD     = 0.000037
TRAIL_BUF  = 0.000075
SIGNAL_MAX_AGE_MIN = 20
TZ_IL = timezone(timedelta(hours=2))


def log(*a):
    print(datetime.now(TZ_IL).strftime("%Y-%m-%d %H:%M:%S IL"), *a, flush=True)


def mfp(method, path, body=None, idem=None):
    req = urllib.request.Request(API + path, method=method)
    req.add_header("Authorization", "Bearer " + KEY)
    req.add_header("Content-Type", "application/json")
    if idem:
        req.add_header("Idempotency-Key", idem)
    data = json.dumps(body).encode() if body is not None else None
    try:
        with urllib.request.urlopen(req, data=data, timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        log(f"MFP {method} {path} -> HTTP {e.code}: {e.read().decode(errors='replace')[:600]}")
        raise


def q(market_id):
    return urllib.parse.quote(market_id, safe="")


def candles(coin, interval, n):
    now = int(time.time() * 1000)
    ms = {"5m": 300000, "15m": 900000}[interval]
    body = {"type": "candleSnapshot", "req": {"coin": coin, "interval": interval,
            "startTime": now - n * ms, "endTime": now}}
    req = urllib.request.Request(HL, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        rows = json.load(r)
    out = [{"t": c["t"], "T": c["T"], "o": float(c["o"]), "h": float(c["h"]),
            "l": float(c["l"]), "c": float(c["c"])} for c in rows]
    return [c for c in out if c["T"] < now], (out[-1]["c"] if out else None)


def bollinger(closes):
    w = closes[-BB_LEN:]
    m = sum(w) / BB_LEN
    sd = (sum((x - m) ** 2 for x in w) / BB_LEN) ** 0.5
    return m - BB_MULT * sd, m, m + BB_MULT * sd


def signal(c15):
    if len(c15) < BB_LEN + 3:
        return None
    closes = [c["c"] for c in c15]
    lo0, mid0, up0 = bollinger(closes)
    lo1, _, up1 = bollinger(closes[:-1])
    c0, c1, c2 = closes[-1], closes[-2], closes[-3]
    if c0 > c1 and c1 < c2 and c1 < lo1 and c0 > lo0:
        return {"side": "buy", "bar": c15[-1], "mid": mid0}
    if c0 < c1 and c1 > c2 and c1 > up1 and c0 < up0:
        return {"side": "sell", "bar": c15[-1], "mid": mid0}
    return None


def swing(c5, long_side):
    for i in range(len(c5) - 3, 1, -1):
        k = "l" if long_side else "h"
        v = c5[i][k]
        nb = [c5[i - 2][k], c5[i - 1][k], c5[i + 1][k], c5[i + 2][k]]
        if (long_side and all(v < x for x in nb)) or ((not long_side) and all(v > x for x in nb)):
            return v
    return None


def in_windows():
    t = datetime.now(TZ_IL)
    m = t.hour * 60 + t.minute
    return (18 * 60 + 30 <= m < 23 * 60) or (60 <= m < 3 * 60 + 30)


def num(o, *keys):
    for k in keys:
        v = o.get(k)
        if v not in (None, ""):
            try:
                return float(v)
            except (TypeError, ValueError):
                pass
    return None


def quote(market_id, side, size):
    d = mfp("GET", f"/markets/{q(market_id)}/quote?side={side}&size={size}")["data"]
    return num(d, "estimated_fill_price", "mid", "reference_price")


def ts_ms(v):
    if isinstance(v, (int, float)):
        return float(v) if v > 1e11 else float(v) * 1000
    if isinstance(v, str) and v:
        try:
            return datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp() * 1000
        except ValueError:
            return None
    return None


def bot_orders(acc_id):
    """Orders this bot sent (client_order_id starts with 'bb-'): list of (market_id, created ms)."""
    try:
        rows = mfp("GET", f"/orders?account_id={acc_id}&limit=100")["data"]
    except Exception:
        return []
    out = []
    for o in rows:
        cid = str(o.get("client_order_id") or "")
        if cid.startswith("bb-"):
            out.append((o.get("market_id"), ts_ms(o.get("created_at") or o.get("submitted_at"))))
    return out


def lost_today(acc_id):
    """True only if a trade OPENED BY THIS BOT closed at a loss today. Manual trades are ignored."""
    start = datetime.now(TZ_IL).replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000
    mine = bot_orders(acc_id)
    if not mine:
        return False
    try:
        closed = mfp("GET", f"/positions?account_id={acc_id}&status=closed&limit=50")["data"]
    except Exception:
        return False
    for p in closed:
        c, o = ts_ms(p.get("closed_at")), ts_ms(p.get("opened_at") or p.get("created_at"))
        if not c or c < start or float(p.get("realized_pnl") or 0) >= 0 or not o:
            continue
        if any(mk == p.get("market_id") and t and abs(o - t) < 180000 for mk, t in mine):
            return True
    return False


def manage(name, pos, acc_id, hl_coin, orders):
    long_side = pos["side"] == "long"
    entry, size = float(pos["entry_price"]), float(pos["size"])
    price = quote(pos["market_id"], "sell" if long_side else "buy", size)
    pts = (price - entry) if long_side else (entry - price)
    mine = [o for o in orders if o.get("market_id") == pos["market_id"]]
    stop = None
    for o in mine:
        px = num(o, "trigger_price", "price")
        if px is not None and ((long_side and px < price) or ((not long_side) and px > price)):
            stop = (o, px)
    log(f"[{name}] OPEN {pos['side']} {size} @ {entry:.2f} | price {price:.2f} | P/L {pts:+.2f} | stop {stop[1] if stop else 'NONE'}")
    if not stop:
        log(f"[{name}] WARNING: no working stop found.")
        return
    o, cur = stop
    be = entry * (1 + BE_PAD) if long_side else entry * (1 - BE_PAD)
    at_be = (cur >= be) if long_side else (cur <= be)
    new, why = None, ""
    if not at_be and pts >= BE_TRIGGER * entry:
        new, why = be, "break-even"
    elif at_be:
        c5, hl_last = candles(hl_coin, "5m", 60)
        sw = swing(c5, long_side)
        if sw is not None and hl_last:
            off = price - hl_last                       # feed -> MFP offset
            buf = TRAIL_BUF * price
            cand = (sw + off - buf) if long_side else (sw + off + buf)
            if (long_side and cur < cand < price) or ((not long_side) and price < cand < cur):
                new, why = cand, "trail behind 5m swing"
    if new is None:
        log(f"[{name}] Stop unchanged.")
        return
    new = round(new, 2)
    log(f"[{name}] MOVE STOP {cur:.2f} -> {new:.2f} ({why})")
    if DRY_RUN:
        log(f"[{name}] DRY_RUN: not sending.")
        return
    body = {"expected_position_size": size,
            "expected_orders": [{"order_id": x["id"], "price": num(x, "trigger_price", "price"),
                                 "size": num(x, "size") or size} for x in mine if num(x, "trigger_price", "price")],
            "operations": [{"kind": "modify", "order_id": o["id"], "price": new}]}
    mfp("PUT", f"/positions/{pos['id']}/exit-orders", body)
    log(f"[{name}] Stop moved.")


def try_entry(name, mk, acc_id, hl_coin, size_step, max_lev):
    c15, hl_last = candles(hl_coin, "15m", 120)
    sig = signal(c15)
    if not sig:
        log(f"[{name}] No signal.")
        return
    age = (time.time() * 1000 - sig["bar"]["T"]) / 60000
    if age > SIGNAL_MAX_AGE_MIN:
        log(f"[{name}] Signal is {age:.0f} min old. Skipped.")
        return
    long_side = sig["side"] == "buy"
    bar = sig["bar"]
    raw = NOTIONAL / hl_last
    size = round(max(size_step, round(raw / size_step) * size_step), 6)
    entry = quote(mk, sig["side"], size)
    off = entry - hl_last
    stop = (bar["l"] + off - STOP_BUF * entry) if long_side else (bar["h"] + off + STOP_BUF * entry)
    risk = (entry - stop) if long_side else (stop - entry)
    if risk > MAX_RISK * entry:
        log(f"[{name}] Signal {sig['side']} skipped: stop {risk:.2f} away (max {MAX_RISK*entry:.2f}).")
        return
    if risk < MIN_RISK * entry:
        risk = MIN_RISK * entry
        stop = entry - risk if long_side else entry + risk
    mid_d = ((sig["mid"] + off) - entry) if long_side else (entry - (sig["mid"] + off))
    tgt_d = mid_d if MID_MIN * entry <= mid_d < TARGET * entry else TARGET * entry
    target = entry + tgt_d if long_side else entry - tgt_d
    log(f"[{name}] SIGNAL {sig['side'].upper()} size {size} | entry ~{entry:.2f} | stop {stop:.2f} (${risk*size:.0f}) | target {target:.2f} (${tgt_d*size:.0f})")
    if DRY_RUN:
        log(f"[{name}] DRY_RUN: order not sent.")
        return
    idem = f"bb-{mk}-{bar['t']}"[:128]
    body = {"type": "market", "account_id": acc_id, "market_id": mk, "side": sig["side"], "size": size,
            "expected_price": round(entry, 2), "leverage": max_lev, "margin_mode": "isolated",
            "slippage_tolerance_bps": 30, "stop_loss_price": round(stop, 2),
            "take_profit_price": round(target, 2), "client_order_id": idem}
    o = mfp("POST", "/orders", body, idem=idem).get("data", {})
    log(f"[{name}] ORDER SENT id={o.get('id')} status={o.get('status')} fill={o.get('fill_price')}")


def main(first=True):
    if not KEY.startswith("fp_test_"):
        raise SystemExit("MFP_TEST_KEY missing or not a sandbox (fp_test_) key. Refusing to run.")
    log(f"Start | DRY_RUN={DRY_RUN} | windows_only={WINDOWS} | markets={','.join(ONLY)}")
    accs = [a for a in mfp("GET", "/accounts")["data"] if a.get("id") == ACCOUNT_ID]
    if not accs:
        raise SystemExit(f"Sandbox account {ACCOUNT_ID} not found for this key.")
    acc_id = ACCOUNT_ID
    log(f"Account {acc_id} | {accs[0].get('name')} | balance {accs[0].get('balance')}")
    info = {m.get("market_id"): m for m in mfp("GET", "/markets")["data"]}
    positions = mfp("GET", f"/positions?account_id={acc_id}")["data"]
    orders = mfp("GET", f"/orders?account_id={acc_id}&status=working")["data"]
    if first:
        try:
            for p in mfp("GET", f"/positions?account_id={acc_id}&status=closed&limit=5")["data"]:
                log(f"History: {p.get('market_id')} {p.get('side')} {p.get('size')} entry {p.get('entry_price')} "
                    f"pnl {p.get('realized_pnl')}")
            log(f"Orders sent by this bot on record: {len(bot_orders(acc_id))}")
        except Exception as e:
            log(f"History read failed: {e}")
    stopped = None
    for name in ONLY:
        if name not in MARKETS:
            continue
        mk, hl_coin = MARKETS[name]
        try:
            pos = [p for p in positions if p.get("market_id") == mk and str(p.get("status", "open")) == "open"]
            if pos:
                manage(name, pos[0], acc_id, hl_coin, orders)
                continue
            if WINDOWS and not in_windows():
                log(f"[{name}] Outside trading windows.")
                continue
            if stopped is None:
                stopped = lost_today(acc_id)
            if stopped:
                log(f"[{name}] A losing trade already happened today. No new trades.")
                continue
            m = info.get(mk, {})
            try_entry(name, mk, acc_id, hl_coin, float(m.get("size_step") or 0.001),
                      min(MAX_LEV, int(m.get("max_leverage") or MAX_LEV)))
        except Exception as e:
            log(f"[{name}] ERROR: {e}")


if __name__ == "__main__":
    # GitHub only starts scheduled runs about once an hour, so each run keeps watching
    # for LOOP_MINUTES, checking every minute. Signals are never missed between runs.
    loop_min = float(os.environ.get("LOOP_MINUTES", "0") or 0)
    t0, first = time.time(), True
    while True:
        try:
            main(first)
        except SystemExit as e:
            log(str(e))
            sys.exit(1 if "Refusing" in str(e) or "not found" in str(e) else 0)
        except Exception as e:
            log(f"Run error: {e}")
        first = False
        if time.time() - t0 + 60 > loop_min * 60:
            break
        time.sleep(60)
