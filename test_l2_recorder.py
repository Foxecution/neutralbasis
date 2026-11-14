"""V3 phase C: synchronized L2 recorder, OFFLINE (MOCK frames, fake clocks, temp dirs on
C:). No network, no live source; every replay here is labelled RECORDED_DEGRADED
(SOURCE_MOCK) and the grid result is INSUFFICIENT_EVIDENCE."""
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from v2 import l2_book as lb
from v2 import l2_recorder as l2r
from v2 import pricegap_grid as pg

T0 = 1_800_000_000.0
TX, HL = ("txflow", "7"), ("hyperliquid", "BTC")
SYNCED = dict(synced=True, offset_s=0.01, source="MOCK clock")


def registry(quote_hl="USDC", verified=True):
    return l2r.Registry([
        l2r.Instrument("txflow", "7", "BTC", "USDC", "USDC", "perp", 1.0, verified, "mock"),
        l2r.Instrument("hyperliquid", "BTC", "BTC", quote_hl, "USDC", "perp", 1.0, verified,
                       "mock")])


class Clock:
    def __init__(self):
        self.t, self.m = T0, 1000.0

    def __call__(self):
        return self.t

    def mono(self):
        return self.m

    def adv(self, dt, mono_dt=None):
        self.t += dt
        self.m += dt if mono_dt is None else mono_dt


def lv(bid, ask, sz=50.0, p="px", s="sz"):
    return [[{p: str(bid), s: str(sz)}], [{p: str(ask), s: str(sz)}]]


def tx_snap(seq, t, bid=100.0, ask=100.02):
    return json.dumps(dict(channel="l2BookDepth", data=dict(
        id=7, time=int(t * 1000), seq=seq, type="snapshot", levels=lv(bid, ask))))


def tx_delta(seq, prev, t, levels=None):
    return json.dumps(dict(channel="l2BookDepth", data=dict(
        id=7, time=int(t * 1000), seq=seq, prevSeq=prev, type="delta",
        levels=levels or [[], []])))


def hl(t, bid=100.05, ask=100.07, coin="BTC"):
    return json.dumps(dict(channel="l2Book", data=dict(coin=coin, time=int(t * 1000),
                                                       levels=lv(bid, ask))))


class Env:
    def __init__(self, tc, reg=None, **kw):
        self.dir = tempfile.TemporaryDirectory()
        tc.addCleanup(self.dir.cleanup)
        self.root = self.dir.name
        self.clk = Clock()
        self.reg = reg or registry()
        self.kw = kw
        self.seq = 0
        self.store = self.open()
        tc.addCleanup(self.close)                     # runs before the dir cleanup

    def close(self):
        fh = self.store.rec.fh
        if fh is not None:
            fh.close()
            self.store.rec.fh = None

    def open(self, **over):
        kw = dict(clock=self.clk, mono=self.clk.mono, min_free_bytes=0)
        kw.update(self.kw)
        kw.update(over)
        return l2r.L2Store(self.root, self.reg, **kw)

    def run(self, seconds, step=5.0, tx=True, hl_on=True, start=True, stop=True,
            snapshot=True):
        s = self.store
        if start:
            s.start(SYNCED)
        if snapshot:
            self.seq += 1
            s.frame(*TX, tx_snap(self.seq, self.clk.t))
        for _ in range(int(seconds / step)):
            self.clk.adv(step)
            if tx:
                self.seq += 1
                s.frame(*TX, tx_delta(self.seq, self.seq - 1, self.clk.t))
            if hl_on:
                s.frame(*HL, hl(self.clk.t))
        if stop:
            s.stop()

    def replay(self, **kw):
        return l2r.StoreReplay(self.root, self.reg, TX, HL, **kw)


def digest(items):
    return hashlib.sha256(json.dumps(items, sort_keys=True).encode()).hexdigest()


