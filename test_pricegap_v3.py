"""V3 Price GAP phase A: forensic tool (read-only, no invention) and the fail-closed
entry checks (leg latency, unsynchronized books). Offline; MOCK fixtures only."""
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import bot
import wide_paper
from tools import pricegap_forensics as pf
from v2 import gates
from v2.control import netguard

T0 = 1_000 * 86400


def make_dataset(path):
    """A MOCK pilot extract with the real schema subset: one clean trade with its closed
    record (decision, exits), one clean trade whose period was reset (no record), one
    LEG_RECOVERY (second leg never filled)."""
    c = sqlite3.connect(path)
    c.executescript("""
      create table meta(k text primary key, v text);
      create table trades(pilot text, id text, period_id integer, strategy text, asset text,
        long text, short text, opened real, closed_at real, size real, price_pnl real,
        funding real, fees real, net real, reason text, pending integer, body text,
        primary key(pilot, id));
      create table events(pilot text, id integer, ts real, kind text, body text,
        primary key(pilot, id));
      create table ledger_events(pilot text, event_key text, ts real, kind text,
        position text, venue text, amount real, body text, primary key(pilot, event_key));
      create table kv(pilot text, k text, v text, primary key(pilot, k));
    """)

    def trade(pilot, tid, asset, lo, sh, op, cl, ppnl, fees, slip, reason):
        net = ppnl - fees
        c.execute("insert into trades values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (pilot, tid, 1, "convergence", asset, lo, sh, op, cl, 1000.0, ppnl, 0.0,
                   fees, net, reason, 0, json.dumps(dict(slippage=slip, net=net))))
        c.execute("insert into ledger_events values(?,?,?,?,?,?,?,?)",
                  (pilot, "trade:%s:price" % tid, cl, "price_pnl", tid, None, ppnl, ""))
        c.execute("insert into ledger_events values(?,?,?,?,?,?,?,?)",
                  (pilot, "trade:%s:fees" % tid, cl, "fees", tid, None, -fees, ""))
        return net

    def ev(pilot, i, ts, kind, body):
        c.execute("insert into events values(?,?,?,?,?)", (pilot, i, ts, kind, json.dumps(body)))

    def leg(venue, side, qty, entry, entered, **k):
        return dict(venue=venue, side=side, qty=qty, entry=entry, entered=entered,
                    fee_rate=0.00025, entry_slippage=0.1, audit_id=7, **k)

    # A: clean, full record. long A 100 -> 101, short B 101 -> 100.5 (qty 10)
    op = T0
    la = leg("A", "long", 10.0, 100.0, op + 1.0, exit=101.0, exited=op + 30.0, exit_audit_id=9)
    lb = leg("B", "short", 10.0, 101.0, op + 7.0, exit=100.5, exited=op + 30.1, exit_audit_id=10)
    ppnl = 10 * (101.0 - 100.0) + 10 * (101.0 - 100.5)
    trade("STRICT", "wA", "AAA", "A", "B", op, op + 31, ppnl, 1.0, 0.5, "Fiyat farkı döndü")
    ev("STRICT", 1, op + 1.0, "WIDE_FILL", dict(position="wA", leg={k: v for k, v in la.items()
                                                               if not k.startswith("exit")}))
    ev("STRICT", 2, op + 7.0, "WIDE_FILL", dict(position="wA", leg={k: v for k, v in lb.items()
                                                               if not k.startswith("exit")}))
    ev("STRICT", 3, op + 7.1, "WIDE_OPEN", dict(position="wA", net=2.0))
    ev("STRICT", 4, op + 31, "WIDE_CLOSE", dict(position="wA", net=ppnl - 1.0))
    c.execute("insert into kv values(?,?,?)", ("STRICT", "wide_closed", json.dumps([dict(
        id="wA", asset="AAA", legs=[la, lb],
        decision=dict(rfq_long=False, rfq_short=False, entry_long=99.99, entry_short=101.0,
                      net=2.0, audit_ids=[1, 2], entry_gap=0.001, baseline=-0.001,
                      expected_hours=5))])))
    # B: clean, record lost at a period reset
    op2 = T0 + 1000
    trade("LOOSE", "wB", "BBB", "B", "A", op2, op2 + 60, 1.5, 1.0, 0.4, "Fark kapandı")
    ev("LOOSE", 1, op2 + 5, "WIDE_FILL", dict(position="wB", leg=leg("B", "long", 5, 10, op2 + 5)))
    ev("LOOSE", 2, op2 + 6, "WIDE_FILL", dict(position="wB", leg=leg("A", "short", 5, 10.1,
                                                                     op2 + 6)))
    ev("LOOSE", 3, op2 + 6.1, "WIDE_OPEN", dict(position="wB", net=1.2))
    c.execute("insert into kv values(?,?,?)", ("LOOSE", "wide_closed", "[]"))
    # C: LEG_RECOVERY, profitable by luck
    op3 = T0 + 2000
    trade("LOOSE", "wC", "CCC", "B", None, op3, op3 + 16, 1.4, 0.5, 0.5,
          "Bacak kurtarma: Dolum olmadı")
    ev("LOOSE", 4, op3 + 5.8, "WIDE_FILL", dict(position="wC", leg=leg("B", "long", 150, 6.6,
                                                                       op3 + 5.8)))
    ev("LOOSE", 5, op3 + 8.8, "WIDE_RECOVERY", dict(position="wC", message="Bacak kurtarma"))
    ev("LOOSE", 6, op3 + 16.2, "WIDE_CLOSE", dict(position="wC", net=0.9))
    c.commit()
    c.close()


class ForensicToolTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.db = os.path.join(self.dir.name, "dataset.sqlite3")
        make_dataset(self.db)
        with netguard.offline() as self.net:
            self.rep = pf.run(self.db, os.path.join(self.dir.name, "out", "f.json"))
        self.t = {r["trade_id"]: r for r in self.rep["trades"]}

    def test_read_only_unchanged_and_offline(self):
        self.assertTrue(self.rep["unchanged"])
        self.assertTrue(self.rep["side_files_absent"])
        self.assertEqual(self.net, [])
        con = pf.connect_ro(self.db)
        with self.assertRaises(sqlite3.OperationalError):
            con.execute("create table x(a)")
        con.close()

    def test_leg_recovery_is_never_a_win(self):
        r = self.t["wC"]
        self.assertEqual(r["outcome"], "LEG_RECOVERY")
        self.assertFalse(r["counts_as_strategy_win"])
        self.assertEqual(r["second_leg_filled_qty"], 0.0)
        self.assertEqual(r["unhedged_qty"], 150)
        self.assertAlmostEqual(r["unhedged_duration_ms"], 10400.0, delta=1)
        self.assertEqual(self.rep["summary"]["strategy_wins"], 2)
        self.assertEqual(self.rep["summary"]["leg_recovery"], 1)

    def test_rfq_at_entry_only_from_recorded_decision(self):
        self.assertTrue(self.t["wA"]["isRfq_at_entry"]["short"].startswith("RECORDED_FALSE"))
        self.assertEqual(self.t["wB"]["isRfq_at_entry"]["long"], pf.RFQ_UNKNOWN)
        self.assertEqual(self.t["wC"]["isRfq_at_entry"]["short"], pf.RFQ_UNKNOWN)

    def test_missing_evidence_is_labelled_not_invented(self):
        b = self.t["wB"]
        for k in ("exit_legs", "planned_vs_filled", "decision_summary", "bid_ask"):
            self.assertEqual(b[k], pf.MISSING)
        self.assertEqual(b["clock_skew_ms"], pf.UNKNOWN)
        self.assertEqual(b["predicted_net"], 1.2)
        self.assertIn("OPEN event", b["predicted_net_source"])
        self.assertEqual(b["confidence_status"], "PARTIAL_ENTRY_FILLS_ONLY_DECISION_AND_EXITS_LOST")

    def test_reconciliation_and_no_double_counted_slippage(self):
        a = self.t["wA"]
        self.assertTrue(a["reconciliation"]["net_matches"])
        self.assertTrue(a["reconciliation"]["price_pnl_matches"])
        self.assertTrue(a["reconciliation"]["ledger_matches"])
        # net = price_pnl (slippage inside) - fees; gross adds slippage back once
        self.assertAlmostEqual(a["net"], a["price_pnl_incl_slippage"] - a["fees"])
        self.assertAlmostEqual(a["gross_price_pnl"], a["price_pnl_incl_slippage"] + 0.5)
        self.assertAlmostEqual(a["unhedged_duration_ms"], 6000.0, delta=1)
        self.assertAlmostEqual(a["exit_leg_gap_ms"], 100.0, delta=1)
        self.assertAlmostEqual(a["planned_vs_filled"]["long"]["worse_bp"], 1.0, places=1)


