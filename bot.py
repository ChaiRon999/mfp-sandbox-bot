"""
MFP Sandbox Bot - Bollinger reversal on NAS100 (15m), 1 micro.
(c) Chai.Ron_999

Runs once per call (GitHub Actions calls it every 5 minutes):
  1. If a NAS100 position is open: move the stop to break-even at +30 points, then trail it
     behind 5m swing lows (long) / highs (short).
  2. If flat: check the last CLOSED 15m candle for a Bollinger reversal signal and, if valid,
     open 1 micro with stop + target attached.

Safety:
  - Uses only an fp_test_ key on the SANDBOX host. A sandbox key cannot reach real accounts.
  - DRY_RUN=true (default) only logs what it would do. Set the repo variable DRY_RUN=false to trade.
  - One position at a time, stop for the day after a loss, idempotency keys prevent double entries.
"""
import json, os, sys, time, uuid, urllib.request, urllib.error
from datetime import datetime, timezone, timedelta

# ---------------- settings ----------------
API        = "https://sandbox.myfundedperpetuals.com/v1"
HL         = "https://api.hyperliquid.xyz/info"
HL_COIN    = "xyz:XYZ100"
KEY        = os.environ.get("MFP_TEST_KEY", "").strip()
DRY_RUN    = os.environ.get("DRY_RUN", "true").strip().lower() != "false"
WINDOWS    = os.environ.get("WINDOWS_ONLY", "false").strip().lower() == "true"
ACCOUNT_ID = os.environ.get("MFP_ACCOUNT_ID", "").strip()

SIZE       = 2.0      # units (1 MNQ = 2 units, $2 per point)
LEVERAGE   = 10       # NAS100 composite allows up to 12x
BB_LEN     = 14
BB_MULT    = 2.0
STOP_BUF   = 2.0      # points beyond the signal candle's wick
MAX_RISK   = 30.0     # skip the trade if the stop would be farther than this (points)
MIN_RISK   = 10.0     # never place the stop closer than this (points)
TARGET     = 60.0     # points
MID_MIN    = 30.0     # use the middle band as target only if it is at least this far
BE_TRIGGER = 30.0     # move stop to break-even at +30 points
BE_PAD     = 1.0      # break-even stop = entry + 1 point (covers fees)
TRAIL_BUF  = 2.0      # points beyond the 5m swing
SIGNAL_MAX_AGE_MIN = 20  # ignore signals older than this (late runs, weekends)
TZ_IL = timezone(timedelta(hours=2))   # Israel winter time


def log(*a):
    print(datetime.now(TZ_IL).strftime("%Y-%m-%d %H:%M:%S IL"), *a, flush=True)


# ---------------- HTTP helpers ----------------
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
        txt = e.read().decode(errors="replace")
        log(f"MFP {method} {path} -> HTTP {e.code}: {txt[:600]}")
        raise


