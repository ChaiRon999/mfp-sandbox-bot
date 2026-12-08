"""
MFP Sandbox Bot - Momentum Sequence (5m) on NAS100, BTC, Gold and Silver (Gold uses 3 candles).
(c) Chai.Ron_999 - strategy logic adapted from "Momentum Sequence Strategy [Herman]" (MPL 2.0)

Setup (checked on every CLOSED 5m candle):
  LONG : a red "main" candle, then 5 green candles in a row, each closing higher than the one before,
         none of them trading below the main candle's low.
  SHORT: the mirror image (green main candle, 5 red candles, each closing lower, none above its high).
Exits: stop at the main candle's low (long) / high (short), target at 1.5R.
       NAS100 and Gold: half the position is closed at +60 NAS points (0.2247%), then the stop goes to entry.
       Gold also needs sequence volume >= 1.5x the 20-candle average.
       All markets: if price gets 90% of the way to the target and a minute later has not hit it, close.
       BTC and Silver: once a trade is +1R, the stop moves to lock +0.5R (LOCK_AT_R / LOCK_R).
Size: fixed dollar risk per trade (RISK_USD), so a wide stop means a smaller position.

Signals use Hyperliquid candles (free data). Stop and target are shifted onto the live MFP price.

Safety:
  - Only an fp_test_ key on the SANDBOX host. A sandbox key cannot reach real accounts.
  - Locked to API Sandbox 2. DRY_RUN=true (default) only logs.
  - One position per market, stops for the day after MAX_LOSSES bot losses, idempotency keys
    prevent double entries. Your manual trades are ignored by the loss counter.
"""
import json, os, sys, time, urllib.request, urllib.error, urllib.parse
from datetime import datetime, timezone, timedelta

API     = "https://sandbox.myfundedperpetuals.com/v1"
HL      = "https://api.hyperliquid.xyz/info"
KEY     = os.environ.get("MFP_TEST_KEY", "").strip()
DRY_RUN = os.environ.get("DRY_RUN", "true").strip().lower() != "false"
WINDOWS = os.environ.get("WINDOWS_ONLY", "false").strip().lower() == "true"
ACCOUNT_ID = os.environ.get("MFP_ACCOUNT_ID", "").strip() or "jh7czv60bxgzd84yxyexrv8x2h8khr1f"   # API Sandbox 2
ONLY = [s.strip().upper() for s in (os.environ.get("MARKETS", "") or "NAS100,BTC,GOLD,SILVER").split(",") if s.strip()]

# name -> (MFP market_id, Hyperliquid candle coin)
MARKETS = {
    "NAS100": ("composite|XYZ100", "xyz:XYZ100"),
    "SP500":  ("hyperliquid|xyz:SP500", "xyz:SP500"),
    "GOLD":   ("binance|XAUUSDT", "xyz:GOLD"),
    "SILVER": ("binance|XAGUSDT", "xyz:SILVER"),
    "BTC":    ("binance|BTCUSDT", "BTC"),
}

