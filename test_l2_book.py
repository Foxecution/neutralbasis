"""V3 phase C: L2 book reconstruction edge cases (OFFLINE, MOCK frames).

Pinned behaviour: sequence gap, duplicated delta, out-of-order update, stale snapshot,
reconnect, delta before snapshot, emptied side, lighter nonce chain, checksum never
claimed. Defects found while writing these (reproduced first, then fixed): a malformed
frame crashed the replay; negative / NaN / zero levels were accepted; a delta without a
sequence number was applied; an older PREV_SEQ snapshot replaced a newer book; a
SNAPSHOT_ONLY snapshot without a time was accepted; a checksum in a frame was not
distinguished from a verified one.
"""
import json
import math
import unittest

from v2 import l2_book as lb
from v2 import l2_recorder as l2r
from test_l2_recorder import HL, SYNCED, T0, TX, Env, hl, tx_delta, tx_snap


def ev(venue, frame):
    return lb.normalize(venue, json.loads(frame) if isinstance(frame, str) else frame)[0]


def tx(seq, prev=None, bids=(), asks=(), kind="delta", t=T0, **extra):
    d = dict(id=7, time=int(t * 1000), seq=seq, type=kind,
             levels=[[dict(px=str(p), sz=str(s)) for p, s in bids],
                     [dict(px=str(p), sz=str(s)) for p, s in asks]], **extra)
    if prev is not None:
        d["prevSeq"] = prev
    return dict(channel="l2BookDepth", data=d)


def lighter(kind, nonce, begin=None, bids=(), asks=()):
    return {"type": "%s/order_book" % kind, "channel": "order_book:3",
            "order_book": dict(nonce=nonce, begin_nonce=begin, last_updated_at=123456,
                               bids=[dict(price=str(p), size=str(s)) for p, s in bids],
                               asks=[dict(price=str(p), size=str(s)) for p, s in asks])}


class SequenceTests(unittest.TestCase):
    def setUp(self):
        self.b = lb.L2Book(*TX)
        self.assertEqual(self.b.apply(ev("txflow", tx(10, kind="snapshot",
                                                      bids=[(100.0, 5)],
                                                      asks=[(100.1, 5)])), T0), "OK")

    def apply(self, frame, t=T0):
        return self.b.apply(ev("txflow", frame), t)

    def test_a_gap_drops_the_book_until_a_snapshot(self):
        self.assertEqual(self.apply(tx(12, 11, bids=[(99.9, 1)])), "SEQUENCE_GAP")
        self.assertIsNone(self.b.view(5, T0))
        self.assertEqual(self.apply(tx(13, 12)), "IGNORED_NO_SNAPSHOT")
        self.assertEqual(self.apply(tx(20, kind="snapshot", bids=[(100.0, 5)],
                                       asks=[(100.1, 5)])), "OK")
        self.assertEqual(self.apply(tx(21, 20)), "OK")

    def test_an_exact_duplicate_changes_nothing(self):
        self.assertEqual(self.apply(tx(11, 10, bids=[(99.9, 2)])), "OK")
        before = self.b.view(5, T0)
        self.assertEqual(self.apply(tx(11, 10, bids=[(99.9, 2)])), "DUPLICATE_IGNORED")
        self.assertEqual(self.b.view(5, T0), before)

    def test_out_of_order_updates_break_continuity(self):
        self.assertEqual(self.apply(tx(12, 11)), "SEQUENCE_GAP")     # 12 before 11
        self.assertEqual(self.apply(tx(11, 10)), "IGNORED_NO_SNAPSHOT")
        self.assertEqual(self.b.status, lb.RESYNC_NEEDED)

    def test_an_older_update_after_newer_ones_is_ignored(self):
        self.apply(tx(11, 10))
        self.apply(tx(12, 11))
        self.assertEqual(self.apply(tx(11, 10, bids=[(1.0, 1)])), "DUPLICATE_IGNORED")
        self.assertNotIn(1.0, dict(self.b.view(5, T0)["bids"]))

    def test_a_delta_without_a_sequence_number_is_refused(self):
        self.assertEqual(self.apply(tx(None, 10, bids=[(99.0, 1)])), "SEQUENCE_MISSING")
        self.assertEqual(self.b.status, lb.RESYNC_NEEDED)

    def test_an_older_snapshot_never_replaces_a_newer_book(self):
        self.apply(tx(11, 10, bids=[(99.95, 3)]))
        r = self.apply(tx(5, kind="snapshot", bids=[(90.0, 1)], asks=[(90.1, 1)]))
        self.assertEqual(r, "STALE_SNAPSHOT_IGNORED")
        self.assertEqual(self.b.view(5, T0)["bids"][0][0], 100.0)

    def test_reconnect_needs_a_new_snapshot(self):
        self.b.invalidate("RECONNECT")
        self.assertEqual(self.apply(tx(11, 10)), "IGNORED_NO_SNAPSHOT")
        self.assertEqual(self.apply(tx(1, kind="snapshot", bids=[(100.0, 5)],
                                       asks=[(100.1, 5)])), "OK")   # seq may restart

    def test_removing_the_last_level_of_a_side_is_not_a_book(self):
        self.assertEqual(self.apply(tx(11, 10, bids=[(100.0, 0)])), "BOOK_EMPTY")
        self.assertIsNone(self.b.view(5, T0))

    def test_a_locked_book_is_crossed(self):
        self.assertEqual(self.apply(tx(11, 10, bids=[(100.1, 1)])), "BOOK_CROSSED")


