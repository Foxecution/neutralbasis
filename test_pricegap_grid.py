"""V3 phase D: Price GAP adaptive grid mechanics on MOCK synchronized books.
These are mechanics tests, NOT a backtest: every result here is labelled
INSUFFICIENT_EVIDENCE by construction (provenance MOCK)."""
import math
import unittest

from v2 import pricegap_grid as pg

T0 = 1_800_000_000.0
STEP = 60.0


def bk(m, half=0.01, depth=1e6, received=None, kind="executable_l2", ts=None):
    return dict(bids=[(m - half, depth)], asks=[(m + half, depth)], received=received,
                ts=ts, kind=kind)


def snap(t, mx, my, **kw):
    over = kw.pop("over", {})
    books = {"X": bk(mx, received=t, ts=t), "Y": bk(my, received=t, ts=t)}
    books.update(over)
    return dict(ts=t, books=books)


def cfg(**kw):
    base = dict(venue_x="X", venue_y="Y", tranche_usdc=1000.0, capital_usdc=10000.0,
                reserve_frac=0.30, quantiles=(0.90, 0.97), net_target_usd=0.50,
                stop_bp=200.0, max_hold_s=6 * 3600, max_open_tranches=4,
                fee={"X": 0.0002, "Y": 0.0002}, latency_s={"X": 0.0, "Y": 0.0},
                history_s=3600.0, min_history_points=50, min_coverage=0.9,
                sample_every_s=STEP, level_refresh_s=STEP)
    base.update(kw)
    return pg.GridConfig(**base)


def history(n=70, wiggle=0.0002):
    """MOCK: X at 100, Y at 100 * (1 +/- wiggle) alternating: a quiet gap."""
    return [snap(T0 + k * STEP, 100.0, 100.0 * (1 + (wiggle if k % 2 else -wiggle)))
            for k in range(n)]


def spike_then_revert(n_hist=70, spike=0.004, hold=3):
    s = history(n_hist)
    t = T0 + n_hist * STEP
    for k in range(hold):
        s.append(snap(t + k * STEP, 100.0, 100.0 * (1 + spike)))      # Y rich: long X/short Y
    t += hold * STEP
    for k in range(5):
        s.append(snap(t + k * STEP, 100.0, 100.0))                   # back to normal
    return s