class StorageRuleTests(unittest.TestCase):
    def test_d_e_and_relative_roots_are_refused_before_any_file_call(self):
        bad = [r"E:\nb-l2", "e:/nb-l2", r"D:\x", r"\\?\E:\x", r"relative\dir",
               r"\\server\share\x"] if os.name == "nt" else ["relative/dir"]
        with mock.patch.object(l2r.v2_recorder, "Recorder",
                               side_effect=AssertionError("filesystem touched")), \
                mock.patch.object(Path, "resolve", side_effect=AssertionError("resolve")):
            for p in bad:
                with self.assertRaises(ValueError, msg=p):
                    l2r.L2Store(p, registry())
                with self.assertRaises(ValueError, msg=p):
                    l2r.verify_store(p)

    def test_live_label_is_locked_without_owner_approval(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        with self.assertRaises(PermissionError):
            l2r.L2Store(d.name, registry(), source=l2r.LIVE_SOURCE, environ={})
        with self.assertRaises(PermissionError):
            l2r.L2Store(d.name, registry(), source=l2r.LIVE_SOURCE, live_approved=True,
                        environ={})
        with self.assertRaises(PermissionError):
            l2r.L2Store(d.name, registry(), source=l2r.LIVE_SOURCE,
                        environ={l2r.LIVE_ENV: "1"})
        with self.assertRaises(ValueError):
            l2r.L2Store(d.name, registry(), source="RECORDED_SYNCHRONIZED_L2")

    def test_unverified_instrument_is_not_recorded(self):
        e = Env(self, reg=registry(verified=False))
        self.assertFalse(e.store.frame(*TX, tx_snap(1, T0)))
        self.assertEqual(e.store.stats["refused_unverified"], 1)


class IntegrityTests(unittest.TestCase):
    def test_clean_store_verifies_and_replays_identically(self):
        e = Env(self)
        e.run(600)
        rep = l2r.verify_store(e.root)
        self.assertEqual((rep["status"], rep["problems"]), ("OK", []))
        self.assertTrue(all(s["sha_ok"] for s in rep["segments"]))
        a, b = e.replay(), e.replay()
        sa, sb = list(a.stream()), list(b.stream())
        self.assertEqual(digest(sa), digest(sb))                    # deterministic
        self.assertGreater(len(sa), 5)
        p = a.provenance()
        self.assertEqual(p["label"], l2r.DEGRADED)
        self.assertEqual(p["reasons"], ["SOURCE_MOCK"])             # the only defect
        self.assertGreaterEqual(p["coverage"], 0.9)

    def test_a_tampered_segment_fails_closed(self):
        e = Env(self)
        e.run(120)
        seg = Path(e.root) / l2r.verify_store(e.root)["segments"][0]["file"]
        data = bytearray(seg.read_bytes())
        data[-12] ^= 0xFF
        seg.write_bytes(bytes(data))
        rep = l2r.verify_store(e.root)
        self.assertEqual(rep["status"], "FAILED")
        self.assertTrue(any(p.startswith("SHA256_MISMATCH") for p in rep["problems"]))
        with self.assertRaises(l2r.IntegrityError):
            list(e.replay().stream())

    def test_restart_after_a_crash_recovers_and_is_flagged(self):
        e = Env(self)
        e.run(120, stop=False)
        e.store.rec.fh.close()                                      # crash: never sealed
        e.store.rec.fh = None
        part = next((Path(e.root) / "segments").glob("*/*.part.jsonl.gz"))
        part.write_bytes(part.read_bytes()[:-20])                   # torn tail
        e.clk.adv(30)
        e.store = e.open(session_id="S2")                           # restart: recover
        self.assertEqual(e.store.rec.stats["recovered"], 1)
        e.run(120, snapshot=True)
        rep = l2r.verify_store(e.root)
        self.assertEqual(rep["status"], "DEGRADED")
        self.assertTrue(any(p.startswith("UNCLEAN_STOP") for p in rep["problems"]))
        self.assertTrue(any(p.startswith("TORN_OR_RECOVERED") for p in rep["problems"]))
        rp = e.replay()
        list(rp.stream())
        self.assertIn("STORE_DEGRADED", rp.provenance()["reasons"])
        self.assertGreater(rp.counts["INVALIDATED RESTART"], 0)


class DiskTests(unittest.TestCase):
    def test_quota_stops_writing_and_deletes_nothing(self):
        e = Env(self, quota_bytes=600, quota_check_every=1, segment_seconds=10.0)
        e.run(300)
        st = e.store.stats
        self.assertGreater(st["refused_quota"], 0)
        self.assertTrue(e.store.quota_hit)
        gaps = (Path(e.root) / "gaps.jsonl").read_text()
        self.assertIn("DISK_QUOTA", gaps)
        rep = l2r.verify_store(e.root)
        self.assertNotEqual(rep["status"], "FAILED")                # nothing removed

    def test_low_free_space_guard_refuses_and_marks_a_gap(self):
        free = type("U", (), dict(free=10))()
        e = Env(self, disk_usage=lambda _: free, min_free_bytes=1000)
        self.assertFalse(e.store.frame(*TX, tx_snap(1, T0)))
        self.assertIn("disk guard", (Path(e.root) / "gaps.jsonl").read_text())

    def test_a_write_error_stops_the_store_fail_closed(self):
        e = Env(self)
        e.store.start(SYNCED)
        with mock.patch.object(e.store.rec, "_write",
                               side_effect=OSError(28, "No space left on device")):
            self.assertFalse(e.store.frame(*TX, tx_snap(1, T0)))
        self.assertIn("WRITE_ERROR", e.store.failed)
        self.assertFalse(e.store.frame(*TX, tx_snap(2, T0)))        # stays stopped
        self.assertEqual(e.store.stats["refused_failed"], 1)
        self.assertIn("WRITE_ERROR", (Path(e.root) / "gaps.jsonl").read_text())

    def test_retention_removes_only_old_sealed_segments(self):
        e = Env(self, segment_seconds=10.0, retention_days=1)
        e.run(60, stop=False)
        sealed = [p for p in (Path(e.root) / "segments").glob("*/*.jsonl.gz")
                  if ".part." not in p.name]
        self.assertGreater(len(sealed), 2)
        for p in sealed:                                            # mtime is not age
            os.utime(p, (0, 0))
        e.clk.adv(86400 - 35)                         # now T0+60+86365: cutoff = T0 + 25
        removed = e.store.apply_retention()
        entries, _ = l2r._manifest(Path(e.root))
        last = {str(Path(e.root) / f): v["last"] for f, v in entries.items()}
        self.assertTrue(removed)
        self.assertTrue(all(last[str(p)] < T0 + 25 for p in removed))
        kept = [p for p in sealed if p not in removed]
        self.assertTrue(kept and all(last[str(p)] >= T0 + 25 for p in kept))
        self.assertTrue(e.store.rec.part.exists())                  # the open one stays


class BookTests(unittest.TestCase):
    def ev(self, frame):
        return lb.normalize(*([TX[0]] if "l2BookDepth" in frame else [HL[0]]),
                            json.loads(frame))[0]

    def test_sequence_gap_needs_a_new_snapshot(self):
        b = lb.L2Book(*TX)
        self.assertEqual(b.apply(self.ev(tx_snap(1, T0)), T0), "OK")
        self.assertEqual(b.apply(self.ev(tx_delta(2, 1, T0)), T0), "OK")
        self.assertEqual(b.apply(self.ev(tx_delta(4, 3, T0)), T0), "SEQUENCE_GAP")
        self.assertIsNone(b.view(5, T0))
        self.assertEqual(b.apply(self.ev(tx_delta(5, 4, T0)), T0), "IGNORED_NO_SNAPSHOT")
        self.assertEqual(b.apply(self.ev(tx_snap(6, T0)), T0), "OK")
        self.assertEqual(b.view(5, T0)["continuity"], "CONTINUOUS")

    def test_duplicates_crossing_and_unexpected_deltas(self):
        b = lb.L2Book(*TX)
        b.apply(self.ev(tx_snap(1, T0)), T0)
        self.assertEqual(b.apply(self.ev(tx_delta(1, 0, T0)), T0), "DUPLICATE_IGNORED")
        cross = [[{"px": "100.5", "sz": "1"}], []]
        self.assertEqual(b.apply(self.ev(tx_delta(2, 1, T0, cross)), T0), "BOOK_CROSSED")
        self.assertEqual(b.status, lb.RESYNC_NEEDED)
        h = lb.L2Book(*HL)
        h.apply(self.ev(hl(T0 + 5)), T0 + 5)
        self.assertEqual(h.apply(self.ev(hl(T0)), T0 + 6), "STALE_SNAPSHOT_IGNORED")
        self.assertEqual(h.apply(dict(kind="delta", market="BTC", bids=[], asks=[]), T0),
                         "UNEXPECTED_DELTA")
        self.assertIsNone(h.view(5, T0))

    def test_only_book_channels_of_supported_venues_make_books(self):
        self.assertEqual(lb.normalize("txflow", dict(channel="activeAssetCtx", data={})), [])
        self.assertEqual(lb.normalize("hyperliquid", dict(channel="trades", data=[])), [])
        self.assertEqual(lb.normalize("variational", dict(quotes=[1])), [])
        a = lb.L2Book("arcus", "BTC")
        self.assertEqual(a.apply(dict(kind="snapshot", bids=[(1, 1)], asks=[(2, 1)]), T0),
                         "UNSUPPORTED_VENUE")
        self.assertIsNone(a.view(5, T0))


class ReplayTests(unittest.TestCase):
    def books_at(self, stream, venue):
        return [venue in s["books"] for s in stream]

    def test_gap_and_reconnect_drop_the_book_until_a_snapshot(self):
        e = Env(self)
        e.run(300, stop=False)
        e.store.frame(*TX, tx_delta(e.seq + 5, e.seq + 4, e.clk.t))   # a sequence gap
        e.seq += 5
        e.run(120, start=False, stop=False, snapshot=False)          # deltas ignored
        e.store.connection("disconnect", "hyperliquid")
        e.clk.adv(1)
        e.store.connection("connect", "hyperliquid")
        e.run(120, start=False, stop=True, snapshot=True, hl_on=True)
        rp = e.replay()
        s = list(rp.stream())
        tx = self.books_at(s, "txflow")
        self.assertTrue(tx[2] and not all(tx))
        self.assertTrue(tx[-1])                                       # back after snapshot
        self.assertGreater(rp.counts["SEQUENCE_GAP"], 0)
        self.assertGreater(rp.counts["INVALIDATED RECONNECT"], 0)

    def test_clock_jump_invalidates_books(self):
        e = Env(self)
        e.run(120, stop=False)
        e.clk.adv(10, mono_dt=1)                                      # wall jumps 9 s
        e.store.frame(*HL, hl(e.clk.t))
        e.run(60, start=False, snapshot=False)
        rp = e.replay()
        list(rp.stream())
        self.assertGreater(rp.counts["INVALIDATED CLOCK_JUMP"], 0)

    def test_a_silent_venue_breaks_synchronization(self):
        e = Env(self)
        e.run(300, stop=False)
        e.run(900, start=False, hl_on=False, snapshot=False)          # HL stops sending
        rp = e.replay()
        list(rp.stream())
        p = rp.provenance()
        self.assertLess(p["coverage"], 0.9)
        self.assertTrue(any(r.startswith("COVERAGE") for r in p["reasons"]))

    def test_pair_identity_must_match(self):
        e = Env(self, reg=registry(quote_hl="USD"))
        e.run(120)
        rp = e.replay()
        list(rp.stream())
        self.assertTrue(any(r.startswith("IDENTITY_DIFFERENT quote_asset")
                            for r in rp.provenance()["reasons"]))


class ProvenanceRuleTests(unittest.TestCase):
    def report(self, status="OK", source=l2r.LIVE_SOURCE, clock=SYNCED):
        # the evidence is the in-memory example (rule test only; never a store)
        return dict(status=status, sessions={"S1": dict(header=dict(source=source,
                                                                    clock=clock),
                                                        ended=True,
                                                        evidence=l2r.example_complete_evidence())})

    def test_every_condition_is_required(self):
        ok = l2r.run_provenance(self.report(), None, 0.95, 0.9,
                                approved={l2r.EXAMPLE_ADAPTER_SHA})
        self.assertEqual(ok, (l2r.RECORDED, []))
        cases = [(self.report(status="DEGRADED"), None, 0.95, "STORE_DEGRADED"),
                 (self.report(source=l2r.MOCK_SOURCE), None, 0.95, "SOURCE_MOCK"),
                 (self.report(clock=dict(synced=False, offset_s=0.0)), None, 0.95,
                  "CLOCK_UNVERIFIED"),
                 (self.report(clock=dict(synced=True, offset_s=1.5)), None, 0.95,
                  "CLOCK_UNVERIFIED"),
                 (self.report(), "IDENTITY_FIELD_UNKNOWN multiplier", 0.95,
                  "IDENTITY_FIELD_UNKNOWN multiplier"),
                 (self.report(), None, 0.5, "COVERAGE 0.5 < 0.9")]
        for rep, pair, cov, why in cases:
            label, reasons = l2r.run_provenance(rep, pair, cov, 0.9,
                                                approved={l2r.EXAMPLE_ADAPTER_SHA})
            self.assertEqual(label, l2r.DEGRADED, why)
            self.assertIn(why, reasons)

    def test_a_mock_store_through_the_grid_is_never_evidence(self):
        e = Env(self)
        e.run(1800)
        c = pg.GridConfig(venue_x="txflow", venue_y="hyperliquid", history_s=600.0,
                          min_history_points=5, sample_every_s=60.0, level_refresh_s=60.0,
                          fee={"txflow": 0.0002, "hyperliquid": 0.0002},
                          latency_s={"txflow": 0.0, "hyperliquid": 0.0})
        r = l2r.backtest_store(e.root, e.reg, TX, HL, c)
        self.assertEqual(r["replay_provenance"]["label"], l2r.DEGRADED)
        self.assertEqual(r["status"], pg.INSUFFICIENT_EVIDENCE)
        self.assertEqual(r["metrics"], pg.INSUFFICIENT_EVIDENCE)
        self.assertIn("NOT A BACKTEST", r["label"])


class CapacityTests(unittest.TestCase):
    def test_estimate_arithmetic(self):
        c = l2r.estimate_capacity(markets=4, msgs_per_s=5, bytes_per_frame=1880,
                                  gzip_ratio=6, days=7)
        self.assertAlmostEqual(c["raw_bytes"], 4 * 5 * 2000 * 86400 * 7)
        self.assertAlmostEqual(c["stored_bytes"], c["raw_bytes"] / 6)
        self.assertIn("ESTIMATE", c["label"])


if __name__ == "__main__":
    unittest.main()