class LevelValidityTests(unittest.TestCase):
    BAD = [(-1.0, 5), (100.0, -2), (float("nan"), 5), (100.0, float("nan")),
           (0.0, 5), (float("inf"), 5)]

    def test_invalid_levels_in_a_snapshot_are_refused(self):
        for px, sz in self.BAD:
            b = lb.L2Book(*TX)
            r = b.apply(ev("txflow", tx(1, kind="snapshot", bids=[(px, sz)],
                                        asks=[(200.0, 5)])), T0)
            self.assertEqual(r, "BOOK_INVALID_LEVEL", (px, sz))
            self.assertIsNone(b.view(5, T0))

    def test_invalid_levels_in_a_delta_are_refused(self):
        for px, sz in self.BAD:
            b = lb.L2Book(*TX)
            b.apply(ev("txflow", tx(1, kind="snapshot", bids=[(100.0, 5)],
                                    asks=[(100.1, 5)])), T0)
            self.assertEqual(b.apply(ev("txflow", tx(2, 1, bids=[(px, sz)])), T0),
                             "BOOK_INVALID_LEVEL", (px, sz))
            self.assertEqual(b.status, lb.RESYNC_NEEDED)

    def test_a_malformed_frame_raises_a_typed_error(self):
        bad = dict(channel="l2BookDepth", data=dict(id=7, seq=1, type="snapshot",
                                                    levels=[[dict(px="abc", sz="1")], []]))
        with self.assertRaises(lb.MalformedFrame):
            lb.normalize("txflow", bad)
        with self.assertRaises(lb.MalformedFrame):
            lb.normalize("txflow", dict(channel="l2BookDepth",
                                        data=dict(id=7, levels=[[dict(sz="1")], []])))


class SnapshotOnlyTests(unittest.TestCase):
    def test_stale_and_untimed_snapshots(self):
        b = lb.L2Book(*HL)
        self.assertEqual(b.apply(ev("hyperliquid", hl(T0 + 10)), T0 + 10), "OK")
        self.assertEqual(b.apply(ev("hyperliquid", hl(T0 + 5)), T0 + 11),
                         "STALE_SNAPSHOT_IGNORED")
        self.assertEqual(b.view(5, T0 + 11)["ts"], T0 + 10)
        untimed = dict(channel="l2Book", data=dict(coin="BTC", levels=[
            [dict(px="100", sz="1")], [dict(px="101", sz="1")]]))
        self.assertEqual(b.apply(ev("hyperliquid", untimed), T0 + 12),
                         "SNAPSHOT_TIME_UNKNOWN")
        self.assertIsNone(b.view(5, T0 + 12))

    def test_deltas_do_not_exist_on_a_snapshot_feed(self):
        b = lb.L2Book(*HL)
        b.apply(ev("hyperliquid", hl(T0)), T0)
        self.assertEqual(b.apply(dict(kind="delta", market="BTC", seq=1, prev_seq=0,
                                      bids=[], asks=[]), T0), "UNEXPECTED_DELTA")


