"""Public market-data adapters for the L2 recorder (V3 phase C3). PAPER ONLY. OFFLINE.

No socket is opened in this module. A Session drives an INJECTED connection
(`connect(url) -> conn` with send(text), recv() -> text | None, close()); without one it
raises LiveDisabled. The live connection, the owner approvals and the recorder start are
a later phase. Every adapter is bound to ONE venue; a frame never changes venue.

Venues, frame formats and what is UNVERIFIED (no frame of these venues was ever recorded
by this project's L2 path; formats come from the venues' docs as already cited in
v2/ws_readonly.py and tools/phase1_recorder):

  hyperliquid   wss://api.hyperliquid.xyz/ws
     out  {"method": "subscribe" | "unsubscribe", "subscription": {"type": "l2Book",
           "coin": C}}, {"method": "ping"}
     in   {"channel": "l2Book", "data": {coin, time (ms), levels [[{px, sz, n}], [...]]}}
          every push a FULL snapshot, no sequence -> SNAPSHOT_ONLY;
          {"channel": "subscriptionResponse"} ack; {"channel": "pong"}
     UNVERIFIED: push cadence, levels per side, the "n" field (kept raw), the error frame
          shape, behaviour after a reconnect (a fresh snapshot is assumed by the format)
  lighter_rh    wss://api.rh.lighter.xyz/stream?readonly=true      (Lighter on Robinhood)
  lighter_core  wss://mainnet.zklighter.elliot.ai/stream           (Lighter Core)
     SEPARATE venues: separate hosts, market ids and books. A market id of one is never
     a market of the other; their instruments are separate registry rows.
     out  {"type": "subscribe" | "unsubscribe", "channel": "order_book/N"}, {"type": "ping"}
     in   {"type": "subscribed/order_book", "channel": "order_book:N", "order_book":
           {nonce, begin_nonce, bids/asks [{price, size}], last_updated_at}} snapshot;
          "update/order_book" delta (begin_nonce == previous nonce) -> PREV_SEQ;
          {"type": "pong"}
     UNVERIFIED: lighter_core's WS endpoint path and whether it takes ?readonly=true;
          that lighter_core frames equal lighter_rh's (same Lighter API family);
          the time unit of last_updated_at (NOT STATED) -> venue time UNVERIFIABLE;
          the error / connected frame shapes; whether a reconnect resets the nonce
  Instrument identity: UNVERIFIED for every market until venue metadata is recorded and
  reviewed (identity(market) returns verified=False; L2Store refuses such markets).
"""
import hashlib
import json
import re
import time

from v2 import l2_book
from v2 import ws_readonly
from v2.l2_recorder import Instrument
from v2.marketdata import Backoff

VERSION = "0.1-offline"
LIGHTER_CORE_WS = "wss://mainnet.zklighter.elliot.ai/stream"
ENDPOINTS = dict(
    txflow=ws_readonly.VENUES["txflow"]["url"],
    hyperliquid=ws_readonly.VENUES["hyperliquid"]["url"],
    tradexyz=ws_readonly.VENUES["hyperliquid"]["url"],     # HIP-3 "xyz" on Hyperliquid
    lighter_rh=ws_readonly.VENUES["lighter_rh"]["url"],
    lighter_core=LIGHTER_CORE_WS)
ENDPOINT_STATUS = dict(hyperliquid="DOCUMENTED (ws_readonly, docs read 2026-11-13)",
                       lighter_rh="DOCUMENTED (ws_readonly, docs read 2026-11-13)",
                       lighter_core="UNVERIFIED (repo note only; path / readonly query "
                                    "not checked against the docs)")
UNVERIFIED = dict(
    hyperliquid=["push cadence", "levels per side", "'n' field meaning", "error frame",
                 "snapshot after reconnect"],
    lighter_rh=["last_updated_at time unit (NOT STATED)", "error / connected frames",
                "nonce after reconnect"],
    lighter_core=["WS endpoint path and readonly query", "frame format equal to lighter_rh",
                  "last_updated_at time unit (NOT STATED)", "error / connected frames",
                  "nonce after reconnect"])

BOOK, ACK, PONG, ERROR, IGNORED, MALFORMED = ("BOOK", "ACK", "PONG", "ERROR", "IGNORED",
                                              "MALFORMED")


class FrameRefused(ws_readonly.FrameRefused):
    pass


