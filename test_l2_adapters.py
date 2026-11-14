"""V3 phase C3: Hyperliquid and Lighter (RH / Core) public L2 adapters, OFFLINE.

Every frame here is a MOCK built in the documented shape (see v2/l2_adapters.py); no
connection is opened (an injected fake connection), no venue was contacted. Registry
rows marked VERIFIED here are MOCK rows for the mechanics only."""
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from v2 import l2_adapters as la
from v2 import l2_book as lb
from v2 import l2_recorder as l2r

T0 = 1_800_000_000.0
SYNCED = dict(synced=True, offset_s=0.01, source="MOCK clock")


class Clock:
    def __init__(self):
        self.t, self.m = T0, 1000.0

    def __call__(self):
        return self.t

    def mono(self):
        return self.m

    def adv(self, dt):
        self.t += dt
        self.m += dt


def hl_book(coin, t, bid=100.0, ask=100.1, sz=5.0):
    return json.dumps({"channel": "l2Book", "data": {"coin": coin, "time": int(t * 1000),
                       "levels": [[{"px": str(bid), "sz": str(sz), "n": 1}],
                                  [{"px": str(ask), "sz": str(sz), "n": 1}]]}})


def lt(kind, market, nonce, begin=None, bids=((10.0, 1.0),), asks=((10.1, 1.0),)):
    return json.dumps({"type": "%s/order_book" % kind, "channel": "order_book:%s" % market,
                       "order_book": {"nonce": nonce, "begin_nonce": begin,
                                      "last_updated_at": 1700000000123,
                                      "bids": [{"price": str(p), "size": str(s)}
                                               for p, s in bids],
                                      "asks": [{"price": str(p), "size": str(s)}
                                               for p, s in asks]}})


class FakeConn:
    def __init__(self, frames, clk, step=1.0, der=b"MOCK-CERT-DER"):
        self.frames, self.clk, self.step = list(frames), clk, step
        self.sent, self.closed = [], False
        self.peer_cert_der, self.tls_version = der, "TLSv1.3"

    def send(self, text):
        self.sent.append(json.loads(text))

    def recv(self):
        if not self.frames:
            return None
        self.clk.adv(self.step)
        return self.frames.pop(0)

    def close(self):
        self.closed = True


def connector(scripts, clk, url_seen=None):
    it = iter(scripts)

    def connect(url):
        if url_seen is not None:
            url_seen.append(url)
        return FakeConn(next(it), clk)
    return connect


def mock_registry(*keys):
    return l2r.Registry([l2r.Instrument(v, m, "BTC", "USDC", "USDC", "perp", 1.0, True,
                                        "MOCK registry row (test only)") for v, m in keys])


class StoreEnv:
    def __init__(self, tc, reg):
        d = tempfile.TemporaryDirectory()
        tc.addCleanup(d.cleanup)
        self.root, self.clk, self.reg = d.name, Clock(), reg
        self.store = l2r.L2Store(self.root, reg, clock=self.clk, mono=self.clk.mono,
                                 min_free_bytes=0)
        tc.addCleanup(self.close)

    def close(self):
        if self.store.rec.fh is not None:
            self.store.rec.fh.close()
            self.store.rec.fh = None


