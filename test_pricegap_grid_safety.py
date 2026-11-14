"""V3 grid engine safety regressions (MOCK fixtures; mechanics only, NOT a backtest).

Each test pins one engineering defect of the first grid version:
  chronology   fills happen when the order ARRIVES, on the book known at that moment;
               no decision or fill may use a later snapshot
  states       PENDING / PARTIALLY_FILLED / FILLED / EXITING / EXIT_INCOMPLETE / RECOVERY
  partial exit the remaining quantity, margin and exposure are kept and recovered
  liquidity    one book version's depth is consumed once, not once per tranche
  capital      every live state (incl. PENDING and RECOVERY) holds its margin
  exposure     global asset / venue / position limits across pairs
  costs        fees, slippage, funding and recovery (hedge) costs kept apart
  outcomes     recovery results are never strategy results
"""
import math
import unittest

from v2 import pricegap_grid as pg
from test_pricegap_grid import STEP, T0, bk, cfg, snap, spike_then_revert


def at(k):
    return T0 + k * STEP


def thin(m, side, qty, t, half=0.01):
    """MOCK book whose `side` holds only `qty` at the touch."""
    b = dict(bids=[(m - half, 1e6)], asks=[(m + half, 1e6)], received=t, ts=t,
             kind="executable_l2")
    b[side] = [(b[side][0][0], qty)]
    return b


def rename(stream, old, new):
    out = []
    for s in stream:
        books = dict(s["books"])
        books[new] = books.pop(old)
        out.append(dict(ts=s["ts"], books=books))
    return out


def fills(tr, role):
    return [f for f in tr["fills"] if f["role"] == role]


class ChronologyTests(unittest.TestCase):
    def test_fill_happens_at_arrival_on_the_book_known_then(self):
        # MOCK books are 60 s apart, so the age limit is widened to one step here
        c = cfg(quantiles=(0.90,), latency_s={"X": 90.0, "Y": 30.0}, max_book_age_s=STEP,
                max_unhedged_s=60.0)
        tr = pg.backtest(spike_then_revert(), c, "MOCK")["tranches"][0]
        (lg,), (sh,) = fills(tr, "entry_long"), fills(tr, "entry_short")
        self.assertAlmostEqual(lg["at"], at(70) + 90)            # sent at decision
        self.assertAlmostEqual(sh["at"], at(70) + 120)           # sent at leg-1 fill
        for f in tr["fills"]:
            self.assertLessEqual(f["book_ts"], f["at"])          # never a later book
            self.assertLess(f["at"] - f["book_ts"], STEP)        # the latest one

    def test_trace_is_chronological_and_exits_follow_the_fill(self):
        c = cfg(quantiles=(0.90,), latency_s={"X": 240.0, "Y": 0.0})
        g = pg.Grid(c, spike_then_revert(), "MOCK")
        g.run()
        ts = [e["t"] for e in g.trace]
        self.assertEqual(ts, sorted(ts))
        for tr in g.tranches:
            hist = tr.history
            self.assertEqual([t for t, _ in hist], sorted(t for t, _ in hist))
            filled = [t for t, s in hist if s == pg.FILLED]
            for t, s in hist:
                if s == pg.EXITING:
                    self.assertTrue(filled and t >= filled[0])

    def test_an_order_in_flight_at_the_end_stays_pending(self):
        c = cfg(quantiles=(0.90,), latency_s={"X": 240.0, "Y": 0.0})
        r = pg.backtest(spike_then_revert()[:72], c, "MOCK")     # ends at T71
        self.assertEqual([t["status"] for t in r["tranches"]], [pg.PENDING])
        self.assertEqual(r["tranches"][0]["fills"], [])

    def test_a_stale_book_at_arrival_fills_nothing(self):
        # 30 s latency on 60 s MOCK books: the book at arrival is 30 s old > 5 s limit
        c = cfg(quantiles=(0.90,), latency_s={"X": 30.0, "Y": 0.0})
        r = pg.backtest(spike_then_revert(), c, "MOCK")
        tr = r["tranches"][0]
        self.assertEqual((tr["status"], tr["fills"]), (pg.CANCELLED, []))
        self.assertIn("BOOK_STALE", tr["exit_reason"])
        self.assertIn("ENTRY_NO_FILL", r["rejections"])

    def test_out_of_order_stream_is_refused(self):
        s = spike_then_revert()
        g = pg.Grid(cfg(), iter([s[1], s[0]]), "MOCK")
        with self.assertRaises(ValueError):
            g.run()