def candles(interval, n):
    now = int(time.time() * 1000)
    ms = {"5m": 300000, "15m": 900000, "1m": 60000}[interval]
    body = {"type": "candleSnapshot", "req": {"coin": HL_COIN, "interval": interval,
            "startTime": now - n * ms, "endTime": now}}
    req = urllib.request.Request(HL, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        rows = json.load(r)
    out = [{"t": c["t"], "T": c["T"], "o": float(c["o"]), "h": float(c["h"]),
            "l": float(c["l"]), "c": float(c["c"])} for c in rows]
    closed = [c for c in out if c["T"] < now]   # drop the candle still forming
    return closed, out[-1]["c"] if out else None


# ---------------- strategy helpers ----------------
def bollinger(closes):
    w = closes[-BB_LEN:]
    m = sum(w) / BB_LEN
    sd = (sum((x - m) ** 2 for x in w) / BB_LEN) ** 0.5
    return m - BB_MULT * sd, m, m + BB_MULT * sd


def signal(c15):
    """Bollinger + RSI(1) reversal on the last closed 15m candle (same rules as the backtest)."""
    if len(c15) < BB_LEN + 3:
        return None
    closes = [c["c"] for c in c15]
    lo0, mid0, up0 = bollinger(closes)
    lo1, _, up1 = bollinger(closes[:-1])
    c0, c1, c2 = closes[-1], closes[-2], closes[-3]
    last = c15[-1]
    rsi_up = c0 > c1 and c1 < c2      # RSI(1) crosses above 50
    rsi_dn = c0 < c1 and c1 > c2      # RSI(1) crosses below 50
    if rsi_up and c1 < lo1 and c0 > lo0:
        return {"side": "buy", "bar": last, "mid": mid0}
    if rsi_dn and c1 > up1 and c0 < up0:
        return {"side": "sell", "bar": last, "mid": mid0}
    return None


def swing(c5, long_side):
    """Most recent confirmed 5m swing low (long) / high (short), 2 bars each side."""
    for i in range(len(c5) - 3, 1, -1):
        if long_side:
            v = c5[i]["l"]
            if v < c5[i - 1]["l"] and v < c5[i - 2]["l"] and v < c5[i + 1]["l"] and v < c5[i + 2]["l"]:
                return v
        else:
            v = c5[i]["h"]
            if v > c5[i - 1]["h"] and v > c5[i - 2]["h"] and v > c5[i + 1]["h"] and v > c5[i + 2]["h"]:
                return v
    return None


def in_windows():
    t = datetime.now(TZ_IL)
    m = t.hour * 60 + t.minute
    return (18 * 60 + 30 <= m < 23 * 60) or (60 <= m < 3 * 60 + 30)


# ---------------- account helpers ----------------
def pick_account():
    accs = mfp("GET", "/accounts")["data"]
    for a in accs:
        log(f"sandbox account {a.get('id')} | {a.get('name') or a.get('product_name') or a.get('plan') or ''} | status {a.get('status')} | balance {a.get('balance')}")
    if ACCOUNT_ID:
        accs = [a for a in accs if a.get("id") == ACCOUNT_ID]
    accs = [a for a in accs if str(a.get("status", "")).lower() in ("active", "evaluation", "funded", "open")] or accs
    if not accs:
        raise SystemExit("No sandbox account found for this key.")
    return accs[0]


def nas_market():
    mk = mfp("GET", "/markets")["data"]
    for m in mk:
        mid = m.get("market_id") or m.get("id")
        if m.get("provider") == "composite" and m.get("coin") == "XYZ100":
            return mid
    for m in mk:
        mid = m.get("market_id") or m.get("id")
        if "XYZ100" in str(mid):
            return mid
    raise SystemExit("NAS100 market not found.")


def lost_today(acc_id):
    start = datetime.now(TZ_IL).replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000
    try:
        closed = mfp("GET", f"/positions?account_id={acc_id}&status=closed&limit=50")["data"]
    except Exception:
        return False
    for p in closed:
        ts = p.get("closed_at")
        if isinstance(ts, str):
            try:
                ts = datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp() * 1000
            except ValueError:
                ts = None
        if ts and ts >= start and float(p.get("realized_pnl") or 0) < 0:
            return True
    return False


def num(o, *keys):
    for k in keys:
        v = o.get(k)
        if v not in (None, ""):
            try:
                return float(v)
            except (TypeError, ValueError):
                pass
    return None


# ---------------- main ----------------
def manage(pos, acc_id, price):
    long_side = pos["side"] == "long"
    entry = float(pos["entry_price"])
    size = float(pos["size"])
    pts = (price - entry) if long_side else (entry - price)
    orders = mfp("GET", f"/orders?account_id={acc_id}&status=working")["data"]
    orders = [o for o in orders if o.get("market_id") == pos["market_id"]]
    stop = None
    for o in orders:
        px = num(o, "trigger_price", "price")
        if px is None:
            continue
        if (long_side and px < price) or ((not long_side) and px > price):
            stop = (o, px)
    log(f"OPEN {pos['side']} {size} @ {entry:.1f} | price {price:.1f} | P/L {pts:+.1f} pts | stop {stop[1] if stop else 'NONE'}")
    if not stop:
        log("WARNING: no working stop found on the open position.")
        return
    o, cur = stop
    new = None
    be = entry + BE_PAD if long_side else entry - BE_PAD
    at_be = (cur >= be) if long_side else (cur <= be)
    if not at_be and pts >= BE_TRIGGER:
        new = be
        why = "break-even"
    elif at_be:
        c5, _ = candles("5m", 60)
        sw = swing(c5, long_side)
        if sw is not None:
            cand = sw - TRAIL_BUF if long_side else sw + TRAIL_BUF
            if (long_side and cand > cur and cand < price) or ((not long_side) and cand < cur and cand > price):
                new = round(cand, 1)
                why = "trail behind 5m swing"
    if new is None:
        log("Stop unchanged.")
        return
    log(f"MOVE STOP {cur:.1f} -> {new:.1f} ({why})")
    if DRY_RUN:
        log("DRY_RUN: not sending.")
        return
    body = {"expected_position_size": size,
            "expected_orders": [{"order_id": oo["id"], "price": num(oo, "trigger_price", "price"),
                                 "size": num(oo, "size") or size} for oo in orders if num(oo, "trigger_price", "price")],
            "operations": [{"kind": "modify", "order_id": o["id"], "price": new}]}
    mfp("PUT", f"/positions/{pos['id']}/exit-orders", body)
    log("Stop moved.")


def main():
    if not KEY.startswith("fp_test_"):
        raise SystemExit("MFP_TEST_KEY missing or not a sandbox (fp_test_) key. Refusing to run.")
    log(f"Start | DRY_RUN={DRY_RUN} | windows_only={WINDOWS}")
    acc = pick_account()
    acc_id = acc["id"]
    market = nas_market()
    c15, price = candles("15m", 120)
    if price is None:
        raise SystemExit("No price data.")
    log(f"Account {acc_id} | market {market} | price {price:.1f}")

    pos = [p for p in mfp("GET", f"/positions?account_id={acc_id}")["data"]
           if p.get("market_id") == market and str(p.get("status", "open")) == "open"]
    if pos:
        manage(pos[0], acc_id, price)
        return

    if WINDOWS and not in_windows():
        log("Outside trading windows. No new trades.")
        return
    if lost_today(acc_id):
        log("A losing trade already happened today. Done for the day.")
        return

    sig = signal(c15)
    if not sig:
        log("No signal on the last closed 15m candle.")
        return
    age_min = (time.time() * 1000 - sig["bar"]["T"]) / 60000
    if age_min > SIGNAL_MAX_AGE_MIN:
        log(f"Signal is {age_min:.0f} min old. Skipped.")
        return

    bar, long_side = sig["bar"], sig["side"] == "buy"
    entry = price
    stop = bar["l"] - STOP_BUF if long_side else bar["h"] + STOP_BUF
    risk = (entry - stop) if long_side else (stop - entry)
    if risk > MAX_RISK:
        log(f"Signal {sig['side']} but stop would be {risk:.1f} pts away (> {MAX_RISK}). Skipped.")
        return
    if risk < MIN_RISK:
        stop = entry - MIN_RISK if long_side else entry + MIN_RISK
        risk = MIN_RISK
    mid_dist = (sig["mid"] - entry) if long_side else (entry - sig["mid"])
    tgt_dist = mid_dist if MID_MIN <= mid_dist < TARGET else TARGET
    target = entry + tgt_dist if long_side else entry - tgt_dist
    log(f"SIGNAL {sig['side'].upper()} | entry ~{entry:.1f} | stop {stop:.1f} ({risk:.1f} pts = ${risk*SIZE:.0f}) | target {target:.1f} ({tgt_dist:.1f} pts = ${tgt_dist*SIZE:.0f})")
    if DRY_RUN:
        log("DRY_RUN: order not sent.")
        return
    idem = f"bb-{market}-{bar['t']}"[:128]
    body = {"type": "market", "account_id": acc_id, "market_id": market, "side": sig["side"],
            "size": SIZE, "expected_price": round(entry, 2), "leverage": LEVERAGE,
            "margin_mode": "isolated", "slippage_tolerance_bps": 30,
            "stop_loss_price": round(stop, 1), "take_profit_price": round(target, 1),
            "client_order_id": idem}
    res = mfp("POST", "/orders", body, idem=idem)
    o = res.get("data", {})
    log(f"ORDER SENT id={o.get('id')} status={o.get('status')} fill={o.get('fill_price')}")


if __name__ == "__main__":
    try:
        main()
    except SystemExit as e:
        log(str(e))
        sys.exit(0 if "Refusing" not in str(e) else 1)
