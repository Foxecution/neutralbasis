"""V3 phase C preflight: read-only, C: only, clock parsing (fake command runners)."""
import subprocess
import unittest
from collections import namedtuple
from unittest import mock

from tools import v3_preflight as pf

U = namedtuple("U", "total used free")


def runner(status_out, status_rc, sc_out):
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        if cmd[:2] == ["w32tm", "/query"]:
            return subprocess.CompletedProcess(cmd, status_rc, status_out.encode(), b"")
        if cmd[:2] == ["sc", "query"]:
            return subprocess.CompletedProcess(cmd, 0, sc_out.encode(), b"")
        raise AssertionError("unexpected command %r" % cmd)
    return run, calls


class PreflightTests(unittest.TestCase):
    def test_stopped_time_service_is_a_blocker(self):
        run, calls = runner("The service has not been started. (0x80070426)", 1,
                            "SERVICE_NAME: w32time\n        STATE              : 1  STOPPED\n")
        c = pf.clock(run)
        self.assertEqual((c["service"], c["synced"], c["verdict"]),
                         ("STOPPED", False, "BLOCKER"))
        self.assertIsNone(c["offset_s"])
        for cmd in calls:                                  # queries only, never a change
            self.assertNotIn("/resync", cmd)
            self.assertNotIn("start", cmd)

    def test_synced_clock_still_has_an_unknown_offset(self):
        run, _ = runner("Leap Indicator: 0(no warning)\nSource: time.windows.com\n"
                        "Last Successful Sync Time: 14.11.2026 10:00:00\n", 0,
                        "        STATE              : 4  RUNNING\n")
        c = pf.clock(run)
        self.assertEqual((c["service"], c["synced"], c["verdict"]),
                         ("RUNNING", True, "OK_OFFSET_UNKNOWN"))
        self.assertIn("UNKNOWN", c["offset_note"])

    def test_only_c_is_queried(self):
        seen = []

        def usage(p):
            seen.append(p)
            return U(200e9, 180e9, 20e9)
        with mock.patch.object(pf.os.path, "isdir", return_value=False):
            d = pf.disk(usage=usage)
        self.assertEqual(seen, ["C:\\"])
        self.assertTrue(all(k.upper().startswith("C:") for k in d["data_dirs"]))
        self.assertTrue(all(x.upper().startswith("C:") for x in pf.DATA_DIRS))

    def test_capacity_respects_the_free_space_floor(self):
        cap = pf.capacity(free_gb=6.0)                     # 1 GB usable above the floor
        self.assertEqual(cap["usable_gb"], 1.0)
        fits = {k: v["fits_free_space"] for k, v in cap["scenarios"].items()}
        self.assertTrue(fits["low (2 pairs, snapshots 1/s, 20 levels)"])
        self.assertFalse(fits["high (5 pairs, deltas 20/s)"])


if __name__ == "__main__":
    unittest.main()
