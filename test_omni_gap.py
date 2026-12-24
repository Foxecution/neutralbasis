"""Swap/perp price-gap paper desk. Every price here is MOCK: these tests check mechanics and
accounting, they are not evidence that the strategy earns money."""
import copy
import datetime as dt
import json
import os
import tempfile
import unittest

import omni_gap as og
import variational_public as vp


def utc(*a):
    return dt.datetime(*a, tzinfo=dt.timezone.utc).timestamp()


T0 = utc(2026, 12, 21, 15)  # Monday 10:00 ET, outside the perp roll window
CFG = dict(min_obs=5, min_span_h=0.05, sigmas=2.0)


def snap(ts, swap=80.0, gap=0.0, spread=2.0, perp_rate=0.0, long=-0.0004, short=-0.0004, nxt=None, perp_next=None):
    """MOCK quotes: perp mid = swap mid * (1 + gap bps), full spread in bps per leg."""
    h, p = spread / 2e4, swap * (1 + gap / 1e4)
    return dict(swap=[swap * (1 - h), swap * (1 + h)], perp=[p * (1 - h), p * (1 + h)],
                swap_at=ts - 5, perp_at=ts - 5, swap_long=long, swap_short=short,
                swap_next=nxt or utc(2026, 12, 21, 22, 5), perp_rate=perp_rate,
                perp_next=perp_next or ts + 14400, perp_interval=14400)


class Base(unittest.TestCase):
    def desk(self, pair="USOIL", **cfg):
        d = og.Desk({**CFG, **cfg})
        for i in range(10):  # normal level 0 with a small wobble
            d.observe(T0 + 60 * i, pair, snap(T0 + 60 * i, swap=80 + i / 1000, gap=(-1) ** i * 0.5))
        self.t = T0 + 600
        return d

    def feed(self, d, pair="USOIL", **kw):
        self.t += 60
        kw.setdefault("swap", 80 + (self.t % 7) / 1000)
        return d.observe(self.t, pair, snap(self.t, **kw))

    def opened(self, gap=60, **cfg):
        d = self.desk(**cfg)
        self.feed(d, gap=gap)
        self.feed(d, gap=gap)
        self.assertIsNotNone(d.s["pos"])
        return d


class ClockTests(unittest.TestCase):
    def test_new_york_time_and_dst(self):
        self.assertEqual(og.et(utc(2026, 12, 24, 22, 5)).hour, 17)
        self.assertEqual(og.et(utc(2026, 7, 1, 21, 5)).hour, 17)
        self.assertEqual(og.et(utc(2026, 11, 1, 5, 59)).hour, 1)  # still daylight time
        self.assertEqual(og.et(utc(2026, 11, 1, 6, 1)).hour, 1)  # the hour repeats
        self.assertEqual(og.et(utc(2026, 3, 8, 7, 0)).hour, 3)

    def test_schedule(self):
        for ts, want in ((utc(2026, 12, 24, 15), True), (utc(2026, 12, 24, 22, 30), False),
                         (utc(2026, 12, 26, 15), False), (utc(2026, 12, 27, 22), False),
                         (utc(2026, 12, 27, 23, 5), True)):
            self.assertEqual(og.swap_open("USOIL", ts), want, ts)
        self.assertFalse(og.swap_open("UKOIL", utc(2026, 12, 28, 23, 30)))  # Brent reopens at 20:00 ET

    def test_perp_roll_window(self):
        self.assertTrue(og.perp_roll("USOIL", utc(2027, 1, 8, 15)))
        self.assertFalse(og.perp_roll("USOIL", utc(2026, 12, 24, 15)))
        self.assertFalse(og.perp_roll("XAU", utc(2027, 1, 8, 15)))

    def test_payment_times_skip_the_weekend(self):
        got = og.closes(utc(2026, 12, 24, 12), utc(2026, 12, 28, 23))
        self.assertEqual(got, [utc(2026, 12, 24, 22, 5), utc(2026, 12, 25, 22, 5), utc(2026, 12, 28, 22, 5)])


