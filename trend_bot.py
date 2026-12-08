"""
MFP Sandbox Trend Bot (API Sandbox 3, FP-24778958) - trend continuation on NAS100 (1-minute chart), with quality-based position size.
(c) Chai.Ron_999

Setup (checked on every CLOSED 1-minute candle, Hyperliquid xyz:XYZ100 data):
  Trend up   : EMA20 above EMA50, and EMA50 higher than 30 minutes ago.
  LONG       : the candle touches EMA50, takes out the lowest low of the previous 20 minutes,
               closes back above EMA50 as a green candle, and its lower wick is at least half the candle.
  SHORT      : the mirror image in a down trend.
Skip the trade (size 0) when:
  - the 15-minute trend points against the trade (15m EMA20 moved more than 0.1% the other way in 1 hour),
  - the market is quiet (average 1-minute range over 30 minutes below 0.0235% of price),
  - it is 04:00-06:00 Israel time.
Double size (2x risk) when the trade is STRONG:
  - the 15-minute trend points with the trade by 0.1%+ in 1 hour, or
  - price is 0.5%+ beyond the 15m EMA20 on the right side.
Exits: stop 50 points, target 150 points, and a market close after 240 minutes if neither was hit.

Second signal (SHORT only): Wyckoff upthrust in a down trend after a correction - see wyckoff_short().
  5-year backtest: 140 trades, 49% hit target, +30R, positive in all 5 years. Size 1x, same 50/150 exits.

5-year backtest (2022-2026, 1 bp per side): 894 trades, +126R with 1x/2x sizing, worst drawdown 36R,
4 of 5 years positive, longest losing streak 12. Win rate is about 40%: many small losses, fewer 3R wins.

Safety:
  - Only an fp_test_ key on the SANDBOX host. A sandbox key cannot reach real accounts.
  - Runs on API Sandbox 3 (FP-24778958) only. Refuses to run on API Sandbox 2 (that one belongs to the Momentum bot).
  - One position at a time, idempotency keys. No daily loss limit by default (set TC_MAX_LOSSES to add one).
  - Red-folder news: no new trades and no stop/close actions in the window (2 min + 1 min margin).
"""
import os, re, sys, time
from datetime import datetime

import bot as core   # shared helpers: MFP API, Hyperliquid candles, quotes, news calendar
from bot import log, mfp, candles, quote, ts_ms, num, news_block, TZ_IL, get_cached, invalidate, RateLimited, hl_price, live_positions, start_stream

DRY_RUN     = os.environ.get("TC_DRY_RUN", "false").strip().lower() != "false"
ACCOUNT_ID  = os.environ.get("TC_ACCOUNT_ID", "").strip()
SANDBOX2_ID = "jh7czv60bxgzd84yxyexrv8x2h8khr1f"
ACCOUNT_REF = "FP-24778958"   # API Sandbox 3
MARKET      = ("NAS100", "composite|XYZ100", "xyz:XYZ100")
RISK_USD    = float(os.environ.get("TC_RISK_USD", "") or 100)     # $ lost on a normal trade's stop
STRONG_MULT = float(os.environ.get("TC_STRONG_MULT", "") or 2)    # strong trades risk this many times more
STOP_PTS, TARGET_PTS, MAX_HOLD_MIN = 50.0, 150.0, 240
MAX_LOSSES  = int(os.environ.get("TC_MAX_LOSSES", "") or 0)   # 0 = no daily limit (test mode: see the real win rate)
MAX_NOTIONAL = 150000.0
MAX_LEV     = 10
EMA_SLOW, EMA_FAST, SLOPE_BARS, SWEEP_BARS, MIN_WICK = 50, 20, 30, 20, 0.5
HTF_AGAINST = 0.001      # 0.1% of price
HTF_STRONG  = 0.001
ABOVE_STRONG = 0.005     # 0.5% of price
QUIET_REL   = 0.000235   # average 1m range / price
SKIP_HOURS  = (4, 6)     # Israel time [04:00, 06:00)
PREFIX      = "tc-"


def ema(xs, n):
    a, out = 2 / (n + 1), []
    for x in xs:
        out.append(x if not out else a * x + (1 - a) * out[-1])
    return out


