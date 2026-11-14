"""V3 phase C security gates (OFFLINE; MOCK data; temp dirs on C: only).

  paths        the store root cannot reach another disk: strings (UNC, device, volume,
               GLOBALROOT, ADS, reserved names, NUL), junctions / symlinks / reparse
               points in the root, its ancestors or the segment folders. Every test runs
               under a guard that FAILS if any filesystem call names a path outside C:;
               junctions are created C: -> C: only. D: and E: are never touched.
  provenance   LIVE_PUBLIC_READONLY is never taken from the caller's declaration: a
               verifier needs the evidence chain (record hash chain, sealed session,
               approved adapter code hash, allowlisted endpoint, transport evidence,
               subscription order, measured clock, verified instruments).
  fills        a simulated fill is never presented as an executed exchange trade.
"""
import contextlib
import gzip
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from v2 import l2_recorder as l2r
from v2 import pricegap_grid as pg
from test_l2_recorder import HL, SYNCED, T0, TX, Env, hl, registry, tx_delta, tx_snap
from test_pricegap_grid import cfg, spike_then_revert

NT = os.name == "nt"


def _on_c(p):
    if isinstance(p, int):
        return True
    s = os.fsdecode(os.fspath(p)).replace("/", "\\")
    if s.startswith("\\\\?\\"):
        s = s[4:]
    return s[:2].lower() == "c:"


@contextlib.contextmanager
def c_only():
    """Fail the test if any guarded filesystem call names a path outside C:."""
    names = ("lstat", "stat", "mkdir", "makedirs", "scandir", "listdir", "rename",
             "replace", "unlink")
    real = {n: getattr(os, n) for n in names}

    def wrap(n):
        def f(p, *a, **kw):
            if not _on_c(p):
                raise AssertionError("filesystem call %s outside C: %r" % (n, p))
            return real[n](p, *a, **kw)
        return f
    with contextlib.ExitStack() as st:
        for n in names:
            st.enter_context(mock.patch.object(os, n, wrap(n)))
        yield


def junction(link, target):
    import _winapi
    _winapi.CreateJunction(str(target), str(link))


class PathStringTests(unittest.TestCase):
    BAD = [r"E:\nb", r"D:\nb", "e:/nb", r"relative\x", r"C:relative", r"\\server\share\x",
           r"\\?\UNC\server\share\x", r"\\.\C:\x", r"\\.\PhysicalDrive0",
           r"\\?\GLOBALROOT\Device\HarddiskVolume3\x", r"\\?\Volume{0000-1111}\x",
           r"C:\x\..\..\E:\y", r"C:\data:stream", r"C:\x\NUL", r"C:\CON\x",
           r"C:\x\com1.txt", "C:\\x\x00E:\\y", r"C:\x\LPT9"]
    GOOD = [r"C:\nb\l2", "c:/nb/l2", r"\\?\C:\nb\l2", r"C:\nb\..\l2", r"C:\a.b\c d"]

    @unittest.skipUnless(NT, "Windows path rules")
    def test_refused_strings_never_reach_the_filesystem(self):
        with c_only(), mock.patch.object(Path, "resolve",
                                         side_effect=AssertionError("resolve")):
            for p in self.BAD:
                with self.assertRaises(ValueError, msg=p):
                    l2r.check_root(p)

    @unittest.skipUnless(NT, "Windows path rules")
    def test_plain_c_paths_pass_the_string_check(self):
        for p in self.GOOD:
            l2r.check_root(p, fs=False)