class GridTests(unittest.TestCase):
    def run_grid(self, stream, c=None, provenance="MOCK"):
        return pg.backtest(stream, c or cfg(), provenance)

    def test_no_history_means_no_entry(self):
        r = self.run_grid(spike_then_revert(n_hist=10))
        self.assertEqual(r["counts"]["attempts"], 0)
        self.assertGreater(r["rejections"][pg.INSUFFICIENT_HISTORY], 0)

    def test_mock_data_is_never_a_backtest(self):
        r = self.run_grid(spike_then_revert())
        self.assertEqual(r["status"], pg.INSUFFICIENT_EVIDENCE)
        self.assertEqual(r["metrics"], pg.INSUFFICIENT_EVIDENCE)
        self.assertIn("NOT A BACKTEST", r["label"])
        self.assertEqual(pg.backtest([], cfg(), "MOCK")["status"], pg.INSUFFICIENT_EVIDENCE)

    def test_each_level_is_an_independent_tranche_with_its_own_exit(self):
        r = self.run_grid(spike_then_revert())
        trs = [t for t in r["tranches"] if t["long"] == "X"]
        self.assertEqual(len(trs), 2)                         # two levels crossed
        self.assertEqual(len({t["id"] for t in trs}), 2)
        for t in trs:
            self.assertEqual(t["outcome"], "STRATEGY_EXIT")
            self.assertEqual(t["exit_reason"], "NET_TARGET")
            roles = sorted(f["role"] for f in t["fills"])
            self.assertEqual(roles, ["entry_long", "entry_short", "exit_long", "exit_short"])
            # four taker fees, own accounting; net = price PnL - fees
            self.assertAlmostEqual(t["fees"], sum(f["fee"] for f in t["fills"]))
            self.assertAlmostEqual(t["net"], t["price_pnl"] - t["fees"])
            self.assertGreaterEqual(t["net"], 0.50 - 1e-9)

    def test_exit_waits_for_the_net_target_after_all_costs(self):
        c = cfg(net_target_usd=50.0)                           # unreachable target
        r = self.run_grid(spike_then_revert(), c)
        self.assertTrue(all(t["status"] == pg.FILLED for t in r["tranches"]))

    def test_levels_never_use_the_decision_or_later_snapshots(self):
        base = spike_then_revert()
        g1 = pg.Grid(cfg(), base, "MOCK")
        g1.run()
        first = g1.tranches[0]
        # replace every snapshot after the first decision with garbage
        cut = [s for s in base if s["ts"] <= first.decided_at]
        junk = [snap(s["ts"], 100.0, 130.0) for s in base if s["ts"] > first.decided_at]
        g2 = pg.Grid(cfg(), cut + junk, "MOCK")
        g2.run()
        self.assertEqual((g2.tranches[0].decided_at, g2.tranches[0].level_gap),
                         (first.decided_at, first.level_gap))
        lv = next(x for x in g1.level_log if x["status"] == "OK")
        self.assertLess(lv["max"], 0.004)                      # the spike is not in it

    def test_bad_books_fail_closed(self):
        t = T0 + 70 * STEP
        cases = {
            "BOOK_MISSING": dict(over={"Y": None}),
            "PRICE_SOURCE_NOT_EXECUTABLE": dict(over={"Y": bk(100.4, received=t,
                                                               kind="mark")}),
            "BOOK_CROSSED": dict(over={"Y": dict(bids=[(101.0, 1)], asks=[(100.9, 1)],
                                                received=t, kind="executable_l2")}),
            "BOOK_STALE": dict(over={"Y": bk(100.4, received=t - 30)}),
            "UNSYNCHRONIZED_BOOKS": dict(over={"Y": bk(100.4, received=t - 3)}),
            "BOOK_FROM_FUTURE": dict(over={"Y": bk(100.4, received=t + 10)}),
        }
        for code, kw in cases.items():
            s = history() + [snap(t, 100.0, 100.4, **kw)]
            if kw["over"]["Y"] is None:
                del s[-1]["books"]["Y"]
            r = self.run_grid(s)
            self.assertEqual(r["counts"]["attempts"], 0, code)
            self.assertIn(code, r["rejections"], code)

    def test_partial_second_leg_unwinds_the_excess(self):
        s = spike_then_revert()
        t = T0 + 70 * STEP
        thin = dict(bids=[(100.39, 3.0)], asks=[(100.41, 1e6)], received=t,
                    kind="executable_l2")
        s[70] = snap(t, 100.0, 100.4, over={"Y": thin})
        r = self.run_grid(s, cfg(quantiles=(0.90,)))
        tr = r["tranches"][0]
        self.assertEqual(tr["qty"], 3.0)
        (u,) = [x for x in tr["unwinds"] if x.get("px")]
        self.assertAlmostEqual(u["qty"], 1000.0 / 100.0 - 3.0, places=6)

    def test_no_second_leg_is_leg_recovery_never_a_win(self):
        # decided on the first spike snapshot; the short leg fills one step later
        # (latency 60 s) on a book with no usable bids
        s = spike_then_revert()
        t = T0 + 71 * STEP
        empty_bids = dict(bids=[(50.0, 1e-13)], asks=[(100.41, 1e6)], received=t,
                          kind="executable_l2")
        s[71] = snap(t, 100.0, 100.4, over={"Y": empty_bids})
        r = self.run_grid(s, cfg(quantiles=(0.90,), latency_s={"X": 0.0, "Y": 60.0},
                                 max_unhedged_s=120.0))
        tr = r["tranches"][0]
        self.assertEqual(tr["outcome"], "LEG_RECOVERY")
        self.assertEqual(r["counts"]["leg_recovery"], 1)

    def test_late_hedge_is_a_hedge_timeout_recovery(self):
        c = cfg(quantiles=(0.90,), latency_s={"X": 0.0, "Y": 120.0}, max_unhedged_s=5.0)
        r = self.run_grid(spike_then_revert(), c)
        tr = r["tranches"][0]
        self.assertEqual((tr["outcome"], tr["exit_reason"]), ("LEG_RECOVERY", "HEDGE_TIMEOUT"))
        self.assertEqual([f["role"] for f in tr["fills"]], ["entry_long", "unwind"])
        self.assertAlmostEqual(tr["fees"], sum(f["fee"] for f in tr["fills"]))

    def test_reserve_capital_caps_open_tranches(self):
        # margin per tranche = 2 x 1000 / 3 = 666.7; cap = 1000 x (1 - 0.3) = 700 -> one
        c = cfg(capital_usdc=1000.0)
        stream = history() + [snap(T0 + (70 + k) * STEP, 100.0, 100.4) for k in range(5)]
        r = self.run_grid(stream, c)                          # no revert: stays open
        self.assertEqual(sum(t["status"] == pg.FILLED for t in r["tranches"]), 1)
        self.assertIn("RESERVE_CAPITAL", r["rejections"])

    def test_recorded_provenance_alone_unlocks_metrics(self):
        # labelling only: the same MOCK stream marked RECORDED shows how metrics appear;
        # the data is still MOCK and no performance claim is made by this test.
        r = self.run_grid(spike_then_revert(), provenance=pg.RECORDED)
        self.assertEqual(r["status"], "OK")
        self.assertIn("expectancy", r["metrics"])


if __name__ == "__main__":
    unittest.main()