def find_account():
    accs = get_cached("/accounts", 3600)
    if ACCOUNT_ID:
        hit = [a for a in accs if a.get("id") == ACCOUNT_ID]
    else:
        # API Sandbox 3 (account number FP-24778958): match the number in any field, else the name
        hit = [a for a in accs if ACCOUNT_REF in [str(v) for v in a.values()]] or \
              [a for a in accs if re.search(r"sandbox\s*3\b", str(a.get("name", "")), re.I)]
    if len(hit) != 1:
        names = ", ".join(f"{a.get('name')} ({a.get('id')})" for a in accs)
        raise SystemExit(f"Sandbox 3 account ({ACCOUNT_REF}) not found (or more than one match). Accounts for this key: {names}. "
                         f"Set repo variable TC_ACCOUNT_ID to the right id.")
    if hit[0].get("id") == SANDBOX2_ID:
        raise SystemExit("Refusing: this account is API Sandbox 2, which belongs to the Momentum bot.")
    return hit[0]


def signal():
    """Returns a setup dict for the last closed 1m candle, or None (with the reason logged)."""
    c1, hl_last = candles(MARKET[2], "1m", 1500)
    c15, _ = candles(MARKET[2], "15m", 80)
    if len(c1) < 200 or len(c15) < 30 or not hl_last:
        log("Not enough candle data.")
        return None
    bar = c1[-1]
    if time.time() * 1000 - bar["T"] > 90000:
        log("Last 1m candle is stale; waiting.")
        return None
    closes = [b["c"] for b in c1]
    slow, fast = ema(closes, EMA_SLOW), ema(closes, EMA_FAST)
    e, slope = slow[-1], slow[-1] - slow[-1 - SLOPE_BARS]
    prev = c1[-1 - SWEEP_BARS:-1]
    rng = bar["h"] - bar["l"] + 1e-9
    side = None
    if fast[-1] > e and slope > 0 and bar["l"] <= e and bar["l"] < min(b["l"] for b in prev) \
            and bar["c"] > e and bar["c"] > bar["o"] and (min(bar["o"], bar["c"]) - bar["l"]) / rng >= MIN_WICK:
        side = 1
    elif fast[-1] < e and slope < 0 and bar["h"] >= e and bar["h"] > max(b["h"] for b in prev) \
            and bar["c"] < e and bar["c"] < bar["o"] and (bar["h"] - max(bar["o"], bar["c"])) / rng >= MIN_WICK:
        side = -1
    if side is None:
        return wyckoff_short(c1, c15, hl_last)
    if side is None:
        return None
    px = bar["c"]
    e15 = ema([b["c"] for b in c15], 20)
    htf = (e15[-1] - e15[-5]) * side            # 1-hour change of 15m EMA20, in the trade's direction
    above = (px - e15[-1]) * side
    trs = [max(b["h"] - b["l"], abs(b["h"] - a["c"]), abs(b["l"] - a["c"])) for a, b in zip(c1[-31:-1], c1[-30:])]
    vol_rel = sum(trs) / len(trs) / px
    hour = datetime.fromtimestamp(bar["T"] / 1000, TZ_IL).hour
    name = "LONG" if side == 1 else "SHORT"
    if htf < -HTF_AGAINST * px:
        log(f"Setup {name} skipped: 15m trend is against it ({htf:+.1f} pts in 1h).")
        return None
    if vol_rel < QUIET_REL:
        log(f"Setup {name} skipped: market too quiet ({vol_rel*100:.4f}% average range).")
        return None
    if SKIP_HOURS[0] <= hour < SKIP_HOURS[1]:
        log(f"Setup {name} skipped: 04:00-06:00 Israel time.")
        return None
    strong = htf >= HTF_STRONG * px or above >= ABOVE_STRONG * px
    why = (f"15m trend {htf:+.0f} pts/1h, {above:+.0f} pts from 15m EMA20")
    return {"side": side, "bar": bar, "strong": strong, "why": why, "hl_last": hl_last}