class EndpointIdentityTests(unittest.TestCase):
    def test_lighter_core_and_rh_are_separate_venues(self):
        core, rh = la.adapter_for("lighter_core"), la.adapter_for("lighter_rh")
        self.assertNotEqual(core.VENUE, rh.VENUE)
        self.assertNotEqual(core.endpoint, rh.endpoint)
        self.assertIn("zklighter", core.endpoint)
        self.assertIn("rh.lighter", rh.endpoint)
        self.assertIn("UNVERIFIED", la.ENDPOINT_STATUS["lighter_core"])
        with self.assertRaises(ValueError):
            la.LighterAdapter("lighter")
        reg = mock_registry(("lighter_core", "1"), ("lighter_rh", "1"))
        self.assertEqual(len(reg.wanted()), 2)              # same id, two instruments
        self.assertIsNone(reg.pair_reason(("lighter_core", "1"), ("lighter_rh", "1")))

    def test_identity_is_unverified_without_metadata(self):
        for v in ("hyperliquid", "lighter_rh", "lighter_core"):
            i = la.adapter_for(v).identity("1")
            self.assertFalse(i.verified)
            self.assertIn("UNVERIFIED", i.evidence)
        e = StoreEnv(self, l2r.Registry([la.adapter_for("lighter_core").identity("1")]))
        self.assertFalse(e.store.frame("lighter_core", "1", lt("subscribed", 1, 1)))

    def test_no_live_connection_exists(self):
        with self.assertRaises(la.LiveDisabled):
            la.Session(la.adapter_for("hyperliquid"), None, ["BTC"], connect=None)


class OutgoingFrameTests(unittest.TestCase):
    def test_documented_subscribe_and_ping_frames(self):
        h = la.adapter_for("hyperliquid")
        self.assertEqual(h.subscribe("BTC"), {"method": "subscribe", "subscription":
                                              {"type": "l2Book", "coin": "BTC"}})
        self.assertEqual(h.ping(), {"method": "ping"})
        for v in ("lighter_rh", "lighter_core"):
            a = la.adapter_for(v)
            self.assertEqual(a.subscribe(7), {"type": "subscribe", "channel": "order_book/7"})
            self.assertEqual(a.ping(), {"type": "ping"})

    def test_anything_else_is_refused(self):
        h = la.adapter_for("hyperliquid")
        for f in ({"method": "post", "request": {"type": "action"}},
                  {"method": "subscribe", "subscription": {"type": "trades", "coin": "BTC"}},
                  {"method": "subscribe", "subscription": {"type": "l2Book", "coin": "xyz:GOLD"}},
                  {"method": "subscribe", "subscription": {"type": "userFills",
                                                           "user": "0x0"}},
                  {"method": "subscribe", "subscription": {"type": "l2Book", "coin": "BTC",
                                                           "signature": "x"}}):
            with self.assertRaises(la.FrameRefused, msg=f):
                h.check_outgoing(f)
        lc = la.adapter_for("lighter_core")
        for f in ({"type": "jsonapi/sendtx", "data": {}}, {"type": "subscribe",
                                                           "channel": "account_all/1"},
                  {"type": "subscribe", "channel": "order_book/1", "auth": "t"},
                  {"type": "subscribe", "channel": "order_book/1x"}):
            with self.assertRaises(la.FrameRefused, msg=f):
                lc.check_outgoing(f)
        with self.assertRaises(la.FrameRefused):
            lc.subscribe("BTC")