class EntryTests(Base):
    def test_no_entry_without_enough_history(self):
        d = og.Desk()
        for i in range(30):
            d.observe(T0 + 60 * i, "USOIL", snap(T0 + 60 * i, swap=80 + i / 1000, gap=200))
        self.assertIsNone(d.s["pending"])
        self.assertIsNone(d.s["pos"])

    def test_entry_fills_on_the_next_fresh_quote_at_executable_prices(self):
        d = self.desk()
        self.feed(d, gap=60)
        self.assertIsNone(d.s["pos"])
        old = snap(self.t, gap=60, swap=80.003)
        old["swap_at"] = old["perp_at"] = self.t - 5  # the same cached quote must not fill
        d.observe(self.t + 20, "USOIL", old)
        self.assertIsNone(d.s["pos"])
        self.feed(d, gap=60, swap=80.0)
        p = d.s["pos"]
        self.assertEqual(p["side"], 1)
        self.assertGreater(p["swap_px"], 80.0)  # bought above mid
        self.assertLess(p["perp_px"], 80.0 * 1.006)  # sold below mid
        self.assertAlmostEqual(p["qty"] * p["swap_px"], 800)

    def test_gap_gone_before_the_fill_cancels(self):
        d = self.desk()
        self.feed(d, gap=60)
        self.feed(d, gap=1)
        self.assertIsNone(d.s["pos"])
        self.assertEqual(d.events[-1]["kind"], "ENTRY_GONE")

    def test_small_or_costly_gap_is_refused(self):
        for kw in (dict(gap=12), dict(gap=60, spread=60)):
            d = self.desk()
            self.feed(d, **kw)
            self.assertIsNone(d.s["pending"], kw)

    def test_payments_count_as_cost_but_never_as_income(self):
        d = self.desk()
        v = dict(gap=60, adj=60, base=0, curve=True)
        free = d.edge(snap(self.t, gap=60), v, 1)
        self.assertAlmostEqual(d.edge(snap(self.t, gap=60, perp_rate=0.001), v, 1), free)
        self.assertAlmostEqual(d.edge(snap(self.t, gap=60, perp_rate=-0.001), v, 1), free - 60)
        self.assertIsNone(d.edge(snap(self.t, gap=60, long=None), {**v, "curve": False}, 1))

    def test_bad_quotes_never_trade(self):
        d = self.desk()
        t = self.t + 60
        stale = snap(t, gap=60, swap=80.02); stale["swap_at"] = t - 600
        self.assertEqual(d.observe(t, "USOIL", stale)[0], "STALE")
        apart = snap(t + 60, gap=60, swap=80.03); apart["swap_at"] = t - 30
        self.assertEqual(d.observe(t + 60, "USOIL", apart)[0], "UNSYNCED")
        self.assertEqual(d.observe(t + 90, "USOIL", None)[0], "NO_DATA")
        self.assertIsNone(d.s["pending"])

    def test_unchanged_swap_quote_is_a_closed_market(self):
        d = self.desk()
        for _ in range(17):
            status, _ = self.feed(d, gap=0, swap=80.0)
        self.assertEqual(status, "FROZEN")

    def test_roll_window_blocks_and_restarts_the_history(self):
        d = og.Desk(CFG)
        t = utc(2027, 1, 5, 15)  # third weekday of the month
        for i in range(10):
            d.observe(t + 60 * i, "USOIL", snap(t + 60 * i, swap=80 + i / 1000, nxt=utc(2027, 1, 5, 22, 5)))
        self.assertEqual(len(d.hist["USOIL"]), 10)
        t = utc(2027, 1, 6, 15)
        self.assertEqual(d.observe(t, "USOIL", snap(t, gap=90, nxt=utc(2027, 1, 6, 22, 5)))[0], "ROLL")
        self.assertEqual(d.hist["USOIL"], [])
        self.assertIsNone(d.s["pending"])