class LiveDisabled(ws_readonly.LiveDisabled):
    pass


def _keys(obj):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield str(k).lower()
            yield from _keys(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _keys(v)


class Adapter:
    NAME = VENUE = None
    VERSION = VERSION
    MODEL = None

    @property
    def endpoint(self):
        return ENDPOINTS[self.VENUE]

    def check_outgoing(self, frame):
        bad = set(_keys(frame)) & ws_readonly.FORBIDDEN_KEYS
        if bad:
            raise FrameRefused("%s: forbidden key(s) %s" % (self.VENUE, sorted(bad)))
        self._check(frame)
        return frame

    def subscribe(self, market):
        return self.check_outgoing(self._subscribe(str(market)))

    def ping(self):
        return self.check_outgoing(self._ping())

    def classify(self, text):
        try:
            msg = json.loads(text)
        except (ValueError, TypeError):
            return dict(kind=MALFORMED, market=None, events=[], why="not JSON")
        if not isinstance(msg, dict):
            return dict(kind=MALFORMED, market=None, events=[], why="not an object")
        return self._classify(msg)

    def _book(self, msg):
        try:
            evs = l2_book.normalize(self.VENUE, msg)
        except l2_book.MalformedFrame as ex:
            return dict(kind=MALFORMED, market=None, events=[], why=str(ex))
        return dict(kind=BOOK, market=evs[0]["market"] if evs else None, events=evs)

    def identity(self, market):
        """Fail-closed: UNVERIFIED until reviewed venue metadata exists."""
        return Instrument(self.VENUE, str(market), verified=False,
                          evidence="UNVERIFIED: no recorded venue metadata (no probe in V3)")

    @staticmethod
    def transport_evidence(conn):
        """sha256 of the TLS peer certificate (DER) and the TLS version, from an ssl
        socket at conn.sock (websocket-client) or conn.peer_cert_der (a test double)."""
        der = getattr(conn, "peer_cert_der", None)
        ver = getattr(conn, "tls_version", None)
        sock = getattr(conn, "sock", None)
        if der is None and sock is not None and hasattr(sock, "getpeercert"):
            der = sock.getpeercert(binary_form=True)
            ver = sock.version() if hasattr(sock, "version") else None
        if not der:
            return None
        return dict(tls_peer_sha256=hashlib.sha256(der).hexdigest(), tls_version=ver)


class HyperliquidAdapter(Adapter):
    NAME, VENUE, MODEL = "hyperliquid-l2book", "hyperliquid", l2_book.SNAPSHOT_ONLY

    def _subscribe(self, market):
        return {"method": "subscribe", "subscription": {"type": "l2Book", "coin": market}}

    def _ping(self):
        return {"method": "ping"}

    def _check(self, f):
        if set(f) - {"method", "subscription"}:
            raise FrameRefused("hyperliquid: unexpected keys %s" % sorted(set(f)))
        m = f.get("method")
        if m == "ping" and set(f) == {"method"}:
            return
        if m not in ("subscribe", "unsubscribe"):
            raise FrameRefused("hyperliquid: method %r refused (only subscribe/unsubscribe/"
                               "ping; 'post' carries signed actions)" % m)
        sub = f.get("subscription") or {}
        if sub.get("type") != "l2Book" or set(sub) != {"type", "coin"} or \
                not isinstance(sub.get("coin"), str) or sub["coin"].startswith("xyz:"):
            raise FrameRefused("hyperliquid: only l2Book of a native coin: %r" % sub)

    def _classify(self, msg):
        ch = msg.get("channel")
        if ch == "l2Book":
            return self._book(msg)
        if ch == "pong":
            return dict(kind=PONG, market=None, events=[])
        if ch == "subscriptionResponse":
            return dict(kind=ACK, market=None, events=[])
        if ch == "error":
            return dict(kind=ERROR, market=None, events=[], why="error frame (shape "
                        "UNVERIFIED)")
        return dict(kind=IGNORED, market=None, events=[], why="channel %r" % ch)


class LighterAdapter(Adapter):
    MODEL = l2_book.PREV_SEQ
    CHANNEL = re.compile(r"^order_book/\d+$")

    def __init__(self, venue):
        if venue not in ("lighter_rh", "lighter_core"):
            raise ValueError("Lighter venues are lighter_rh and lighter_core (separate)")
        self.VENUE = venue
        self.NAME = "%s-order-book" % venue

    def _subscribe(self, market):
        if not market.isdigit():
            raise FrameRefused("%s: market id must be numeric, got %r" % (self.VENUE, market))
        return {"type": "subscribe", "channel": "order_book/%s" % market}

    def _ping(self):
        return {"type": "ping"}

    def _check(self, f):
        t = f.get("type")
        if t == "ping" and set(f) == {"type"}:
            return
        if t not in ("subscribe", "unsubscribe") or set(f) != {"type", "channel"} or \
                not self.CHANNEL.match(str(f.get("channel"))):
            raise FrameRefused("%s: only subscribe/unsubscribe order_book/N or ping: %r"
                               % (self.VENUE, f))

    def _classify(self, msg):
        t = str(msg.get("type") or "")
        if t == "pong":
            return dict(kind=PONG, market=None, events=[])
        if t.endswith("order_book"):
            return self._book(msg)
        if "error" in t or "error" in msg:
            return dict(kind=ERROR, market=None, events=[], why="error frame (shape "
                        "UNVERIFIED)")
        return dict(kind=IGNORED, market=None, events=[], why="type %r" % t)


def adapter_for(venue):
    if venue == "hyperliquid":
        return HyperliquidAdapter()
    if venue in ("lighter_rh", "lighter_core"):
        return LighterAdapter(venue)
    raise ValueError("no L2 adapter for %r" % venue)


class Session:
    """Drives one venue connection into an L2Store. OFFLINE-testable: `connect` is
    injected; None raises LiveDisabled (no network implementation here)."""

    def __init__(self, adapter, store, markets, connect, backoff=None, max_reconnects=5,
                 sleep=time.sleep):
        if connect is None:
            raise LiveDisabled("no live connection in V3: a connect function is injected "
                               "only after the owner approves network access")
        self.a, self.store, self.markets = adapter, store, [str(m) for m in markets]
        self.connect, self.sleep = connect, sleep
        self.backoff = backoff or Backoff(base_s=1.0, cap=60.0)
        self.max_reconnects = max_reconnects
        self.stats = dict(connects=0, reconnects=0, frames=0, book=0, venue_frames=0,
                          malformed=0, errors=0, unsubscribed_market=0, refused=0)

    def _open(self):
        conn = self.connect(self.a.endpoint)
        self.stats["connects"] += 1
        self.store.connection("connect", self.a.VENUE, endpoint=self.a.endpoint,
                              transport=self.a.transport_evidence(conn))
        for m in self.markets:
            conn.send(json.dumps(self.a.subscribe(m)))
            self.store.connection("subscribe", self.a.VENUE, detail=m)
        return conn

    def _dispatch(self, text):
        c = self.a.classify(text)
        self.stats["frames"] += 1
        if c["kind"] == BOOK and c["market"] in self.markets:
            ok = self.store.frame(self.a.VENUE, c["market"], text)
            self.stats["book"] += 1
        else:
            if c["kind"] == BOOK:
                self.stats["unsubscribed_market"] += 1
            elif c["kind"] == MALFORMED:
                self.stats["malformed"] += 1
            elif c["kind"] == ERROR:
                self.stats["errors"] += 1
            ok = self.store.venue_frame(self.a.VENUE, text)
            self.stats["venue_frames"] += 1
        if not ok:
            self.stats["refused"] += 1
        return c

    def run(self, max_frames=None):
        frames = 0
        while True:
            try:
                conn = self._open()
            except OSError as ex:
                self.store.connection("disconnect", self.a.VENUE, detail="connect failed: %s"
                                      % ex)
                conn = None
            if conn is not None:
                while True:
                    try:
                        text = conn.recv()
                    except OSError as ex:
                        text, why = None, "recv error: %s" % ex
                    else:
                        why = "closed by peer"
                    if text is None:
                        break
                    self._dispatch(text)
                    frames += 1
                    if max_frames is not None and frames >= max_frames:
                        conn.close()
                        self.store.connection("disconnect", self.a.VENUE, detail="stopped")
                        return dict(self.stats, status="STOPPED")
                self.store.connection("disconnect", self.a.VENUE, detail=why)
                try:
                    conn.close()
                except OSError:
                    pass
            self.stats["reconnects"] += 1
            if self.stats["reconnects"] > self.max_reconnects:
                return dict(self.stats, status="RECONNECT_LIMIT")
            self.sleep(self.backoff.next())