def wyckoff_short(c1, c15, hl_last):
    """Second signal - Wyckoff upthrust SHORT in a down trend after a correction (5/5 years positive in the test).
    Down trend : EMA50 below EMA200 now and 80 minutes ago, and the 15m EMA20 is falling.
    Correction : a 60-minute range (from 80 to 20 minutes ago) that sits above the low of the 2 hours before it
                 by at least half its height. Range height 4-12x the average 1-minute range.
    Upthrust   : in the last 20 minutes price poked above the range high (by 5-50% of the range height).
    Entry      : a red candle that closes back below the middle of the range (previous close was above it).
    Size 1x, stop 50 / target 150, no extra filters (that is how it was tested)."""
    if len(c1) < 420:
        return None
    closes = [b["c"] for b in c1]
    e50, e200 = ema(closes, 50), ema(closes, 200)
    e15 = ema([b["c"] for b in c15], 20)
    if not (e50[-1] < e200[-1] and e50[-81] < e200[-81] and e15[-1] - e15[-5] < 0):
        return None
    rng_bars = c1[-80:-20]
    rH, rL = max(b["h"] for b in rng_bars), min(b["l"] for b in rng_bars)
    ht = rH - rL
    trs = [max(b["h"] - b["l"], abs(b["h"] - a["c"]), abs(b["l"] - a["c"])) for a, b in zip(c1[-31:-1], c1[-30:])]
    a1 = sum(trs) / len(trs)
    if not (4 * a1 <= ht <= 12 * a1):
        return None
    prior_low = min(b["l"] for b in c1[-201:-80])
    if prior_low > rL - 0.5 * ht:
        return None
    sH = max(b["h"] for b in c1[-21:])
    if not (sH > rH + 0.05 * ht and sH - rH <= 0.5 * ht):
        return None
    mid = (rH + rL) / 2
    bar, prev = c1[-1], c1[-2]
    if not (bar["c"] < mid <= prev["c"] and bar["c"] < bar["o"]):
        return None
    why = f"WYCKOFF upthrust short: range {rL:.0f}-{rH:.0f}, upthrust to {sH:.0f}, closed below middle {mid:.0f}"
    return {"side": -1, "bar": bar, "strong": False, "why": why, "hl_last": hl_last, "kind": "wyckoff"}


def bot_losses_today(acc_id):
    start = datetime.now(TZ_IL).replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000
    try:
        rows = get_cached(f"/orders?account_id={acc_id}&limit=100", 900)
        closed = get_cached(f"/positions?account_id={acc_id}&status=closed&limit=50", 900)
    except Exception:
        return 0
    mine = [ts_ms(o.get("created_at") or o.get("submitted_at")) for o in rows
            if str(o.get("client_order_id") or "").startswith(PREFIX)]
    n = 0
    for p in closed:
        c, o = ts_ms(p.get("closed_at")), ts_ms(p.get("opened_at") or p.get("created_at"))
        if c and o and c >= start and float(p.get("realized_pnl") or 0) < 0 and p.get("market_id") == MARKET[1] \
                and any(t and abs(o - t) < 180000 for t in mine):
            n += 1
    return n


def is_mine(pos, acc_id):
    """True only if this position was opened by a trend-bot order (client id starts with 'tc-')."""
    opened = ts_ms(pos.get("opened_at") or pos.get("created_at"))
    try:
        rows = get_cached(f"/orders?account_id={acc_id}&limit=100", 3600)
    except Exception:
        return False
    return any(str(o.get("client_order_id") or "").startswith(PREFIX) and o.get("market_id") == MARKET[1]
               and opened and abs((ts_ms(o.get("created_at") or o.get("submitted_at")) or 0) - opened) < 180000
               for o in rows)


def manage(pos):
    long_side = pos["side"] == "long"
    entry, size = float(pos["entry_price"]), float(pos["size"])
    price = hl_price(MARKET[2])                 # free Hyperliquid price (close enough for the log)
    pnl = ((price - entry) if long_side else (entry - price)) * size
    opened = ts_ms(pos.get("opened_at") or pos.get("created_at")) or time.time() * 1000
    mins = (time.time() * 1000 - opened) / 60000
    log(f"[NAS100] OPEN {pos['side']} {size} @ {entry:.2f} | now {price:.2f} | P/L ${pnl:+.0f} | {mins:.0f} min")
    if mins < MAX_HOLD_MIN:
        return
    log(f"[NAS100] {MAX_HOLD_MIN} minutes passed without stop or target: closing at market (P/L ${pnl:+.0f}).")
    if DRY_RUN:
        log("[NAS100] DRY_RUN: not sending.")
        return
    idem = f"tc-time-{pos['id']}"[:128]
    mfp("POST", f"/positions/{pos['id']}/close", {"type": "market", "client_order_id": idem}, idem=idem)
    log("[NAS100] Position closed.")
    invalidate("/positions")