class PaymentTests(Base):
    def test_curve_drift_is_not_an_opportunity(self):
        """The swap index drops by the published carry at the close: the raw gap widens, the
        adjusted gap does not."""
        d = self.desk()
        t = utc(2026, 12, 21, 23, 5)
        _, v = d.observe(t, "USOIL", snap(t, gap=4.0, nxt=utc(2026, 12, 22, 22, 5)))
        self.assertAlmostEqual(v["carry"], 4.0)
        self.assertAlmostEqual(v["adj"], 0.0, places=6)

    def test_position_books_both_payments_with_the_documented_sign(self):
        d = self.opened()
        q = d.s["pos"]["qty"]
        d.s["pairs"]["USOIL"]["terms"].update(perp_rate=0.001, perp_next=self.t + 30)
        t = self.t + 60
        x = snap(t, gap=60)
        d.payments(t, "USOIL", d.s["pairs"]["USOIL"], x)
        self.assertAlmostEqual(d.s["pos"]["funding_perp"], 0.001 * q * og.mid(x["perp"]))  # short receives
        d.s["pairs"]["USOIL"]["last_ts"] = t
        t = utc(2026, 12, 21, 22, 6)
        x = snap(t, gap=60, nxt=utc(2026, 12, 22, 22, 5))
        d.payments(t, "USOIL", d.s["pairs"]["USOIL"], x)
        self.assertAlmostEqual(d.s["pos"]["funding_swap"], 0.0004 * q * 80.0)  # long receives a negative rate

    def test_unseen_payment_is_flagged_not_invented(self):
        d = self.opened()
        epoch = d.s["pairs"]["USOIL"]["epoch"]
        t = utc(2026, 12, 23, 15)  # two closes later, only the first had published terms
        d.observe(t, "USOIL", snap(t, gap=60, nxt=utc(2026, 12, 23, 22, 5)))
        self.assertIn("SWAP_PAYMENT_UNKNOWN", d.s["pos"]["flags"])
        self.assertEqual(d.s["pairs"]["USOIL"]["epoch"], epoch + 1)
        self.assertEqual(d.s["pending"]["reason"], "DATA_GAP")

    def test_published_holiday_schedule_is_not_a_missing_payment(self):
        d = self.desk()
        d.s["pairs"]["USOIL"]["terms"]["swap_next"] = utc(2026, 12, 22, 22, 5)
        epoch = d.s["pairs"]["USOIL"]["epoch"]
        t = utc(2026, 12, 21, 23, 30)
        d.observe(t, "USOIL", snap(t, nxt=utc(2026, 12, 22, 22, 5)))
        self.assertEqual(d.s["pairs"]["USOIL"]["epoch"], epoch)