TF          = "5m"
FOLLOWING   = int(os.environ.get("FOLLOWING_CANDLES", "") or 5)   # candles after the main candle (default)
# Per-market override (from the backtest): Gold works with 3 candles, not 5.
FOLLOWING_BY_MARKET = {} if os.environ.get("FOLLOWING_CANDLES") else {"GOLD": 3}
TP_R        = float(os.environ.get("TP_R", "") or 1.5)            # target in R
LONGS, SHORTS = True, True
RISK_USD    = float(os.environ.get("RISK_USD", "") or 100)        # $ lost if the stop is hit
MAX_NOTIONAL = 100000.0                                       # never a position bigger than this
MAX_LOSSES  = int(os.environ.get("MAX_LOSSES", "") or 2)          # bot losses per day before it stops
MAX_LEV     = 10
LOCK_AT_R   = float(os.environ.get("LOCK_AT_R", "") or 1.0)   # when profit reaches this many R...
LOCK_R      = float(os.environ.get("LOCK_R", "") or 0.5)      # ...move the stop to lock this many R
# Markets that take HALF the position off early (60 NAS points = 0.2247% of price), then move the
# stop to entry. The other half keeps running to the 1.5R target. Other markets use the lock above.
PARTIAL_AT = {"NAS100": 0.002247, "GOLD": 0.002247}
# Volume filter (from the backtest): Gold only takes setups whose 3 sequence candles average at least
# 1.5x the volume of the 20 candles before the main candle.
VOLUME_MIN = {"GOLD": 1.5}
# Near-miss exit (from the backtest): if price got NEAR_MISS of the way to the target and a minute
# later the target still was not hit, close the whole remaining position at market.
NEAR_MISS = float(os.environ.get("NEAR_MISS", "") or 0.9)
SIGNAL_MAX_AGE_MIN = 6
TZ_IL = timezone(timedelta(hours=2))
# Red-folder news: no trading from NEWS_BEFORE minutes before to NEWS_AFTER minutes after
# a high-impact event (prop rule: 2 min). A 1-minute safety margin is added on each side,
# because the bot checks once a minute. Calendar: ForexFactory weekly feed.
NEWS_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
NEWS_BEFORE = float(os.environ.get("NEWS_BEFORE", "") or 2) + 1
NEWS_AFTER = float(os.environ.get("NEWS_AFTER", "") or 2) + 1
NEWS_CCY = [c.strip().upper() for c in (os.environ.get("NEWS_CURRENCIES", "") or "USD").split(",") if c.strip()]
_news = {"t": 0, "events": None}
# MFP GET rate limits (enforced from 2026-12-10 05:00 UTC): sandbox 60 GET / rolling hour per MFP account,
# SHARED by all bots and keys. POST/PUT/PATCH/DELETE (orders, closes, stop moves) are not counted.
# Each bot gets its own slice of that budget (GET_BUDGET per hour) and caches GET results.
GET_BUDGET = int(os.environ.get("GET_BUDGET", "") or 28)
_get_times, _cache, _warned = [], {}, set()
_rl = {"until": 0.0}


class RateLimited(Exception):
    pass


def log(*a):
    print(datetime.now(TZ_IL).strftime("%Y-%m-%d %H:%M:%S IL"), *a, flush=True)


def mfp(method, path, body=None, idem=None):
    if method == "GET":
        now = time.time()
        if now < _rl["until"]:
            raise RateLimited(f"MFP asked us to wait ({_rl['until'] - now:.0f}s left)")
        while _get_times and now - _get_times[0] > 3600:
            _get_times.pop(0)
        if len(_get_times) >= GET_BUDGET:
            raise RateLimited(f"own GET budget reached ({GET_BUDGET}/hour)")
        _get_times.append(now)
    req = urllib.request.Request(API + path, method=method)
    req.add_header("Authorization", "Bearer " + KEY)
    req.add_header("Content-Type", "application/json")
    if idem:
        req.add_header("Idempotency-Key", idem)
    data = json.dumps(body).encode() if body is not None else None
    try:
        with urllib.request.urlopen(req, data=data, timeout=30) as r:
            warn = r.headers.get("X-RateLimit-Warning")
            base = path.split("?")[0]
            if warn and base not in _warned:
                _warned.add(base)
                log(f"MFP rate-limit WARNING on GET {base}: {warn}")
            return json.load(r)
    except urllib.error.HTTPError as e:
        if e.code == 429:
            ra = e.headers.get("Retry-After") or "60"
            try:
                secs = float(ra)
            except ValueError:
                secs = 60.0
            _rl["until"] = time.time() + secs + 1
            log(f"MFP {method} {path.split('?')[0]} -> 429 rate limited. Waiting {secs:.0f}s before any GET.")
            raise RateLimited("429")
        log(f"MFP {method} {path} -> HTTP {e.code}: {e.read().decode(errors='replace')[:600]}")
        raise


def get_cached(path, ttl):
    """GET with a cache: re-uses the last answer for `ttl` seconds. If rate-limited, returns the stale copy."""
    now, hit = time.time(), _cache.get(path)
    if hit and now - hit[0] < ttl:
        return hit[1]
    try:
        d = mfp("GET", path)["data"]
    except RateLimited:
        if hit:
            return hit[1]
        raise
    _cache[path] = (now, d)
    return d


def cache_age(path):
    hit = _cache.get(path)
    return time.time() - hit[0] if hit else 1e9


def invalidate(prefix):
    for k in list(_cache):
        if k.startswith(prefix):
            del _cache[k]


STREAM = {"s": None}


def start_stream():
    """Open the MFP account WebSocket (positions + working orders pushed live). Falls back to REST if it fails."""
    try:
        import stream
        st = stream.AccountStream(KEY, log)
        if st.wait_ready(20):
            log("Account stream ready: positions and orders now come live (no GET polling).")
        else:
            log("Account stream not ready yet; using cached REST until it is.")
        STREAM["s"] = st
    except Exception as e:
        log(f"Account stream unavailable ({e}); using cached REST.")


