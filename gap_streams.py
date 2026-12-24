"""Read-only best bid/ask streams for cross_gap.py. PAPER ONLY, public data, stdlib only.

Lighter, Extended, QFEX and RISEx push their books; no account, no key. The client can send
nothing except the fixed subscribe messages built below, ping answers and a close.
A stream that breaks forgets every price it had, so an old price is never used as a live one.
"""
import base64
import hashlib
import json
import os
import random
import socket
import ssl
import threading
import time
import urllib.parse
import urllib.request

AGENT = "Mozilla/5.0 (compatible; market-data-reader/1.0)"
URL = {
    "Lighter": "wss://mainnet.zklighter.elliot.ai/stream?readonly=true",
    "Extended": "wss://api.starknet.extended.exchange/stream.extended.exchange/v1/orderbooks?depth=1",
    "QFEX": "wss://mds.qfex.com/",
    "RISEx": "wss://ws.rise.trade/ws",
}
SILENT_S = 45    # no frame of any kind for this long: the connection is treated as lost
MAX_FRAME = 32_000_000


class Socket:
    """Minimal RFC 6455 client, used by one thread."""

    def __init__(self, url, timeout=15):
        u = urllib.parse.urlsplit(url)
        host, port = u.hostname, u.port or 443
        proxy = None if urllib.request.proxy_bypass(host) else urllib.request.getproxies().get("https")
        if proxy:
            p = urllib.parse.urlsplit(proxy)
            raw = socket.create_connection((p.hostname, p.port or 80), timeout)
            auth = ""
            if p.username:
                pair = urllib.parse.unquote(p.username) + ":" + urllib.parse.unquote(p.password or "")
                auth = "Proxy-Authorization: Basic %s\r\n" % base64.b64encode(pair.encode()).decode()
            raw.sendall(("CONNECT %s:%d HTTP/1.1\r\nHost: %s:%d\r\n%s\r\n" % (host, port, host, port, auth)).encode())
            answer = b""
            while b"\r\n\r\n" not in answer:
                part = raw.recv(1)
                if not part or len(answer) > 65536:
                    raise ConnectionError("proxy closed")
                answer += part
            if b" 200" not in answer.split(b"\r\n")[0]:
                raise ConnectionError("proxy refused")
        else:
            raw = socket.create_connection((host, port), timeout)
        self.sock = ssl.create_default_context().wrap_socket(raw, server_hostname=host)
        self.file = self.sock.makefile("rb", 1 << 18)
        key = base64.b64encode(os.urandom(16)).decode()
        path = (u.path or "/") + ("?" + u.query if u.query else "")
        self.sock.sendall(("GET %s HTTP/1.1\r\nHost: %s\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                           "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\nUser-Agent: %s\r\n\r\n"
                           % (path, host, key, AGENT)).encode())
        status, head = self.file.readline(65536), {}
        while True:
            line = self.file.readline(65536)
            if line in (b"\r\n", b""):
                break
            k, _, v = line.decode("latin-1").partition(":")
            head[k.strip().lower()] = v.strip()
        good = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
        if b" 101 " not in status or head.get("sec-websocket-accept") != good:
            raise ConnectionError("upgrade refused: " + status.decode("latin-1").strip()[:80])
        self.sock.settimeout(SILENT_S)
        self.lock = threading.Lock()

    def send(self, op, data=b""):
        mask, n = os.urandom(4), len(data)
        head = bytes([0x80 | op]) + (bytes([0x80 | n]) if n < 126 else bytes([0xFE]) + n.to_bytes(2, "big")
                                     if n < 65536 else bytes([0xFF]) + n.to_bytes(8, "big"))
        with self.lock:
            self.sock.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def exact(self, n):
        out = self.file.read(n)
        if len(out) != n:
            raise ConnectionError("closed")
        return out

    def recv(self):
        """Next text message, or None for a control frame."""
        parts, size = [], 0
        while True:
            b0, b1 = self.exact(2)
            op, n = b0 & 15, b1 & 127
            if n > 125:
                n = int.from_bytes(self.exact(2 if n == 126 else 8), "big")
            size += n
            if b1 & 0x80 or size > MAX_FRAME:
                raise ConnectionError("bad frame")
            data = self.exact(n)
            if op == 9:
                self.send(10, data)
            if op == 8:
                raise ConnectionError("closed by server")
            if op > 7:
                if not parts:
                    return None
                continue
            parts.append(data)
            if b0 & 0x80:
                return b"".join(parts)

    def close(self):
        for f in (self.file.close, self.sock.close):
            try:
                f()
            except OSError:
                pass