class PnlReviewTests(unittest.TestCase):
    """V3 phase F: decomposition never counts pending funding and never calls a leg
    recovery a strategy result (MOCK dataset)."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.db = os.path.join(self.dir.name, "d.sqlite3")
        make_dataset(self.db)
        c = sqlite3.connect(self.db)
        op = T0 + 5000
        body = dict(slippage=0.8, pending_funding=[dict(venue="A", at=op + 7200)])
        c.execute("insert into trades values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  ("LOOSE", "wF", 2, "funding", "FFF", "A", "B", op, op + 3600, 1000.0,
                   -0.5, 0.3, 1.2, -0.5 + 0.3 - 1.2, "Kullanıcı paper kapatma talebi", 0,
                   json.dumps(body)))
        for i, (kind, amt) in enumerate((("funding", 0.25), ("funding_estimated", 0.05),
                                         ("price_pnl", -0.5), ("fees", -1.2))):
            c.execute("insert into ledger_events values(?,?,?,?,?,?,?,?)",
                      ("LOOSE", "k%d" % i, op + 100, kind, "wF", "A", amt, ""))
        for i, side in enumerate(("long", "short")):
            c.execute("insert into events values(?,?,?,?,?)",
                      ("LOOSE", 100 + i, op + 1 + i, "WIDE_FILL",
                       json.dumps(dict(position="wF", leg=dict(venue="AB"[i], side=side)))))
        c.commit()
        c.close()
        from tools import paper_pnl_review as pr
        with netguard.offline() as self.net:
            self.rep = pr.run(self.db)
        self.t = {r["id"]: r for r in self.rep["trades"]}

    def test_pending_funding_is_listed_never_added(self):
        f = self.t["wF"]
        self.assertEqual(f["funding_pending_not_counted"], 1)
        self.assertAlmostEqual(f["funding_settled"] + f["funding_settled_est"], 0.3)
        self.assertTrue(f["net_reconciles"])
        self.assertTrue(f["funding_column_reconciles"])
        self.assertEqual(f["outcome"], "MANUAL_CLOSE")
        self.assertAlmostEqual(f["market_move"], -0.5 + 0.8)
        self.assertEqual(self.net, [])
        self.assertTrue(self.rep["unchanged"])

    def test_leg_recovery_is_kept_apart(self):
        self.assertEqual(self.t["wC"]["outcome"], "LEG_RECOVERY")
        agg = self.rep["aggregate"]["convergence"]
        self.assertEqual(agg["by_outcome"]["LEG_RECOVERY"]["trades"], 1)
        self.assertAlmostEqual(agg["two_leg_net"] + agg["leg_recovery_net"], agg["net"])


class LegSkewTests(unittest.TestCase):
    def test_within_limit_passes(self):
        self.assertIsNone(gates.leg_skew_reason(dict(received=100.0, ts=99.0),
                                                dict(received=104.0, ts=103.5)))

    def test_gate_time_apart_fails_closed(self):
        r = gates.leg_skew_reason(dict(received=100.0), dict(received=106.1))
        self.assertEqual(r["code"], "UNSYNCHRONIZED_BOOKS")

    def test_venue_book_time_apart_fails_closed(self):
        r = gates.leg_skew_reason(dict(received=100.0, ts=90.0), dict(received=100.5, ts=99.0))
        self.assertEqual(r["code"], "UNSYNCHRONIZED_BOOKS")
        self.assertIn("venue book time", r["text"])

    def test_unknown_time_left_to_staleness(self):
        self.assertIsNone(gates.leg_skew_reason(dict(received=None), dict(received=100.0)))


class PriceSourceSeparationTests(unittest.TestCase):
    """V3 phase B: a book-mid gap is never judged against candle-close history."""

    def leg(self, xid, kind=None):
        from v2.strategies.common import Leg
        return Leg(row=dict(exchange_id=xid, venue=xid), extra=dict(closes_kind=kind)
                   if kind else {})

    def test_declared_close_kinds_mismatch_live_mid(self):
        from v2.strategies import convergence as cv
        r = cv.price_source_reason(self.leg("arcus"), self.leg("tradexyz"))
        self.assertEqual(r["code"], "PRICE_SOURCE_MISMATCH")
        self.assertIn("oracle", r["text"])
        self.assertIn("last_trade", r["text"])

    def test_unknown_venue_kind_fails_closed(self):
        from v2.strategies import convergence as cv
        r = cv.price_source_reason(self.leg("newvenue"), self.leg("newvenue2"))
        self.assertIn("UNKNOWN", r["text"])

    def test_book_mid_history_on_both_legs_passes(self):
        from v2.strategies import convergence as cv
        self.assertIsNone(cv.price_source_reason(self.leg("arcus", "book_mid"),
                                                 self.leg("tradexyz", "book_mid")))
        r = cv.price_source_reason(self.leg("arcus", "book_mid"), self.leg("tradexyz"))
        self.assertEqual(r["code"], "PRICE_SOURCE_MISMATCH")

    def test_gate_takes_the_providers_stated_kind(self):
        class P:
            def rows_by(self):
                return {}

            def book(self, v, a):
                return None

            def settled(self, v, a, at):
                return None

            def closes(self, v, a):
                return {}

            def closes_kind(self, v, a):
                return "book_mid" if v == "A" else "mark"
        g = gates.Gate(P(), {})
        rows = {("A", "X"): dict(exchange_id="a"), ("B", "X"): dict(exchange_id="b")}
        lo, sh = g.legs(dict(asset="X", long="A", short="B"), rows, 0.0)
        self.assertEqual(lo.extra["closes_kind"], "book_mid")
        self.assertEqual(sh.extra["closes_kind"], "mark")

    def test_new_codes_are_named_in_the_funnel(self):
        from v2 import funnel
        for code in ("PRICE_SOURCE_MISMATCH", "UNSYNCHRONIZED_BOOKS"):
            self.assertIn(code, funnel.CANONICAL + funnel.EXTRA)


class IdentityFalseMatchTests(unittest.TestCase):
    """V3 phase B: the same ticker is not the same asset (MOCK instruments)."""

    def inst(self, xid, symbol, cls, price, **kw):
        from v2 import identity
        return identity.Instrument(exchange_id=xid, market_id=symbol, symbol=symbol,
                                   asset_class=cls, price=price,
                                   class_source=None if cls == "unknown" else "mock", **kw)

    def test_ai_token_and_ai_stock_never_merge(self):
        from v2 import identity
        xs = [self.inst("arcus", "AI-USD", "crypto", 0.120),
              self.inst("lighter_rh", "AI", "crypto", 0.121),
              self.inst("tradexyz", "xyz:AI", "equity", 25.0),
              self.inst("txflow", "AI-USDC", "equity", 25.1)]
        identity.verify(xs)
        crypto = {x.underlying_id for x in xs[:2]}
        stock = {x.underlying_id for x in xs[2:]}
        self.assertEqual(len(crypto), 1)
        self.assertEqual(len(stock), 1)
        self.assertNotEqual(crypto, stock)
        self.assertFalse(identity.equivalent(xs[0], xs[2])[0])

    def test_cl_and_wti_are_not_aliased(self):
        from v2 import identity
        xs = [self.inst("arcus", "CL-USD", "commodity", 60.0),
              self.inst("tradexyz", "xyz:WTI", "commodity", 60.0)]
        identity.verify(xs)
        self.assertTrue(all(x.underlying_id is None or x.reason for x in xs))
        self.assertFalse(identity.equivalent(*xs)[0])

    def test_same_ticker_ten_times_the_price_is_refused(self):
        from v2 import identity
        xs = [self.inst("tradexyz", "xyz:NVDA", "equity", 180.0),
              self.inst("arcus", "NVDA-USD", "equity", 180.5),
              self.inst("txflow", "NVDA-USDC", "unknown", 1800.0)]
        identity.verify(xs)
        self.assertEqual(xs[2].reason, identity.PRICE_MISMATCH)
        self.assertIsNone(xs[2].underlying_id)

    def test_same_ticker_same_price_different_names_conflict(self):
        from v2 import identity
        xs = [self.inst("arcus", "ZZZ-USD", "crypto", 1.0, name="Alpha Coin"),
              self.inst("lighter_rh", "ZZZ", "crypto", 1.0, name="Beta Token")]
        identity.verify(xs)
        self.assertTrue(all(x.reason == identity.NAME_CONFLICT for x in xs))

    def test_quote_settlement_and_session_differences_are_not_normalized(self):
        from v2 import identity
        a = self.inst("arcus", "BTC-USD", "crypto", 100.0, quote_asset="USD", session="24/7")
        b = self.inst("lighter_rh", "BTC", "crypto", 100.0, quote_asset="USDG", session="24/7")
        identity.verify([a, b])
        ok, why = identity.equivalent(a, b)
        self.assertFalse(ok)
        self.assertIn("quote asset", why)
        b.quote_asset = "usd"
        self.assertTrue(identity.equivalent(a, b)[0])
        b.session = "RTH"
        self.assertIn("session", identity.equivalent(a, b)[1])
        b.session = None
        self.assertTrue(identity.equivalent(a, b)[0])
        self.assertEqual(identity.contract_fields(a, b)["session"], "UNKNOWN")


class LegLatencyGateTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.store = bot.Store(os.path.join(self.dir.name, "p.sqlite3"))
        self.addCleanup(self.store.db.close)
        for p in (mock.patch.object(bot, "now", lambda: T0),
                  mock.patch.object(wide_paper, "now", lambda: T0)):
            p.start()
            self.addCleanup(p.stop)

        class Src:
            def market_rows(self):
                return []

            def book(self, v, a):
                raise AssertionError("no book may be read: the entry is refused first")
        self.desk = wide_paper.WidePaper(self.store, Src(), sleep=lambda s: None)
        self.c = dict(asset="WLD", long="LighterCore", short="Extended",
                      strategy="convergence")

    def test_default_limit_is_configurable_and_bounded(self):
        self.assertEqual(wide_paper.WIDE_DEFAULTS["wide_max_leg_latency_s"], 3.0)
        self.assertEqual(wide_paper.LIMITS["wide_max_leg_latency_s"], (0.5, 60))

    def test_fast_venues_pass(self):
        self.assertIsNone(self.desk.leg_latency_reason(self.c))

    def test_slow_second_venue_refuses_entry_before_any_fill(self):
        # WLD 2026-11-10: Extended filled 6.06 s after LighterCore
        self.desk.rtt["Extended"].extend([6.0] * 10)
        why = self.desk.open(self.c)
        self.assertTrue(why.startswith(wide_paper.UNSYNCHRONIZED_EXECUTION))
        self.assertIn("Extended", why)
        self.assertEqual(self.desk.positions, [])
        key = self.desk.pair_key(self.c)
        self.assertIn(key, self.desk.rejected)


if __name__ == "__main__":
    unittest.main()