class IncomingFrameTests(unittest.TestCase):
    def test_hyperliquid_frames(self):
        h = la.adapter_for("hyperliquid")
        c = h.classify(hl_book("BTC", T0))
        self.assertEqual((c["kind"], c["market"]), (la.BOOK, "BTC"))
        self.assertEqual(c["events"][0]["kind"], "snapshot")
        self.assertEqual(c["events"][0]["source_ts"], T0)
        self.assertEqual(h.classify('{"channel":"pong"}')["kind"], la.PONG)
        self.assertEqual(h.classify('{"channel":"subscriptionResponse","data":{}}')["kind"],
                         la.ACK)
        self.assertEqual(h.classify('{"channel":"error","data":"x"}')["kind"], la.ERROR)
        self.assertEqual(h.classify('{"channel":"trades","data":[]}')["kind"], la.IGNORED)
        self.assertEqual(h.classify("{oops")["kind"], la.MALFORMED)
        bad = json.dumps({"channel": "l2Book", "data": {"coin": "BTC", "time": 1,
                                                        "levels": [[{"px": "a"}], []]}})
        self.assertEqual(h.classify(bad)["kind"], la.MALFORMED)

    def test_lighter_frames_for_both_venues(self):
        for v in ("lighter_rh", "lighter_core"):
            a = la.adapter_for(v)
            s = a.classify(lt("subscribed", 3, 10))
            self.assertEqual((s["kind"], s["market"], s["events"][0]["kind"]),
                             (la.BOOK, "3", "snapshot"))
            self.assertIsNone(s["events"][0]["source_ts"])   # unit NOT STATED
            d = a.classify(lt("update", 3, 11, 10))
            self.assertEqual(d["events"][0]["kind"], "delta")
            self.assertEqual(a.classify('{"type":"pong"}')["kind"], la.PONG)
            self.assertEqual(lb.SEQ_MODEL[v], lb.PREV_SEQ)

    def test_transport_evidence(self):
        class Sock:
            def getpeercert(self, binary_form=False):
                return b"DER" if binary_form else {}

            def version(self):
                return "TLSv1.3"

        class Conn:
            sock = Sock()
        ev = la.Adapter.transport_evidence(Conn())
        self.assertEqual(ev, dict(tls_peer_sha256=hashlib.sha256(b"DER").hexdigest(),
                                  tls_version="TLSv1.3"))
        self.assertIsNone(la.Adapter.transport_evidence(object()))


