"""
MFP account stream (WebSocket) - keeps a live copy of open positions and working orders,
so the bots do not need to poll GET /positions and GET /orders (MFP rate limits from 2026-12-10).
Spec: https://docs.myfundedperpetuals.com/account-streaming
(c) Chai.Ron_999

- Sandbox URL, API key in the Authorization header of the upgrade request (fp_test_ keys only).
- The server speaks first: hello -> one snapshot per account -> snapshot_end -> events (seq 1, 2, 3 ...).
- Keepalive: server heartbeats every 15 s; we treat the link as dead after 45 s of silence.
- Reconnect with resume=<stream_id>&last_seq=<seq>&since=<time>; honor Retry-After on 429/503;
  never retry after 401/403 or close code 4001.
- If the stream is not healthy, fresh() is False and the bots fall back to (cached, budgeted) REST.
"""
import json, random, threading, time

import websocket   # pip install websocket-client

SANDBOX_URL = "wss://account-stream.myfundedperpetuals.com/v1/sandbox/stream"
DONE_ORDER = {"filled", "canceled", "cancelled", "rejected", "expired"}


def _first(d, *keys):
    for k in keys:
        v = d.get(k)
        if v is not None:
            return v
    return None


class AccountStream:
    def __init__(self, key, log, url=SANDBOX_URL):
        self.key, self.log, self.url = key, log, url
        self.lock = threading.Lock()
        self.positions = {}     # account_id -> {position_id: position}
        self.orders = {}        # account_id -> {order_id: order}
        self.closed = []        # positions closed while we watched: (account_id, position)
        self.ready = False
        self.dead = False       # key rejected: stop for good
        self.last_frame = 0.0
        self.stream_id, self.last_seq, self.last_time = None, 0, 0
        self.ws = None
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    # ---------- public ----------
    def fresh(self):
        return self.ready and not self.dead and time.time() - self.last_frame < 45

    def wait_ready(self, seconds=15):
        t0 = time.time()
        while time.time() - t0 < seconds and not self.fresh() and not self.dead:
            time.sleep(0.25)
        return self.fresh()

    def open_positions(self, account_id):
        with self.lock:
            out = []
            for p in self.positions.get(account_id, {}).values():
                p = dict(p)
                p.setdefault("status", "open")
                out.append(p)
            return out

    def working_orders(self, account_id):
        with self.lock:
            return [dict(o) for o in self.orders.get(account_id, {}).values()]

    # ---------- connection ----------
    def _connect_url(self):
        if self.stream_id and self.last_seq:
            return f"{self.url}?resume={self.stream_id}&last_seq={self.last_seq}&since={self.last_time}"
        return self.url

    def _run(self):
        backoff = 2.0
        while not self.dead:
            wait = None
            try:
                self.ws = websocket.create_connection(self._connect_url(), timeout=45,
                                                      header=[f"Authorization: Bearer {self.key}"])
                backoff = 2.0
                while not self.dead:
                    raw = self.ws.recv()          # answers server pings automatically; 45 s timeout = dead link
                    if not raw:
                        continue
                    self.last_frame = time.time()
                    self._handle(json.loads(raw))
            except websocket.WebSocketBadStatusException as e:
                code = getattr(e, "status_code", 0)
                headers = getattr(e, "resp_headers", None) or {}
                ra = headers.get("retry-after") or headers.get("Retry-After")
                if code in (401, 403):
                    self.log(f"Account stream refused the key (HTTP {code}). Using REST only.")
                    self.dead = True
                    break
                wait = float(ra) if ra and str(ra).replace(".", "", 1).isdigit() else None
                self.log(f"Account stream HTTP {code}; retrying in {wait or backoff:.0f}s.")
            except websocket.WebSocketConnectionClosedException as e:
                self.log(f"Account stream closed ({e}); reconnecting.")
            except Exception as e:
                self.log(f"Account stream disconnected ({type(e).__name__}: {e}); reconnecting.")
            finally:
                try:
                    if self.ws:
                        self.ws.close()
                except Exception:
                    pass
                self.ready = False
            if self.dead:
                break
            time.sleep((wait if wait is not None else backoff) + random.uniform(0, 1.5))
            backoff = min(backoff * 2, 60.0)

    # ---------- frames ----------
    def _handle(self, f):
        t = f.get("type")
        seq = f.get("seq")
        if seq is not None:
            if seq <= self.last_seq and t != "snapshot":
                return                                   # duplicate after a resume
            self.last_seq = seq
        if f.get("time"):
            self.last_time = f["time"]

        if t == "hello":
            self.stream_id = f.get("stream_id") or self.stream_id
            if f.get("resumed"):
                self.ready = True
                self.log("Account stream resumed.")
            else:
                self.last_seq = 0
                self.log(f"Account stream connected ({f.get('environment')}).")
        elif t == "snapshot":
            acc = f.get("account") or {}
            aid = f.get("account_id") or acc.get("id")
            orders = _first(f, "orders", "working_orders") or []
            positions = _first(f, "positions", "open_positions") or []
            with self.lock:
                self.orders[aid] = {o.get("id"): o for o in orders if o.get("id")}
                self.positions[aid] = {p.get("id"): p for p in positions if p.get("id")}
            if not getattr(self, "_shown", False):
                self._shown = True
                self.log(f"Account stream snapshot fields: {sorted(f.keys())} | account {aid} | "
                         f"{len(positions)} open positions, {len(orders)} working orders")
        elif t == "snapshot_end":
            self.ready = True
        elif t == "order":
            o = _first(f, "order", "data") or {}
            aid = f.get("account_id") or o.get("account_id")
            oid = o.get("id")
            if not oid:
                return
            with self.lock:
                book = self.orders.setdefault(aid, {})
                st = str(o.get("status") or "").lower()
                if f.get("event") in DONE_ORDER or st in DONE_ORDER:
                    book.pop(oid, None)
                else:
                    book[oid] = o
        elif t == "position":
            p = _first(f, "position", "data") or {}
            aid = f.get("account_id") or p.get("account_id")
            pid = p.get("id")
            if not pid:
                return
            with self.lock:
                book = self.positions.setdefault(aid, {})
                if f.get("event") == "closed" or str(p.get("status") or "").lower() == "closed":
                    book.pop(pid, None)
                    self.closed.append((aid, p))
                    self.closed = self.closed[-200:]
                else:
                    book[pid] = p
        elif t == "account" and f.get("event") == "removed":
            aid = f.get("account_id")
            with self.lock:
                self.positions.pop(aid, None)
                self.orders.pop(aid, None)
        elif t == "reconnect":
            self.log("Account stream asked us to reconnect.")
            try:
                self.ws.close()
            except Exception:
                pass
        elif t in ("error", "notice"):
            self.log(f"Account stream {t}: {f.get('code')} {f.get('message') or ''}".strip())
            if f.get("code") in ("unauthorized", "key_revoked", "sandbox_access_expired"):
                self.dead = True