def requests(venue, markets):
    """The only messages this program can send, per exchange."""
    if venue == "Lighter":
        return [{"type": "subscribe", "channel": "ticker/%d" % int(m)} for m in markets]
    if venue == "QFEX":
        return [{"type": "subscribe", "channels": ["bbo"], "symbols": [str(m) for m in markets]}]
    if venue == "RISEx":
        return [{"method": "subscribe", "params": {"channel": "orderbook", "market_ids": [int(m) for m in markets]}}]
    return []  # Extended: the address itself is the subscription


def levels(rows, price, size):
    return [(float(x[price]), float(x[size])) for x in rows]


class Stream(threading.Thread):
    """Keeps `top[market] = (bid, bid size, ask, ask size)` for one exchange."""

    def __init__(self, venue, connect=Socket, clock=time.time):
        super().__init__(daemon=True, name="stream-" + venue)
        self.venue, self.connect, self.clock = venue, connect, clock
        self.markets, self.top, self.full = (), {}, {}
        self.alive, self.count, self.error, self.sock, self.halt = 0.0, 0, None, None, False

    def want(self, markets):
        """Change the subscriptions: simplest and safest is a new connection."""
        markets = tuple(sorted(markets, key=str))
        if markets != self.markets:
            self.markets = markets
            if self.sock:
                self.sock.close()

    def apply(self, d):
        v = self.venue
        if v == "Lighter":
            if not str(d.get("type", "")).endswith("/ticker"):
                return
            m, t = int(d["channel"].split(":")[1]), d["ticker"]
            self.put(m, [t["b"]], [t["a"]], "price", "size")
        elif v == "Extended":
            if d.get("type") == "SNAPSHOT":
                self.put(d["data"]["m"], d["data"]["b"], d["data"]["a"], "p", "q")
        elif v == "QFEX":
            for x in d.get("contents") or [d]:
                if x.get("type", d.get("type")) == "bbo":
                    self.put(x["symbol"], x["bid"], x["ask"], 0, 1)
        elif d.get("channel") == "orderbook" and d.get("type") in ("snapshot", "update"):
            m, b = int(d["market_id"]), d["data"]
            if d["type"] == "snapshot":
                self.full[m] = ({}, {})
            if m not in self.full:
                return
            for side, rows in zip(self.full[m], (b.get("bids") or [], b.get("asks") or [])):
                for p, q in levels(rows, "price", "quantity"):
                    if q > 0:
                        side[p] = q
                    else:
                        side.pop(p, None)
            bids, asks = self.full[m]
            if bids and asks:
                x, y = max(bids), min(asks)
                self.top[m] = (x, bids[x], y, asks[y])
            else:
                self.top.pop(m, None)

    def put(self, m, bids, asks, p, q):
        b, a = [[x for x in levels(r, p, q) if x[1] > 0 and x[0] > 0] for r in (bids or [], asks or [])]
        if b and a:
            self.top[m] = max(b) + min(a)
        else:
            self.top.pop(m, None)  # one side is empty: there is no price

    def once(self):
        markets = self.markets
        self.sock = s = self.connect(URL[self.venue])
        try:
            if markets != self.markets:
                return
            self.alive = self.clock()
            threading.Thread(target=self.talk, args=(s, markets), daemon=True).start()
            while not self.halt and markets == self.markets:
                text = s.recv()
                self.alive = self.clock()
                if text:
                    self.count += 1
                    self.apply(json.loads(text))
        finally:
            self.sock = None
            s.close()
            self.top, self.full, self.alive = {}, {}, 0.0

    def talk(self, s, markets):
        """Subscriptions at most 3 a second (Lighter allows 200 a minute), then a ping every 20 s."""
        try:
            for r in requests(self.venue, markets):
                s.send(1, json.dumps(r).encode())
                time.sleep(0.34)
            while self.sock is s:
                s.send(9)
                time.sleep(20)
        except (OSError, ValueError):
            pass

    def run(self):
        wait = 2
        while not self.halt:
            if not self.markets:
                time.sleep(0.5)
                continue
            start = self.clock()
            try:
                self.once()
            except Exception as ex:  # any broken message or link: start again from nothing
                self.error = "%s: %s" % (type(ex).__name__, str(ex)[:80])
            wait = 2 if self.clock() - start > 120 else min(60, wait * 2)
            if not self.halt:
                time.sleep(wait * random.uniform(0.7, 1.0))