class SessionTests(unittest.TestCase):
    def test_hyperliquid_session_reconnects_and_records_evidence(self):
        e = StoreEnv(self, mock_registry(("hyperliquid", "BTC")))
        a = la.adapter_for("hyperliquid")
        e.store.start(SYNCED, adapter=a)
        clk = e.clk
        first = ['{"channel":"subscriptionResponse","data":{}}'] + \
            [hl_book("BTC", T0 + k + 1) for k in range(5)]
        second = ['{"channel":"subscriptionResponse","data":{}}'] + \
            [hl_book("BTC", T0 + 7 + k + 1) for k in range(5)] + \
            [hl_book("ETH", T0 + 13)]                          # not subscribed
        urls, slept = [], []
        s = la.Session(a, e.store, ["BTC"], connector([first, second, []], clk, urls),
                       max_reconnects=1, sleep=slept.append)
        st = s.run()
        e.store.stop()
        self.assertEqual(st["status"], "RECONNECT_LIMIT")
        self.assertEqual(urls, [a.endpoint] * 2)  # initial connection plus one reconnect
        self.assertEqual((st["book"], st["unsubscribed_market"]), (10, 1))
        self.assertTrue(slept)
        rep = l2r.verify_store(e.root)
        self.assertEqual(rep["status"], "OK")
        ev = next(iter(rep["sessions"].values()))["evidence"]
        self.assertEqual(ev["endpoints"], {"hyperliquid": a.endpoint})
        self.assertIn("tls_peer_sha256", ev["transport"]["hyperliquid"])
        self.assertEqual(ev["subscriptions"], {"hyperliquid|BTC": True})
        self.assertEqual(ev["venue_time"], {"hyperliquid": "OK"})
        self.assertEqual(ev["adapter"]["code_sha256"], hashlib.sha256(
            Path(la.__file__).read_bytes()).hexdigest())
        why = l2r.evidence_reasons(ev, approved=l2r.load_approved())
        self.assertIn("EVIDENCE_ADAPTER_NOT_APPROVED", why)  # empty allowlist today
        self.assertNotIn("EVIDENCE_ENDPOINT_NOT_ALLOWED hyperliquid", why)

    def test_lighter_core_gap_is_dropped_until_the_resubscribe_snapshot(self):
        e = StoreEnv(self, mock_registry(("lighter_core", "1")))
        a = la.adapter_for("lighter_core")
        e.store.start(SYNCED, adapter=a)
        first = [lt("subscribed", 1, 10), lt("update", 1, 11, 10), '{"type":"pong"}',
                 lt("update", 1, 14, 13)]                      # nonce gap
        first += ['{"type":"pong"}'] * 20                      # alive, but no snapshot
        second = [lt("subscribed", 1, 50)] + [lt("update", 1, 51 + k, 50 + k)
                                             for k in range(20)]
        s = la.Session(a, e.store, ["1"], connector([first, second], e.clk), max_reconnects=1,
                       sleep=lambda _: None)
        s.run(max_frames=len(first) + len(second))
        e.store.stop()
        rp = l2r.StoreReplay(e.root, e.reg, ("lighter_core", "1"), ("lighter_core", "1"),
                             sample_every_s=1.0)
        stream = list(rp.stream())
        has = [("lighter_core" in x["books"]) for x in stream]
        self.assertTrue(has[1] and not all(has) and has[-1])
        self.assertGreater(rp.counts["SEQUENCE_GAP"], 0)
        ev = next(iter(l2r.verify_store(e.root)["sessions"].values()))["evidence"]
        self.assertTrue(ev["venue_time"]["lighter_core"].startswith("UNVERIFIABLE"))
        self.assertIn("EVIDENCE_VENUE_TIME lighter_core UNVERIFIABLE (no venue time)",
                      l2r.evidence_reasons(ev, set()))

    def test_a_core_session_on_the_rh_endpoint_is_not_evidence(self):
        e = StoreEnv(self, mock_registry(("lighter_core", "1")))
        e.store.start(SYNCED)
        e.store.connection("connect", "lighter_core", endpoint=la.ENDPOINTS["lighter_rh"],
                           transport=dict(tls_peer_sha256="MOCK"))
        e.store.frame("lighter_core", "1", lt("subscribed", 1, 10))
        e.store.stop()
        ev = next(iter(l2r.verify_store(e.root)["sessions"].values()))["evidence"]
        self.assertIn("EVIDENCE_ENDPOINT_NOT_ALLOWED lighter_core",
                      l2r.evidence_reasons(ev, set()))

    def test_core_frames_never_feed_an_rh_book(self):
        e = StoreEnv(self, mock_registry(("lighter_core", "1"), ("lighter_rh", "1")))
        a = la.adapter_for("lighter_core")
        e.store.start(SYNCED)
        s = la.Session(a, e.store, ["1"], connector([[lt("subscribed", 1, 10)] +
                                                     [lt("update", 1, 11 + k, 10 + k)
                                                      for k in range(10)]], e.clk),
                       max_reconnects=0, sleep=lambda _: None)
        s.run()
        e.store.stop()
        rp = l2r.StoreReplay(e.root, e.reg, ("lighter_rh", "1"), ("lighter_core", "1"),
                             sample_every_s=1.0)
        stream = list(rp.stream())
        self.assertTrue(any("lighter_core" in x["books"] for x in stream))
        self.assertFalse(any("lighter_rh" in x["books"] for x in stream))

    def test_an_error_frame_drops_the_venue_books(self):
        e = StoreEnv(self, mock_registry(("hyperliquid", "BTC")))
        a = la.adapter_for("hyperliquid")
        e.store.start(SYNCED)
        frames = [hl_book("BTC", T0 + 1), hl_book("BTC", T0 + 2),
                  '{"channel":"error","data":"MOCK error"}',
                  '{"channel":"pong"}']  # advance replay time after the error
        la.Session(a, e.store, ["BTC"], connector([frames], e.clk), max_reconnects=0,
                   sleep=lambda _: None).run()
        e.store.stop()
        rp = l2r.StoreReplay(e.root, e.reg, ("hyperliquid", "BTC"), ("hyperliquid", "BTC"),
                             sample_every_s=0.5)
        stream = list(rp.stream())
        self.assertEqual(rp.counts["VENUE_ERROR_FRAME"], 1)
        after_error = [x for x in stream if x["ts"] >= T0 + 3]
        self.assertTrue(after_error)
        self.assertTrue(all("hyperliquid" not in x["books"] for x in after_error))


if __name__ == "__main__":
    unittest.main()