class StateTests(unittest.TestCase):
    def test_normal_tranche_walks_every_state(self):
        c = cfg(quantiles=(0.90,), latency_s={"X": 30.0, "Y": 30.0}, max_book_age_s=STEP,
                max_unhedged_s=60.0)
        tr = pg.backtest(spike_then_revert(), c, "MOCK")["tranches"][0]
        self.assertEqual([s for _, s in tr["history"]],
                         [pg.PENDING, pg.PARTIALLY_FILLED, pg.FILLED, pg.EXITING, pg.CLOSED])
        self.assertEqual(tr["outcome"], pg.STRATEGY_EXIT)

    def exit_thin_stream(self):
        # leg 1 (X) is 60 s late: entry fills at T71; exit decided T73; the X exit leg
        # arrives at T74 where only 3 of 10 bids exist
        s = spike_then_revert()
        s[74] = snap(at(74), 100.0, 100.0, over={"X": thin(100.0, "bids", 3.0, at(74))})
        return s, cfg(quantiles=(0.90,), latency_s={"X": 60.0, "Y": 0.0}, asset="A")

    def test_partial_exit_keeps_quantity_margin_and_exposure(self):
        s, c = self.exit_thin_stream()
        book = pg.ExposureBook(pg.ExposureLimits(max_asset_usd=1e9))
        g = pg.Grid(c, s[:75], "MOCK", exposure=book)            # ends at T74
        r = g.run()
        tr = r["tranches"][0]
        self.assertEqual(tr["status"], pg.EXIT_INCOMPLETE)
        self.assertAlmostEqual(sum(f["qty"] for f in fills(tr, "exit_long")), 3.0)
        self.assertAlmostEqual(tr["remaining"]["long"], 7.0)
        self.assertAlmostEqual(tr["remaining"]["short"], 0.0)
        self.assertAlmostEqual(tr["unhedged_qty"], 7.0)
        self.assertGreater(tr["margin_reserved"], 0)
        self.assertGreater(book.asset_total("A"), 0)
        self.assertGreater(g.reserved_margin(), 0)

    def test_exit_incomplete_is_recovered_and_never_a_strategy_win(self):
        s, c = self.exit_thin_stream()
        book = pg.ExposureBook(pg.ExposureLimits(max_asset_usd=1e9))
        r = pg.Grid(c, s, "RECORDED_SYNCHRONIZED_L2", exposure=book).run()
        tr = r["tranches"][0]
        self.assertEqual((tr["status"], tr["outcome"]), (pg.CLOSED, pg.EXIT_RECOVERY))
        self.assertIn(pg.EXIT_INCOMPLETE, [x for _, x in tr["history"]])
        self.assertAlmostEqual(sum(f["qty"] for f in fills(tr, "exit_recovery")), 7.0)
        self.assertEqual(tr["remaining"], dict(long=0.0, short=0.0))
        self.assertFalse(tr["is_win"])
        self.assertEqual((r["counts"]["strategy_closed"], r["counts"]["exit_recovery"]), (0, 1))
        self.assertEqual(r["metrics"], pg.INSUFFICIENT_EVIDENCE)  # no strategy exits
        self.assertEqual(book.asset_total("A"), 0)                 # released at close


