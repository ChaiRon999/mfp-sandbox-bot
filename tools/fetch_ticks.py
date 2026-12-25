"""
Download Dukascopy tick data and summarize every 15-minute bar with its last seconds.
(c) Chai.Ron_999

Runs on GitHub Actions (manual trigger). Saves data/T15_<SYMBOL>_<FROM>_<TO>.csv.gz
Columns (UTC ms start of the 15m bar, mid prices):
  t, o, h, l, c, p60, p30, p20, p10, hi20, lo20, ticks
  pNN  = last price NN seconds before the bar closes
  hi20/lo20 = high/low of the last 20 seconds
"""
import gzip, lzma, os, struct, sys, time, urllib.request, urllib.error
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

DIV = {"USATECHIDXUSD": 1000, "USA500IDXUSD": 1000, "XAUUSD": 1000}
URL = "https://datafeed.dukascopy.com/datafeed/{s}/{y}/{m:02d}/{d:02d}/{h:02d}h_ticks.bi5"


def hour(sym, dt):
    url = URL.format(s=sym, y=dt.year, m=dt.month - 1, d=dt.day, h=dt.hour)
    raw = b""
    for attempt in range(4):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=20) as r:
                raw = r.read()
            break
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return []
            time.sleep(1 + attempt * 2)
        except Exception:
            time.sleep(1 + attempt * 2)
    else:
        print("FAILED", dt, flush=True)
        return []
    if not raw:
        return []
    data = lzma.decompress(raw)
    base = int(dt.timestamp() * 1000)
    div = DIV[sym]
    out = []
    for i in range(0, len(data) - 19, 20):
        ms, ask, bid, av, bv = struct.unpack(">3I2f", data[i:i + 20])
        out.append((base + ms, (ask + bid) / 2 / div))
    out.sort()
    return summarize(out)   # 15m bars never cross the hour, so summarize per hour


def summarize(ticks):
    bars = {}
    for t, p in ticks:
        b = t - t % 900000
        bars.setdefault(b, []).append((t, p))
    rows = []
    for b in sorted(bars):
        tk = bars[b]
        end = b + 900000
        ps = [p for _, p in tk]

        def last_before(sec):
            lim = end - sec * 1000
            v = None
            for t, p in tk:
                if t < lim:
                    v = p
                else:
                    break
            return v

        last20 = [p for t, p in tk if t >= end - 20000]
        p60, p30, p20, p10 = (last_before(s) for s in (60, 30, 20, 10))
        if p20 is None:
            continue
        rows.append((b, ps[0], max(ps), min(ps), ps[-1], p60, p30, p20, p10,
                     max(last20) if last20 else ps[-1], min(last20) if last20 else ps[-1], len(tk)))
    return rows


def main():
    sym = sys.argv[1] if len(sys.argv) > 1 else "USATECHIDXUSD"
    d0 = datetime.strptime(sys.argv[2], "%Y-%m-%d").replace(tzinfo=timezone.utc)
    d1 = datetime.strptime(sys.argv[3], "%Y-%m-%d").replace(tzinfo=timezone.utc)
    hours = []
    t = d0
    while t < d1:
        if t.weekday() != 5:  # Saturday has no data
            hours.append(t)
        t += timedelta(hours=1)
    print(f"{sym}: {len(hours)} hours to fetch", flush=True)
    rows = []
    with ThreadPoolExecutor(16) as ex:
        for k, res in enumerate(ex.map(lambda h: hour(sym, h), hours)):
            rows.extend(res)
            if k % 500 == 0:
                print(f"  {k}/{len(hours)} hours, {len(rows)} bars", flush=True)
    rows.sort()
    os.makedirs("data", exist_ok=True)
    fn = f"data/T15_{sym}_{sys.argv[2]}_{sys.argv[3]}.csv.gz"
    with gzip.open(fn, "wt") as f:
        f.write("t,o,h,l,c,p60,p30,p20,p10,hi20,lo20,ticks\n")
        for r in rows:
            f.write(",".join(str(round(v, 3)) if isinstance(v, float) else str(v) for v in r) + "\n")
    print(f"saved {fn}: {len(rows)} bars", flush=True)


if __name__ == "__main__":
    main()
