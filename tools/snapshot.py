"""Snapshot all trades on API Sandbox 1 so far (manual trades before the trend bot started).
(c) Chai.Ron_999"""
import json, os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import trend_bot as tb
from bot import mfp
acc = tb.find_account(); aid = acc["id"]
def pages(path):
    out, cur = [], None
    while True:
        d = mfp("GET", path + (f"&cursor={cur}" if cur else ""))
        out += d.get("data", [])
        if not d.get("has_more") or not d.get("next_cursor"): return out
        cur = d["next_cursor"]
snap = {"account": {k: acc.get(k) for k in ("id", "name", "balance")},
        "fills": pages(f"/fills?account_id={aid}&limit=100"),
        "orders": pages(f"/orders?account_id={aid}&limit=100"),
        "positions_closed": pages(f"/positions?account_id={aid}&status=closed&limit=100"),
        "positions_open": mfp("GET", f"/positions?account_id={aid}")["data"]}
os.makedirs("data", exist_ok=True)
json.dump(snap, open("data/sandbox1_snapshot.json", "w"), indent=1, default=str)
print("fills", len(snap["fills"]), "orders", len(snap["orders"]), "closed", len(snap["positions_closed"]), "open", len(snap["positions_open"]))
for p in snap["positions_closed"] + snap["positions_open"]:
    print(p.get("opened_at"), p.get("closed_at"), p.get("market_id"), p.get("side"), p.get("size"), p.get("entry_price"), p.get("exit_price") or p.get("close_price"), p.get("realized_pnl"), p.get("status"))