class LiquidityTests(unittest.TestCase):
    def test_one_book_version_is_not_consumed_twice(self):
        s = spike_then_revert()
        x = dict(bids=[(99.99, 1e6)], asks=[(100.01, 15.0), (100.50, 1e6)],
                 received=at(70), ts=at(70), kind="executable_l2")
        s[70] = snap(at(70), 100.0, 100.4, over={"X": x})
        r = pg.backtest(s, cfg(), "MOCK")                          # two levels cross at T70
        legs = [fills(t, "entry_long")[0] for t in r["tranches"] if t["long"] == "X"]
        self.assertEqual(len(legs), 2)
        at_touch = sum(min(f["qty"], 15.0) for f in legs if f["px"] <= 100.01 + 1e-9)
        self.assertLessEqual(at_touch, 15.0 + 1e-9)
        self.assertGreater(legs[1]["px"], 100.01 + 1e-6)           # walked deeper


class CapitalTests(unittest.TestCase):
    def recovery_stream(self):
        # leg 2 (Y, 60 s) finds no bids at T71; the X unwind finds no bids at T71 either,
        # so the tranche stays in RECOVERY until the T72 book
        s = spike_then_revert()
        dead = dict(bids=[(50.0, 1e-13)], received=at(71), ts=at(71), kind="executable_l2")
        s[71] = snap(at(71), 100.0, 100.4, over={"X": dict(dead, asks=[(100.01, 1e6)]),
                                                 "Y": dict(dead, asks=[(100.41, 1e6)])})
        return s, cfg(capital_usdc=1000.0, latency_s={"X": 0.0, "Y": 60.0},
                      max_unhedged_s=120.0)

    def test_recovery_keeps_its_margin_and_exposure(self):
        s, c = self.recovery_stream()
        r = pg.backtest(s[:72], c, "MOCK")                         # ends at T71
        (tr,) = r["tranches"]
        self.assertEqual(tr["status"], pg.RECOVERY)
        self.assertAlmostEqual(tr["remaining"]["long"], 10.0)
        r = pg.backtest(s, c, "MOCK")
        self.assertEqual(len(r["tranches"]), 1)                    # no new tranche meanwhile
        self.assertEqual(r["tranches"][0]["outcome"], pg.LEG_RECOVERY)
        self.assertGreaterEqual(r["rejections"]["RESERVE_CAPITAL"], 2)

    def test_a_recovery_that_never_fills_is_flagged_stuck_and_stays_live(self):
        s, c = self.recovery_stream()
        c.max_recovery_s = 120.0
        for k in range(71, len(s)):                                # X never has bids again
            x = s[k]["books"]["X"]
            s[k]["books"]["X"] = dict(x, bids=[(50.0, 1e-13)])
        r = pg.backtest(s, c, "MOCK")
        (tr,) = r["tranches"]
        self.assertEqual((tr["status"], tr["stuck"]), (pg.RECOVERY, True))
        self.assertAlmostEqual(tr["remaining"]["long"], 10.0)
        self.assertEqual(r["counts"]["stuck"], 1)
        self.assertGreater(r["reserved_margin"], 0)

    def test_every_live_state_holds_margin(self):
        c = cfg()
        g = pg.Grid(c, [], "MOCK")
        for k, st in enumerate(pg.LIVE_STATES + (pg.CLOSED, pg.CANCELLED)):
            t = pg.Tranche("T%d" % k, 0, 0.0, "X", "Y", T0)
            t.status = st
            g.tranches.append(t)
        self.assertAlmostEqual(g.reserved_margin(),
                               len(pg.LIVE_STATES) * c.tranche_margin())