@unittest.skipUnless(NT, "junctions are a Windows feature")
class ReparsePointTests(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()                  # C:\Users\...\Temp
        self.addCleanup(d.cleanup)
        self.base = Path(d.name)
        self.target = self.base / "target"                 # also on C:
        self.target.mkdir()

    def test_a_junction_root_is_refused(self):
        link = self.base / "link"
        junction(link, self.target)
        with c_only():
            with self.assertRaises(ValueError) as cm:
                l2r.L2Store(str(link), registry())
            self.assertIn("REPARSE_POINT", str(cm.exception))
            with self.assertRaises(ValueError):
                l2r.verify_store(str(link))

    def test_a_junction_ancestor_is_refused(self):
        link = self.base / "link"
        junction(link, self.target)
        (self.target / "sub").mkdir()
        with c_only(), self.assertRaises(ValueError) as cm:
            l2r.L2Store(str(link / "sub"), registry())
        self.assertIn("REPARSE_POINT", str(cm.exception))

    def test_a_junction_inside_the_store_is_refused(self):
        root = self.base / "store"
        root.mkdir()
        junction(root / "segments", self.target)
        with c_only(), self.assertRaises(ValueError) as cm:
            l2r.L2Store(str(root), registry())
        self.assertIn("REPARSE_POINT", str(cm.exception))

    def test_a_junction_planted_after_start_stops_the_store(self):
        root = self.base / "store"
        e = Env(self, segment_seconds=10.0)
        e.root, e.store = str(root), None
        with c_only():
            e.store = e.open()
            e.store.start(SYNCED)
            e.store.frame(*TX, tx_snap(1, T0))
            e.store.rec.rotate()                           # sealed; next write opens
            day = next((root / "segments").iterdir())
            import datetime
            nxt = datetime.datetime.fromtimestamp(e.clk.t + 86400, datetime.timezone.utc)
            junction(root / "segments" / nxt.strftime("%Y%m%d"), self.target)
            e.clk.adv(86400)                               # the next segment: new day
            self.assertFalse(e.store.frame(*TX, tx_delta(2, 1, e.clk.t)))
            self.assertIn("REPARSE_POINT", e.store.failed or "")
            self.assertEqual(list(self.target.iterdir()), [])  # nothing written there
            self.assertTrue(day.exists())

    def test_a_symlink_root_is_refused_when_symlinks_are_allowed(self):
        link = self.base / "sym"
        try:
            os.symlink(str(self.target), str(link), target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlink creation not permitted for this user")
        with c_only(), self.assertRaises(ValueError):
            l2r.L2Store(str(link), registry())


class ProvenanceTrustTests(unittest.TestCase):
    def live_report(self, **ev):
        """A report whose header DECLARES live, without the evidence chain."""
        base = dict(status="OK", sessions={"S1": dict(
            header=dict(source=l2r.LIVE_SOURCE, clock=SYNCED), ended=True,
            evidence=ev)})
        return base

    def test_a_declared_live_source_alone_is_not_evidence(self):
        label, reasons = l2r.run_provenance(self.live_report(), None, 0.95, 0.9)
        self.assertEqual(label, l2r.DEGRADED)
        self.assertTrue(any(r.startswith("EVIDENCE_") for r in reasons), reasons)

    def test_each_evidence_item_is_required(self):
        full = l2r.example_complete_evidence()             # in-memory, for the rule test
        ok = {l2r.EXAMPLE_ADAPTER_SHA}
        label, reasons = l2r.run_provenance(self.live_report(**full), None, 0.95, 0.9,
                                            approved=ok)
        self.assertEqual((label, reasons), (l2r.RECORDED, []))
        for k in l2r.EVIDENCE_ITEMS:
            ev = dict(full)
            ev.pop(k)
            label, reasons = l2r.run_provenance(self.live_report(**ev), None, 0.95, 0.9,
                                                approved=ok)
            self.assertEqual(label, l2r.DEGRADED, k)
            self.assertIn("EVIDENCE_MISSING %s" % k, reasons)

    def test_the_repository_approves_no_adapter_today(self):
        self.assertEqual(l2r.load_approved(), set())
        ev = l2r.example_complete_evidence()
        _, reasons = l2r.run_provenance(self.live_report(**ev), None, 0.95, 0.9)
        self.assertIn("EVIDENCE_ADAPTER_NOT_APPROVED", reasons)

    def test_an_unapproved_adapter_hash_is_refused(self):
        ev = l2r.example_complete_evidence()
        ev["adapter"] = dict(ev["adapter"], code_sha256="0" * 64)
        _, reasons = l2r.run_provenance(self.live_report(**ev), None, 0.95, 0.9)
        self.assertIn("EVIDENCE_ADAPTER_NOT_APPROVED", reasons)

    def test_an_endpoint_outside_the_allowlist_is_refused(self):
        ev = l2r.example_complete_evidence()
        ev["endpoints"] = {"txflow": "wss://evil.example/ws"}
        _, reasons = l2r.run_provenance(self.live_report(**ev), None, 0.95, 0.9)
        self.assertIn("EVIDENCE_ENDPOINT_NOT_ALLOWED txflow", reasons)

    def rewrite_consistently(self, root, edit):
        """An attacker-consistent rewrite: edit records, then fix the segment AND the
        manifest sha256, so only the hash chain can notice."""
        rep = l2r.verify_store(root)
        seg = Path(root) / rep["segments"][0]["file"]
        lines = gzip.decompress(seg.read_bytes()).decode().splitlines()
        lines = edit(lines)
        data = gzip.compress(("\n".join(lines) + "\n").encode())
        seg.write_bytes(data)
        mf = Path(root) / "manifest.jsonl"
        out = []
        for line in mf.read_text().splitlines():
            e = json.loads(line)
            if e["file"].replace("\\", "/") == rep["segments"][0]["file"]:
                e["sha256"], e["bytes"] = hashlib.sha256(data).hexdigest(), len(data)
            out.append(json.dumps(e))
        mf.write_text("\n".join(out) + "\n")

    def test_a_consistently_rewritten_record_breaks_the_chain(self):
        e = Env(self)
        e.run(60)

        def edit(lines):
            r = json.loads(lines[1])                       # the txflow snapshot
            before = r["payload"]["frame"]
            r["payload"]["frame"] = before.replace('"100.0"', '"90.0"')
            self.assertNotEqual(before, r["payload"]["frame"])
            lines[1] = json.dumps(r, separators=(",", ":"))
            return lines
        self.rewrite_consistently(e.root, edit)
        rep = l2r.verify_store(e.root)
        self.assertEqual(rep["status"], "FAILED")
        self.assertTrue(any(p.startswith("CHAIN_BROKEN") for p in rep["problems"]))

    def test_a_deleted_record_breaks_the_chain(self):
        e = Env(self)
        e.run(60)
        self.rewrite_consistently(e.root, lambda lines: lines[:3] + lines[4:])
        rep = l2r.verify_store(e.root)
        self.assertEqual(rep["status"], "FAILED")
        self.assertTrue(any(p.startswith("CHAIN_BROKEN") for p in rep["problems"]))

    def test_mock_sessions_stay_mock_whatever_the_evidence(self):
        ev = l2r.example_complete_evidence()
        rep = self.live_report(**ev)
        rep["sessions"]["S1"]["header"]["source"] = l2r.MOCK_SOURCE
        _, reasons = l2r.run_provenance(rep, None, 0.95, 0.9)
        self.assertIn("SOURCE_MOCK", reasons)

    def test_store_records_carry_the_evidence_skeleton(self):
        e = Env(self)
        e.run(30)
        rep = l2r.verify_store(e.root)
        (s,) = rep["sessions"].values()
        ev = s["evidence"]
        self.assertTrue(ev["chain"]["ok"])
        self.assertEqual(ev["code"]["files"].keys(),
                         {"v2/l2_recorder.py", "v2/l2_book.py", "v2/network_policy.py",
                          "v2/ws_readonly.py"})
        self.assertNotIn("seal", ev)                       # no owner key in tests
        label, reasons = l2r.run_provenance(rep, None, 0.95, 0.9)
        self.assertIn("SOURCE_MOCK", reasons)


class SimulatedFillTests(unittest.TestCase):
    FORBIDDEN = {"order_id", "exchange_order_id", "trade_id", "exchange_trade_id",
                 "tx_hash", "confirmed", "executed_on_exchange", "venue_fill_id"}

    def keys(self, obj):
        if isinstance(obj, dict):
            for k, v in obj.items():
                yield k
                yield from self.keys(v)
        elif isinstance(obj, list):
            for v in obj:
                yield from self.keys(v)

    def test_every_fill_and_result_is_marked_simulated(self):
        for prov in ("MOCK", pg.RECORDED):
            r = pg.backtest(spike_then_revert(), cfg(), prov)
            self.assertTrue(r["tranches"])
            self.assertEqual(r["execution"], pg.SIMULATED_EXECUTION)
            self.assertIn("SIMULATED", r["label"])
            for t in r["tranches"]:
                self.assertEqual(t["execution"], pg.SIMULATED_EXECUTION)
                for f in t["fills"]:
                    self.assertEqual(f["execution"], pg.SIMULATED_EXECUTION)
                    self.assertEqual(f["fill_basis"], "DEPTH_WALK_ON_OBSERVED_BOOK")
            self.assertFalse(self.FORBIDDEN & set(self.keys(r)))

    def test_recorded_metrics_are_labelled_as_simulated(self):
        r = pg.backtest(spike_then_revert(), cfg(), pg.RECORDED)
        self.assertEqual(r["metrics"]["execution"], pg.SIMULATED_EXECUTION)
        self.assertIn("not exchange executions", r["metrics"]["basis"])


if __name__ == "__main__":
    unittest.main()