class LighterTests(unittest.TestCase):
    def test_nonce_chain_and_unknown_time_unit(self):
        b = lb.L2Book("lighter_rh", "3")
        e = ev("lighter_rh", lighter("subscribed", 5, None, [(10.0, 1)], [(10.1, 1)]))
        self.assertIsNone(e["source_ts"])                   # unit NOT STATED: raw only
        self.assertEqual(e["source_raw"], 123456)
        self.assertEqual(b.apply(e, T0), "OK")
        self.assertEqual(b.apply(ev("lighter_rh", lighter("update", 6, 5, [(10.0, 0),
                                                                           (9.9, 2)])),
                                 T0), "OK")
        self.assertEqual(b.view(5, T0)["bids"], [(9.9, 2.0)])
        self.assertEqual(b.apply(ev("lighter_rh", lighter("update", 8, 7)), T0),
                         "SEQUENCE_GAP")


class UnparseableFrameTests(unittest.TestCase):
    def test_an_unparseable_frame_drops_its_market_book(self):
        e = Env(self)
        e.store.start(SYNCED)
        e.store.frame(*TX, tx_snap(1, e.clk.t))
        e.store.frame(*HL, hl(e.clk.t))
        e.clk.adv(5)
        e.store.frame(*TX, "{not json")                   # the only bad frame
        e.store.frame(*HL, hl(e.clk.t))
        e.clk.adv(5)
        e.store.frame(*HL, hl(e.clk.t))
        e.store.stop()
        rp = l2r.StoreReplay(e.root, e.reg, TX, HL, sample_every_s=1.0)
        s = list(rp.stream())
        last = [x for x in s if x["ts"] >= T0 + 6]
        self.assertTrue(last and all("txflow" not in x["books"] for x in last))
        self.assertEqual(rp.counts["FRAME_UNPARSEABLE"], 1)


class ChecksumTests(unittest.TestCase):
    def test_a_checksum_is_never_claimed(self):
        self.assertEqual(lb.CHECKSUM_STATE, "NOT_AVAILABLE")
        b = lb.L2Book(*TX)
        e = ev("txflow", tx(1, kind="snapshot", bids=[(100.0, 5)], asks=[(100.1, 5)],
                            checksum=123))
        self.assertEqual(e.get("checksum_raw"), 123)        # kept, not verified
        b.apply(e, T0)
        v = b.view(5, T0)
        self.assertEqual(v["checksum"], "NOT_AVAILABLE")
        self.assertTrue(v["checksum_in_frame_unverified"])
        self.assertNotIn("VERIFIED", json.dumps(v).replace("UNVERIFIED", ""))


class ReplayRobustnessTests(unittest.TestCase):
    def test_a_malformed_frame_invalidates_its_market_and_never_crashes(self):
        e = Env(self)
        e.store.start(SYNCED)
        e.seq = 1
        e.store.frame(*TX, tx_snap(1, e.clk.t))
        e.store.frame(*HL, hl(e.clk.t))
        for k in range(30):
            e.clk.adv(5)
            if k == 10:
                e.store.frame(*TX, json.dumps(tx(e.seq + 1, e.seq, bids=[("abc", 1)])))
                e.seq += 1
            elif k == 11:
                e.store.frame(*TX, "{not json")
            else:
                e.seq += 1
                e.store.frame(*TX, tx_delta(e.seq, e.seq - 1, e.clk.t))
            e.store.frame(*HL, hl(e.clk.t))
        e.store.stop()
        rp = l2r.StoreReplay(e.root, e.reg, TX, HL, sample_every_s=10.0)
        s = list(rp.stream())
        self.assertGreater(rp.counts["FRAME_MALFORMED"], 0)
        self.assertGreater(rp.counts["FRAME_UNPARSEABLE"], 0)
        after = [x for x in s if x["ts"] > T0 + 55]
        self.assertTrue(after and all("txflow" not in x["books"] for x in after))
        self.assertTrue(all("hyperliquid" in x["books"] for x in after))


if __name__ == "__main__":
    unittest.main()