def live_positions(acc_id, ttl):
    st = STREAM["s"]
    if st and st.fresh():
        return st.open_positions(acc_id)
    return get_cached(f"/positions?account_id={acc_id}", ttl)


def live_orders(acc_id, ttl):
    st = STREAM["s"]
    if st and st.fresh():
        return st.working_orders(acc_id)
    return get_cached(f"/orders?account_id={acc_id}&status=working", ttl)


def hl_price(coin):
    c, last = candles(coin, "1m", 3)
    return last


def q(market_id):
    return urllib.parse.quote(market_id, safe="")


def candles(coin, interval, n):
    now = int(time.time() * 1000)
    ms = {"1m": 60000, "5m": 300000, "15m": 900000, "1h": 3600000}[interval]
    body = {"type": "candleSnapshot", "req": {"coin": coin, "interval": interval,
            "startTime": now - n * ms, "endTime": now}}
    req = urllib.request.Request(HL, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        rows = json.load(r)
    out = [{"t": c["t"], "T": c["T"], "o": float(c["o"]), "h": float(c["h"]),
            "l": float(c["l"]), "c": float(c["c"]), "v": float(c.get("v") or 0)} for c in rows]
    return [c for c in out if c["T"] < now], (out[-1]["c"] if out else None)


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
        rows = get_cached(f"/orders?account_id={acc_id}&limit=100", 900)
    except Exception:
        return []
    out = []
    for o in rows:
        cid = str(o.get("client_order_id") or "")
        if cid.startswith(("bb-", "ms-")):
            out.append((o.get("market_id"), ts_ms(o.get("created_at") or o.get("submitted_at"))))
    return out


def losses_today(acc_id):
    """Number of trades OPENED BY THIS BOT that closed at a loss today. Manual trades are ignored."""
    start = datetime.now(TZ_IL).replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000
    mine = bot_orders(acc_id)
    if not mine:
        return 0
    try:
        closed = get_cached(f"/positions?account_id={acc_id}&status=closed&limit=50", 900)
    except Exception:
        return 0
    n = 0
    for p in closed:
        c, o = ts_ms(p.get("closed_at")), ts_ms(p.get("opened_at") or p.get("created_at"))
        if not c or c < start or float(p.get("realized_pnl") or 0) >= 0 or not o:
            continue
        if any(mk == p.get("market_id") and t and abs(o - t) < 180000 for mk, t in mine):
            n += 1
    return n


def news_events():
    """High-impact events this week (cached for an hour). Returns list of (ms, title, currency)."""
    if _news["events"] is not None and time.time() - _news["t"] < 3600:
        return _news["events"]
    try:
        req = urllib.request.Request(NEWS_URL, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=20) as r:
            rows = json.load(r)
        ev = []
        for e in rows:
            if str(e.get("impact", "")).lower() != "high" or str(e.get("country", "")).upper() not in NEWS_CCY:
                continue
            t = ts_ms(e.get("date"))
            if t:
                ev.append((t, e.get("title", "?"), e.get("country", "")))
        _news.update(t=time.time(), events=sorted(ev))
        log(f"News calendar: {len(ev)} red-folder {','.join(NEWS_CCY)} events this week.")
    except Exception as e:
        if _news["events"] is None:
            log(f"WARNING: news calendar unavailable ({e}). Trading without the news block.")
            _news.update(t=time.time() - 3000, events=[])
    return _news["events"]


def news_block():
    """(title, event time) if we are inside a news window now, else None."""
    now = time.time() * 1000
    for t, title, ccy in news_events():
        if t - NEWS_BEFORE * 60000 <= now <= t + NEWS_AFTER * 60000:
            return f"{ccy} {title} at {datetime.fromtimestamp(t / 1000, TZ_IL).strftime('%H:%M')}"
    return None


def in_windows():
    t = datetime.now(TZ_IL)
    m = t.hour * 60 + t.minute
    return (18 * 60 + 30 <= m < 23 * 60) or (60 <= m < 3 * 60 + 30)


def signal(c, n=None):
    """Momentum Sequence on the last closed candles. Returns dict or None."""
    n = n or FOLLOWING
    if len(c) < n + 1:
        return None
    main, seq = c[-n - 1], c[-n:]
    rising = all(seq[k]["c"] > seq[k - 1]["c"] for k in range(1, n))
    falling = all(seq[k]["c"] < seq[k - 1]["c"] for k in range(1, n))
    if LONGS and main["c"] < main["o"] and rising and all(b["c"] > b["o"] and b["l"] > main["l"] for b in seq):
        return {"side": "buy", "bar": seq[-1], "stop": main["l"]}
    if SHORTS and main["c"] > main["o"] and falling and all(b["c"] < b["o"] and b["h"] < main["h"] for b in seq):
        return {"side": "sell", "bar": seq[-1], "stop": main["h"]}
    return None


def exits(pos, orders, price):
    long_side = pos["side"] == "long"
    mine = [o for o in orders if o.get("market_id") == pos["market_id"] and num(o, "trigger_price", "price")]
    stop = tgt = None
    for o in mine:
        px = num(o, "trigger_price", "price")
        if (long_side and px < price) or ((not long_side) and px > price):
            stop = (o, px)
        else:
            tgt = (o, px)
    return mine, stop, tgt


def move_stop(name, pos, mine, stop, new, size, why):
    log(f"[{name}] MOVE STOP {stop[1]:.2f} -> {new:.2f} ({why})")
    if DRY_RUN:
        log(f"[{name}] DRY_RUN: not sending.")
        return
    body = {"expected_position_size": size,
            "expected_orders": [{"order_id": o["id"], "price": num(o, "trigger_price", "price"),
                                 "size": num(o, "size") or size} for o in mine],
            "operations": [{"kind": "modify", "order_id": stop[0]["id"], "price": new}]}
    mfp("PUT", f"/positions/{pos['id']}/exit-orders", body)
    log(f"[{name}] Stop moved. This trade can no longer lose.")


def entry_size(history, market_id):
    """Size of the bot's latest entry order on this market (to know if half was already taken)."""
    best = None
    for o in history:
        if o.get("market_id") == market_id and str(o.get("client_order_id") or "").startswith("ms-"):
            t = ts_ms(o.get("created_at") or o.get("submitted_at")) or 0
            if best is None or t > best[0]:
                best = (t, num(o, "filled_size", "size"))
    return best[1] if best else None


def near_miss(name, pos, entry, price, tgt_px, hl_coin):
    """True if price came NEAR_MISS of the way to the target at least a minute ago (target not hit)."""
    opened = ts_ms(pos.get("opened_at") or pos.get("created_at"))
    if not opened:
        return False
    now = time.time() * 1000
    mins = int((now - opened) / 60000) + 2
    if mins < 2:
        return False
    c1, hl_last = candles(hl_coin, "1m", min(mins, 1500))
    c1 = [c for c in c1 if c["T"] >= opened]
    if not c1 or not hl_last:
        return False
    off = price - hl_last                       # feed -> MFP offset
    long_side = pos["side"] == "long"
    dist = abs(tgt_px - entry)
    for c in c1:
        fav = (c["h"] + off - entry) if long_side else (entry - (c["l"] + off))
        if fav >= NEAR_MISS * dist:
            if now - c["T"] >= 60000:
                log(f"[{name}] Price got {fav/dist*100:.0f}% of the way to the target and turned back.")
                return True
            return False
    return False


def manage(name, pos, orders, history, acc_id, hl_coin):
    long_side = pos["side"] == "long"
    entry, size = float(pos["entry_price"]), float(pos["size"])
    hl_now = hl_price(hl_coin)
    okey = "off-" + pos["id"]
    if okey not in _cache or time.time() - _cache[okey][0] > 1800:
        try:
            _cache[okey] = (time.time(), quote(pos["market_id"], "sell" if long_side else "buy", size) - hl_now)
        except RateLimited:
            _cache.setdefault(okey, (0, 0.0))
    price = hl_now + _cache[okey][1]          # MFP price estimated from the free Hyperliquid feed
    mine, stop, tgt = exits(pos, orders, price)
    pnl = ((price - entry) if long_side else (entry - price)) * size
    log(f"[{name}] OPEN {pos['side']} {size} @ {entry:.2f} | now {price:.2f} | P/L ${pnl:+.0f} | "
        f"stop {stop[1] if stop else 'NONE'} | target {tgt[1] if tgt else 'NONE'}")
    if not stop or not tgt:
        return
    if NEAR_MISS < 1 and near_miss(name, pos, entry, price, tgt[1], hl_coin):
        log(f"[{name}] NEAR-MISS EXIT: closing {size} at ~{price:.2f} (P/L ${pnl:+.0f})")
        if DRY_RUN:
            log(f"[{name}] DRY_RUN: not sending.")
            return
        idem = f"near-{pos['id']}"[:128]
        mfp("POST", f"/positions/{pos['id']}/close", {"type": "market", "client_order_id": idem}, idem=idem)
        log(f"[{name}] Position closed.")
        invalidate("/positions")
        return
    gain = (price - entry) if long_side else (entry - price)
    stop_at_be = (stop[1] >= entry) if long_side else (stop[1] <= entry)

    if name in PARTIAL_AT:
        orig = entry_size(history, pos["market_id"])
        half_done = orig is not None and size < orig * 0.75
        if half_done:
            if not stop_at_be:
                move_stop(name, pos, mine, stop, round(entry, 2), size, "half already taken -> break-even")
            return
        if gain < PARTIAL_AT[name] * entry:
            return
        m = get_cached("/markets", 3600)
        step = next((float(x.get("size_step") or 0.001) for x in m if x.get("market_id") == pos["market_id"]), 0.001)
        half = round(int((size / 2) / step) * step, 6)
        if half <= 0:
            return
        log(f"[{name}] +{gain:.2f} reached: TAKE HALF ({half} of {size}) at ~{price:.2f} = ${gain*half:+.0f}")
        if DRY_RUN:
            log(f"[{name}] DRY_RUN: not sending.")
            return
        idem = f"half-{pos['id']}"[:128]
        mfp("POST", f"/positions/{pos['id']}/close", {"type": "market", "size": half, "client_order_id": idem}, idem=idem)
        log(f"[{name}] Half closed.")
        time.sleep(2)
        invalidate("/positions"); invalidate("/orders")
        fresh = [p for p in live_positions(acc_id, 0) if p.get("id") == pos["id"]]
        if not fresh:
            return
        pos = fresh[0]
        size = float(pos["size"])
        orders = live_orders(acc_id, 0)
        mine, stop, tgt = exits(pos, orders, price)
        if stop:
            move_stop(name, pos, mine, stop, round(entry, 2), size, "after half -> break-even")
        return

    r = abs(tgt[1] - entry) / TP_R
    if r <= 0:
        return
    lock = entry + LOCK_R * r if long_side else entry - LOCK_R * r
    already = (stop[1] >= lock - 1e-9) if long_side else (stop[1] <= lock + 1e-9)
    if gain / r < LOCK_AT_R or already:
        return
    move_stop(name, pos, mine, stop, round(lock, 2), size,
              f"+{gain/r:.2f}R reached, locks +{LOCK_R}R = ${LOCK_R*r*size:.0f}")


def try_entry(name, mk, acc_id, hl_coin, size_step, min_size, max_lev):
    n = FOLLOWING_BY_MARKET.get(name, FOLLOWING)
    c, hl_last = candles(hl_coin, TF, n + 40)
    sig = signal(c, n)
    if not sig:
        log(f"[{name}] No setup.")
        return
    if name in VOLUME_MIN and len(c) >= n + 21:
        base = c[-n - 21:-n - 1]
        avg = sum(b["v"] for b in base) / len(base)
        seqv = sum(b["v"] for b in c[-n:]) / n
        if avg <= 0 or seqv < VOLUME_MIN[name] * avg:
            log(f"[{name}] Setup {sig['side']} skipped: volume {seqv:.0f} < {VOLUME_MIN[name]}x average {avg:.0f}.")
            return
    age = (time.time() * 1000 - sig["bar"]["T"]) / 60000
    if age > SIGNAL_MAX_AGE_MIN:
        log(f"[{name}] Setup is {age:.0f} min old. Skipped.")
        return
    # Only now (a real setup) spend GET requests: fresh position check + today's losses.
    pos_path = f"/positions?account_id={acc_id}"
    if any(p.get("market_id") == mk and str(p.get("status", "open")) == "open" for p in live_positions(acc_id, 60)):
        log(f"[{name}] Setup found, but a position is already open on this market.")
        return
    losses = losses_today(acc_id)
    if losses >= MAX_LOSSES:
        log(f"[{name}] Setup found, but {losses} bot losses today. No new trades until tomorrow.")
        return
    long_side = sig["side"] == "buy"
    probe = round(max(min_size, size_step), 6)
    entry = quote(mk, sig["side"], probe)
    off = entry - hl_last
    stop = sig["stop"] + off
    risk = (entry - stop) if long_side else (stop - entry)
    if risk <= 0:
        log(f"[{name}] Setup {sig['side']} skipped: price already past the stop.")
        return
    size = min(RISK_USD / risk, MAX_NOTIONAL / entry)
    size = round(int(size / size_step) * size_step, 6)
    if size < min_size:
        log(f"[{name}] Setup {sig['side']} skipped: size too small.")
        return
    target = entry + risk * TP_R if long_side else entry - risk * TP_R
    log(f"[{name}] SETUP {sig['side'].upper()} size {size} | entry ~{entry:.2f} | stop {stop:.2f} "
        f"(${risk*size:.0f}) | target {target:.2f} (${risk*TP_R*size:.0f})")
    if DRY_RUN:
        log(f"[{name}] DRY_RUN: order not sent.")
        return
    idem = f"ms-{mk}-{sig['bar']['t']}"[:128]
    body = {"type": "market", "account_id": acc_id, "market_id": mk, "side": sig["side"], "size": size,
            "expected_price": round(entry, 2), "leverage": max_lev, "margin_mode": "isolated",
            "slippage_tolerance_bps": 30, "stop_loss_price": round(stop, 2),
            "take_profit_price": round(target, 2), "client_order_id": idem}
    o = mfp("POST", "/orders", body, idem=idem).get("data", {})
    log(f"[{name}] ORDER SENT id={o.get('id')} status={o.get('status')} fill={o.get('fill_price')}")
    invalidate("/positions"); invalidate("/orders")


def main(first=True):
    if not KEY.startswith("fp_test_"):
        raise SystemExit("MFP_TEST_KEY missing or not a sandbox (fp_test_) key. Refusing to run.")
    accs = [a for a in get_cached("/accounts", 3600) if a.get("id") == ACCOUNT_ID]
    if not accs:
        raise SystemExit(f"Sandbox account {ACCOUNT_ID} not found for this key.")
    acc_id = ACCOUNT_ID
    if first:
        log(f"Start | Momentum Sequence {TF} N={FOLLOWING} TP={TP_R}R lock +{LOCK_R}R at +{LOCK_AT_R}R risk=${RISK_USD:.0f} | DRY_RUN={DRY_RUN} | markets={','.join(ONLY)}")
        log(f"Account {acc_id} | {accs[0].get('name')} | balance {accs[0].get('balance')}")
    blocked = news_block()
    if blocked:
        log(f"NEWS WINDOW ({blocked}): no new trades and no stop/close actions right now.")
        return
    info = {m.get("market_id"): m for m in get_cached("/markets", 3600)}
    pos_path = f"/positions?account_id={acc_id}"
    # positions: refreshed every 5 min while a trade is open, every 10 min otherwise (fresh check before any entry)
    positions = live_positions(acc_id, 300 if _cache.get("had_open", (0, False))[1] else 600)
    open_now = [p for p in positions if str(p.get("status", "open")) == "open"]
    _cache["had_open"] = (0, bool(open_now))
    orders = live_orders(acc_id, 300) if open_now else []
    history = None
    for name in ONLY:
        if name not in MARKETS:
            continue
        mk, hl_coin = MARKETS[name]
        try:
            pos = [p for p in positions if p.get("market_id") == mk and str(p.get("status", "open")) == "open"]
            if pos:
                if history is None:
                    try:
                        history = get_cached(f"/orders?account_id={acc_id}&limit=100", 900)
                    except Exception:
                        history = []
                manage(name, pos[0], orders, history, acc_id, hl_coin)
                continue
            if WINDOWS and not in_windows():
                continue
            m = info.get(mk, {})
            step = float(m.get("size_step") or 0.001)
            try_entry(name, mk, acc_id, hl_coin, step, float(m.get("min_size") or step),
                      min(MAX_LEV, int(m.get("max_leverage") or MAX_LEV)))
        except RateLimited as e:
            log(f"[{name}] Skipped this minute: {e}")
        except Exception as e:
            log(f"[{name}] ERROR: {e}")
            if "404" in str(e) or "not found" in str(e).lower():
                invalidate("/positions"); invalidate("/orders")


if __name__ == "__main__":
    # GitHub starts scheduled runs about once an hour, so each run keeps watching
    # for LOOP_MINUTES, checking every minute.
    loop_min = float(os.environ.get("LOOP_MINUTES", "0") or 0)
    if KEY.startswith("fp_test_"):
        start_stream()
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
