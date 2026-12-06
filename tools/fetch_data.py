"""
Download long 1-minute history from Dukascopy (free) for backtesting.
(c) Chai.Ron_999

Runs on GitHub Actions (manual trigger). Saves data/<SYMBOL>_<YEAR>_1m.csv.gz
Columns: time (UTC ms), open, high, low, close, volume   (BID prices)
"""
import gzip, io, lzma, os, struct, sys, time, urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone

# Dukascopy symbol -> price divisor
SYMBOLS = {
    "USATECHIDXUSD": 1000,   # Nasdaq 100 CFD
    "USA500IDXUSD": 1000,    # S&P 500 CFD
    "XAUUSD": 1000,          # Gold
    "XAGUSD": 1000,          # Silver
    "BTCUSD": 10,            # Bitcoin
}
URL = "https://datafeed.dukascopy.com/datafeed/{s}/{y}/{m:02d}/{d:02d}/BID_candles_min_1.bi5"


def day(sym, dt):
    url = URL.format(s=sym, y=dt.year, m=dt.month - 1, d=dt.day)
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=15) as r:
                raw = r.read()
            break
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return []
            print("HTTP", e.code, sym, dt, flush=True); time.sleep(1 + attempt * 2)
        except Exception as e:
            print("ERR", type(e).__name__, sym, dt, flush=True); time.sleep(1 + attempt * 2)
    else:
        print("FAILED", sym, dt, flush=True)
        return []
    if not raw:
        return []
    data = lzma.decompress(raw)
    div = SYMBOLS[sym]
    base = int(datetime(dt.year, dt.month, dt.day, tzinfo=timezone.utc).timestamp() * 1000)
    rows = []
    for i in range(0, len(data), 24):
        t, o, c, l, h, v = struct.unpack(">IIIIIf", data[i:i + 24])
        if v <= 0:          # Dukascopy fills closed-market minutes with zero volume
            continue
        rows.append((base + t * 1000, o / div, h / div, l / div, c / div, round(v, 4)))
    return rows


def main():
    syms = [s.strip().upper() for s in (sys.argv[1] if len(sys.argv) > 1 else "USATECHIDXUSD,XAUUSD").split(",") if s.strip()]
    years = float(sys.argv[2]) if len(sys.argv) > 2 else 3
    end = date.today() - timedelta(days=1)
    start = end - timedelta(days=int(365 * years))
    os.makedirs("data", exist_ok=True)
    for sym in syms:
        if sym not in SYMBOLS:
            print("Unknown symbol", sym); continue
        days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
        days = [d for d in days if d.weekday() != 5]          # Saturdays have no data
        t0 = time.time(); results = []
        with ThreadPoolExecutor(16) as ex:
            for k, res in enumerate(ex.map(lambda d: (d, day(sym, d)), days)):
                results.append(res)
                if k % 60 == 0:
                    print(f"{sym}: {k}/{len(days)} days, {time.time()-t0:.0f}s, last {res[0]} rows {len(res[1])}", flush=True)
        by_year = {}
        for d, rows in results:
            by_year.setdefault(d.year, []).extend(rows)
        for y, rows in sorted(by_year.items()):
            rows.sort()
            buf = io.StringIO()
            buf.write("time,open,high,low,close,volume\n")
            for r in rows:
                buf.write(f"{r[0]},{r[1]:.5f},{r[2]:.5f},{r[3]:.5f},{r[4]:.5f},{r[5]}\n")
            path = f"data/{sym}_{y}_1m.csv.gz"
            with gzip.open(path, "wt") as f:
                f.write(buf.getvalue())
            mid = rows[len(rows) // 2][4] if rows else None
            print(f"{sym} {y}: {len(rows)} minutes, median-ish close {mid}, saved {path}", flush=True)


if __name__ == "__main__":
    main()