class ExposureTests(unittest.TestCase):
    def pair(self, asset_a, asset_b, limits):
        book = pg.ExposureBook(limits)
        c1 = cfg(quantiles=(0.90,), asset=asset_a)
        c2 = cfg(quantiles=(0.90,), asset=asset_b, venue_y="Z",
                 fee={"X": 0.0002, "Z": 0.0002}, latency_s={"X": 0.0, "Z": 0.0})
        g1 = pg.Grid(c1, spike_then_revert(), "MOCK", exposure=book)
        g2 = pg.Grid(c2, rename(spike_then_revert(), "Y", "Z"), "MOCK", exposure=book)
        return book, pg.replay([g1, g2])

    def test_asset_limit_spans_pairs(self):
        book, (r1, r2) = self.pair("A", "A", pg.ExposureLimits(max_asset_usd=2000.0))
        self.assertEqual(len(r1["tranches"]), 1)
        self.assertEqual(r2["tranches"], [])
        self.assertIn("EXPOSURE_ASSET", r2["rejections"])
        self.assertEqual(book.asset_total("A"), 0)                 # released after exit

    def test_venue_limit_spans_assets(self):
        _, (r1, r2) = self.pair("A", "B", pg.ExposureLimits(max_venue_usd=1000.0))
        self.assertEqual(len(r1["tranches"]), 1)
        self.assertIn("EXPOSURE_VENUE", r2["rejections"])

    def test_position_limit(self):
        _, (r1, _) = self.pair("A", "B", pg.ExposureLimits(max_position_usd=500.0))
        self.assertEqual(r1["tranches"], [])
        self.assertIn("EXPOSURE_POSITION", r1["rejections"])

    def test_unknown_asset_fails_closed(self):
        _, (r1, _) = self.pair(None, None, pg.ExposureLimits(max_asset_usd=1e9))
        self.assertIn("EXPOSURE_ASSET_UNKNOWN", r1["rejections"])


class CostTests(unittest.TestCase):
    def partial_stream(self):
        s = spike_then_revert()
        s[70] = snap(at(70), 100.0, 100.4, over={"Y": thin(100.4, "bids", 3.0, at(70))})
        return s, cfg(quantiles=(0.90,), net_target_usd=0.10)

    def test_fees_slippage_funding_and_recovery_are_separate(self):
        s, c = self.partial_stream()
        tr = pg.backtest(s, c, "MOCK")["tranches"][0]
        k = tr["costs"]
        strat = [f for f in tr["fills"] if f["role"] in pg.STRATEGY_ROLES]
        (u,) = fills(tr, "unwind")
        self.assertEqual(tr["outcome"], pg.STRATEGY_EXIT)
        self.assertAlmostEqual(k["fees_strategy"], sum(f["fee"] for f in strat))
        self.assertAlmostEqual(k["fees_recovery"], u["fee"])
        self.assertAlmostEqual(k["slippage_strategy"], sum(f["slippage"] for f in strat))
        self.assertAlmostEqual(k["slippage_recovery"], u["slippage"])
        self.assertAlmostEqual(k["price_pnl_recovery"], 7.0 * (99.99 - 100.01))
        self.assertEqual((k["funding"], k["funding_status"]), (0.0, "NOT_PROVIDED"))
        self.assertAlmostEqual(tr["net"], k["price_pnl_strategy"] + k["price_pnl_recovery"]
                               + k["funding"] - k["fees_strategy"] - k["fees_recovery"])

    def test_settled_funding_events_are_booked_apart(self):
        s, c = self.partial_stream()
        s.append(dict(ts=at(71) + 1, kind="funding", venue="Y", rate=0.0001, px=100.4))
        k = pg.backtest(s, c, "MOCK")["tranches"][0]["costs"]
        self.assertAlmostEqual(k["funding"], 0.0001 * 3.0 * 100.4)   # short Y receives
        self.assertEqual(k["funding_status"], "PARTIAL")             # X never provided

    def test_unvalued_funding_is_not_booked(self):
        s, c = self.partial_stream()
        s.append(dict(ts=at(71) + 1, kind="funding", venue="Y", rate=0.0001))
        r = pg.backtest(s, c, "MOCK")
        self.assertEqual(r["tranches"][0]["costs"]["funding"], 0.0)
        self.assertIn("FUNDING_UNVALUED", r["rejections"])


if __name__ == "__main__":
    unittest.main()
