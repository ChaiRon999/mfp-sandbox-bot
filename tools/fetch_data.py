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


HD_PAIRS = {"NSXUSD": "Nasdaq 100", "SPXUSD": "S&P 500", "XAUUSD": "Gold", "XAGUSD": "Silver"}


def histdata(pair, years):
    """HistData.com free 1-minute bars (EST, no DST). Saves data/HD_<PAIR>_<YEAR>_1m.csv.gz in UTC ms."""
    import subprocess, zipfile, glob
    subprocess.run([sys.executable, "-m", "pip", "install", "-q", "histdata"], check=True)
    from histdata import download_hist_data as dl
    from histdata.api import Platform as P, TimeFrame as TF
    os.makedirs("data", exist_ok=True)
    os.makedirs("tmp_hd", exist_ok=True)
    this_year = date.today().year
    first = this_year - int(years + 0.999)
    for y in range(first, this_year + 1):
        files = []
        months = [None] if y < this_year else list(range(1, date.today().month + 1))
        for m in months:
            try:
                f = dl(year=str(y), month=m, pair=pair.lower(), platform=P.GENERIC_ASCII,
                       time_frame=TF.ONE_MINUTE, output_directory="tmp_hd")
                files.append(f)
                print(f"HD {pair} {y}{'' if m is None else '-%02d' % m}: ok", flush=True)
            except Exception as e:
                print(f"HD {pair} {y}{'' if m is None else '-%02d' % m}: {type(e).__name__} {e}", flush=True)
        rows = []
        for f in files:
            with zipfile.ZipFile(f) as z:
                for name in z.namelist():
                    if not name.endswith(".csv"):
                        continue
                    for line in z.read(name).decode().splitlines():
                        p = line.split(";")
                        if len(p) < 5:
                            continue
                        t = datetime.strptime(p[0], "%Y%m%d %H%M%S").replace(tzinfo=timezone(timedelta(hours=-5)))
                        rows.append((int(t.timestamp() * 1000), float(p[1]), float(p[2]), float(p[3]), float(p[4]), 0))
        if not rows:
            continue
        rows.sort()
        path = f"data/HD_{pair}_{y}_1m.csv.gz"
        with gzip.open(path, "wt") as g:
            g.write("time,open,high,low,close,volume\n")
            for r in rows:
                g.write(f"{r[0]},{r[1]},{r[2]},{r[3]},{r[4]},{r[5]}\n")
        print(f"HD {pair} {y}: {len(rows)} minutes, close sample {rows[len(rows)//2][4]}, saved {path}", flush=True)


def main():
    syms = [s.strip().upper() for s in (sys.argv[1] if len(sys.argv) > 1 else "USATECHIDXUSD,XAUUSD").split(",") if s.strip()]
    years = float(sys.argv[2]) if len(sys.argv) > 2 else 3
    end = date.today() - timedelta(days=1)
    start = end - timedelta(days=int(365 * years))
    os.makedirs("data", exist_ok=True)
    for sym in syms:
        if sym.startswith("HD:"):
            histdata(sym[3:], years); continue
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