class ExitTests(Base):
    def test_convergence_profit_is_gap_minus_all_costs(self):
        d = self.opened(gap=60)
        self.feed(d, gap=0, swap=80.0)
        self.feed(d, gap=0, swap=80.0)
        t = d.s["closed"][0]
        self.assertEqual(t["reason"], "CONVERGED")
        # 60 bps minus 2 bps spread on each leg (round trip) and 4 x 1 bp slippage, on $800
        self.assertAlmostEqual(t["net"], 800 * (60 - 4 - 4) / 1e4, delta=0.05)
        self.assertAlmostEqual(d.s["cash"], 1000 + t["net"])
        self.assertAlmostEqual(t["net"], t["price"] + t["funding"])

    def test_reverse_side(self):
        d = self.opened(gap=-60)
        self.assertEqual(d.s["pos"]["side"], -1)
        self.feed(d, gap=0)
        self.feed(d, gap=0)
        self.assertGreater(d.s["closed"][0]["net"], 3)

    def test_price_move_alone_is_hedged(self):
        d = self.opened(gap=60)
        self.assertAlmostEqual(sum(d.legs(d.s["pos"], snap(self.t, swap=88, gap=60))), -800 * 8 / 1e4, delta=0.6)

    def test_stop(self):
        d = self.opened(gap=60)
        self.feed(d, gap=130)
        self.feed(d, gap=130)
        self.assertEqual(d.s["closed"][0]["reason"], "STOP")
        self.assertLess(d.s["closed"][0]["net"], -4.8)

    def test_one_leg_can_be_liquidated_while_the_pair_is_flat(self):
        """Isolated margin: +45% kills the short leg although the long leg earned the same."""
        d = self.opened(gap=60)
        self.feed(d, gap=60, swap=116.0)
        t = d.s["closed"][0]
        self.assertEqual(t["reason"], "LIQUIDATED")
        self.assertLess(t["net"], -4)

    def test_weekend_and_max_hold(self):
        d = self.opened()
        v = dict(adj=60, epoch=0)
        p = d.s["pos"]
        self.assertEqual(d.exit_reason(utc(2026, 12, 25, 20, 5), snap(0, gap=60), v, "OK", p), "WEEKEND")
        self.assertEqual(d.exit_reason(p["opened"] + 121 * 3600, snap(0, gap=60), v, "ROLL", p), "PERP_ROLL")
        p["opened"] = utc(2026, 12, 23, 15) - 121 * 3600
        self.assertEqual(d.exit_reason(utc(2026, 12, 23, 15), snap(0, gap=60), v, "OK", p), "MAX_HOLD")

    def test_loss_limit_halts_new_entries(self):
        d = self.opened(gap=60, halt_loss=0.004)
        self.feed(d, gap=130)
        self.feed(d, gap=130)
        self.assertTrue(d.s["halted"])
        self.feed(d, gap=200)
        self.assertIsNone(d.s["pending"])


class StoreTests(Base):
    def listings(self, ts):
        when = dt.datetime.fromtimestamp(ts - 5, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.123456789Z")
        out = []
        for p in og.PAIRS.values():
            q = dict(updated_at=when, size_1k=dict(bid="80.0", ask="80.01"))
            r = dict(interval_long_rate="-0.0004", interval_short_rate="-0.0004")
            out.append(dict(ticker=p["swap"], quotes=q, funding=dict(next=r, next_timestamp=utc(2026, 12, 21, 22, 5))))
            out.append(dict(ticker=p["perp"], quotes=q, funding=dict(
                last=dict(interval_rate="0"), next_timestamp=ts + 9000, interval_seconds=14400)))
        return dict(listings=out)

    def test_restart_resumes_history_position_and_money(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "x.sqlite3")
            a = og.Store(path)
            d = a.desk()
            for i in range(3):
                og.step(a, d, self.listings(T0 + 60 * i), T0 + 60 * i)
            d.s["cash"] = 990.5
            og.step(a, d, self.listings(T0 + 180), T0 + 180)
            a.db.close()
            b = og.Store(path)
            e = b.desk()
            self.assertEqual(e.s, json.loads(json.dumps(d.s)))
            self.assertEqual([tuple(x) for x in e.hist["XAU"]], [tuple(x) for x in d.hist["XAU"]])
            self.assertIn("990.50", og.report(b))
            with self.assertRaises(SystemExit):  # a changed setting needs a new period
                b.desk(dict(leg_usd=500.0))
            b.db.close()

    def test_missing_field_gives_no_snapshot(self):
        obj = self.listings(T0)
        self.assertIsNotNone(og.snapshot(obj, "XAU", 800))
        broken = copy.deepcopy(obj)
        for x in broken["listings"]:
            if x["ticker"] == "XAU-PERP":
                del x["quotes"]["size_1k"]["ask"]
        self.assertIsNone(og.snapshot(broken, "XAU", 800))
        self.assertIsNone(og.snapshot(obj, "XAU", 5_000_000))

    def test_only_the_public_stats_endpoint_is_used(self):
        with open(og.__file__, encoding="utf8") as f:
            src = f.read()
        self.assertTrue(vp.URL.endswith("/metadata/v2/stats"))
        for word in ("http://", "https://", "private_key", "api_key", "method=", "data=json"):
            self.assertNotIn(word, src)


if __name__ == "__main__":
    unittest.main()
