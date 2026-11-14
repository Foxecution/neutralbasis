"""V3: the REAL unhedged time of a two-leg entry (not only the expected latency).
MOCK books and a controlled clock; offline."""
import os
import tempfile
import unittest
from unittest import mock

import bot
import wide_paper
from test_wide_paper import FakeSource, T0, book, candles, row


class HedgeTimeoutTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.store = bot.Store(os.path.join(self.dir.name, "p.sqlite3"))
        self.addCleanup(self.store.db.close)
        self.clock = T0
        for p in (mock.patch.object(bot, "now", lambda: self.clock),
                  mock.patch.object(wide_paper, "now", lambda: self.clock),
                  mock.patch.object(wide_paper.capabilities, "pair_blockers", lambda *a: [])):
            p.start()
            self.addCleanup(p.stop)
        self.src = FakeSource()
        self.stall = {}            # extra seconds a sleep takes, by call number
        self.calls = 0
        self.desk = wide_paper.WidePaper(self.store, self.src, sleep=self.sleep)
        # setup_pair (as in test_wide_paper): long Hyperliquid, short Binance
        self.src.rows = [row("Hyperliquid", rate=-0.0001, interval=3600, fee=0.00045),
                         row("Binance", rate=0.0008, interval=28800, fee=0.0005)]
        for v in ("Hyperliquid", "Binance"):
            self.src.books[(v, "BTC")] = book(100.0, T0)
            self.src.history[(v, "BTC")] = candles(T0)
        for v, r, iv in (("Hyperliquid", -0.0001, 3600), ("Binance", 0.0008, 28800)):
            self.src.rates[(v, "BTC")] = [dict(ts=t, rate=r, value=None, audit_id=None)
                                          for t in range(T0 - 30 * 86400 + iv, T0 + 1, iv)]

    def sleep(self, s):
        self.calls += 1
        self.clock += s + self.stall.get(self.calls, 0.0)

    def kinds(self):
        return [k for (k,) in self.store.db.execute("select kind from events")]

    def test_baseline_entry_opens_within_the_cap(self):
        self.desk.cycle()
        (p,) = self.desk.positions
        self.assertLessEqual(p["hedge_gap_s"], self.desk.unhedged_cap())
        self.assertNotIn("hedge_gap_breach", p)

    def test_stall_before_the_second_leg_is_a_hedge_timeout_recovery(self):
        # The expected latency (0.75 s floor) passes the 3 s pre-entry check, but the
        # process stalls 8 s before sending the second leg: the real clock decides.
        self.assertIsNone(self.desk.leg_latency_reason(dict(long="Hyperliquid",
                                                            short="Binance")))
        self.stall = {2: 8.0}
        self.desk.cycle()
        self.assertEqual(self.desk.positions, [])
        (p,) = self.desk.closed
        self.assertTrue(p["close_reason"].startswith(wide_paper.LEG_RECOVERY_PREFIX))
        self.assertIn(wide_paper.HEDGE_TIMEOUT, p["close_reason"])
        self.assertEqual(len(p["legs"]), 1)                  # the second was never sent
        self.assertEqual(wide_paper.outcome_of(p), wide_paper.OUTCOME_LEG_RECOVERY)
        self.assertFalse(wide_paper.is_win(p))
        self.assertIn("WIDE_RECOVERY", self.kinds())

    def test_slow_second_fill_is_kept_as_the_hedge_and_flagged(self):
        # The second leg's book read itself takes 9 s: the hedge exists, so it is kept,
        # but the real unhedged time is over the cap and reported.
        base, seen = self.src.book, {}

        def slow(v, a):
            seen[v] = seen.get(v, 0) + 1
            if v == "Binance" and seen[v] > 2:
                self.clock += 9.0
            return base(v, a)
        self.src.book = slow
        self.desk.cycle()
        (p,) = self.desk.positions
        self.assertGreater(p["hedge_gap_s"], self.desk.unhedged_cap())
        self.assertTrue(p["hedge_gap_breach"])
        self.assertIn("WIDE_HEDGE_GAP_BREACH", self.kinds())

    def test_expected_latency_check_alone_does_not_bound_real_time(self):
        # Evidence for the brief's question: the 3 s expected-latency gate passed here
        # (fast measured venues) while the real gap was 9+ s; only the real-clock
        # checks above catch it.
        self.assertIsNone(self.desk.leg_latency_reason(dict(long="Hyperliquid",
                                                            short="Binance")))
        self.assertLess(self.desk.latency("Binance"), 3.0)

    def test_cap_is_configurable_and_bounded(self):
        self.assertEqual(wide_paper.WIDE_DEFAULTS["wide_max_unhedged_s"], 5.0)
        self.assertEqual(wide_paper.LIMITS["wide_max_unhedged_s"], (1, 120))
        self.desk.cfg["wide_max_unhedged_s"] = 20.0
        self.stall = {2: 8.0}
        self.desk.cycle()
        (p,) = self.desk.positions                            # 8.75 s < 20 s: opened
        self.assertEqual(len(p["legs"]), 2)


if __name__ == "__main__":
    unittest.main()