def enter(acc_id, sig, info):
    m = info.get(MARKET[1], {})
    step = float(m.get("size_step") or 0.001)
    min_size = float(m.get("min_size") or step)
    lev = min(MAX_LEV, int(m.get("max_leverage") or MAX_LEV))
    buy = sig["side"] == 1
    entry = quote(MARKET[1], "buy" if buy else "sell", round(max(min_size, step), 6))
    risk_usd = RISK_USD * (STRONG_MULT if sig["strong"] else 1)
    size = min(risk_usd / STOP_PTS, MAX_NOTIONAL / entry)
    size = round(int(size / step) * step, 6)
    if size < min_size:
        log("[NAS100] Size too small. Skipped.")
        return
    stop = entry - STOP_PTS if buy else entry + STOP_PTS
    target = entry + TARGET_PTS if buy else entry - TARGET_PTS
    tag = f"STRONG {STRONG_MULT:g}x" if sig["strong"] else "normal 1x"
    log(f"[NAS100] SETUP {'BUY' if buy else 'SELL'} ({tag}: {sig['why']}) size {size} | entry ~{entry:.2f} | "
        f"stop {stop:.2f} (${STOP_PTS*size:.0f}) | target {target:.2f} (${TARGET_PTS*size:.0f})")
    if DRY_RUN:
        log("[NAS100] DRY_RUN: order not sent.")
        return
    idem = f"{PREFIX}{sig['bar']['t']}"[:128]
    body = {"type": "market", "account_id": acc_id, "market_id": MARKET[1], "side": "buy" if buy else "sell",
            "size": size, "expected_price": round(entry, 2), "leverage": lev, "margin_mode": "isolated",
            "slippage_tolerance_bps": 30, "stop_loss_price": round(stop, 2),
            "take_profit_price": round(target, 2), "client_order_id": idem}
    o = mfp("POST", "/orders", body, idem=idem).get("data", {})
    log(f"[NAS100] ORDER SENT id={o.get('id')} status={o.get('status')} fill={o.get('fill_price')}")
    invalidate("/positions"); invalidate("/orders")


def main(first):
    if not core.KEY.startswith("fp_test_"):
        raise SystemExit("MFP_TEST_KEY missing or not a sandbox (fp_test_) key. Refusing to run.")
    acc = find_account()
    acc_id = acc["id"]
    if first:
        log(f"Start | Trend continuation EMA50 sweep (1m) NAS100 | stop {STOP_PTS:g} / target {TARGET_PTS:g} pts | "
            f"risk ${RISK_USD:.0f}, strong x{STRONG_MULT:g} | DRY_RUN={DRY_RUN}")
        log(f"Account {acc_id} | {acc.get('name')} | balance {acc.get('balance')}")
    blocked = news_block()
    if blocked:
        log(f"NEWS WINDOW ({blocked}): no new trades and no stop/close actions right now.")
        return
    pos_path = f"/positions?account_id={acc_id}"

    def open_nas(ttl):
        return [p for p in live_positions(acc_id, ttl)
                if p.get("market_id") == MARKET[1] and str(p.get("status", "open")) == "open"]

    # GET budget: positions are re-read every 10 minutes; the signal itself uses only free Hyperliquid data.
    positions = open_nas(600)
    if positions:
        if is_mine(positions[0], acc_id):
            manage(positions[0])
        elif _manual_note(positions[0]):
            log("[NAS100] Open NAS100 position is MANUAL (not opened by the bot): not touching it, no new bot trade.")
        return
    sig = signal()
    if not sig:
        return
    if open_nas(60):                      # fresh check right before trading
        log("[NAS100] Setup found, but a NAS100 position is open. No new trade.")
        return
    losses = bot_losses_today(acc_id) if MAX_LOSSES > 0 else 0
    if MAX_LOSSES > 0 and losses >= MAX_LOSSES:
        log(f"[NAS100] Setup found, but {losses} bot losses today. No new trades until tomorrow.")
        return
    enter(acc_id, sig, {m.get("market_id"): m for m in get_cached("/markets", 3600)})


_noted = set()


def _manual_note(pos):
    """Log the manual-position message once per position (not every minute)."""
    if pos.get("id") in _noted:
        return False
    _noted.add(pos.get("id"))
    return True


if __name__ == "__main__":
    loop_min = float(os.environ.get("LOOP_MINUTES", "0") or 0)
    if core.KEY.startswith("fp_test_"):
        start_stream()
    t0, first = time.time(), True
    while True:
        try:
            main(first)
        except SystemExit as e:
            log(str(e))
            sys.exit(1 if ("Refusing" in str(e) or "not found" in str(e)) else 0)
        except RateLimited as e:
            log(f"Skipped this minute: {e}")
        except Exception as e:
            log(f"Run error: {e}")
        first = False
        if time.time() - t0 + 60 > loop_min * 60:
            break
        time.sleep(63 - time.time() % 60)   # wake ~3 s after each new minute, when the 1m candle has closed
