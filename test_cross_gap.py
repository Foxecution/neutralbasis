"""Five-exchange paper price-gap desk. Every price here is MOCK: these tests check mechanics
and accounting, they are not evidence that the strategy earns money."""
import datetime as dt
import json
import os
import tempfile
import unittest

import cross_gap as cg


def utc(*a):
    return dt.datetime(*a, tzinfo=dt.timezone.utc).timestamp()


T0 = utc(2026, 12, 21, 15, 1)
CFG = dict(min_obs=20, min_span_h=0.3, base_every_s=0)
A, B = "Lighter", "Hyperliquid"


def q(ts, mid=100.0, half=1.0, index=100.0, funding=0.0):
    """MOCK executable quote: `half` bps from mid to the average fill price."""
    return dict(at=ts, mid=mid, sell=mid * (1 - half / 1e4), buy=mid * (1 + half / 1e4), index=index, funding=funding)


def row(fee, step=0.001, crypto=True, **kw):
    return dict(market="1", k=1, index=100.0, funding=0.0, step=step, fee=fee, volume=1e6, crypto=crypto,
                minimum=0.0, lev=20.0, **kw)


ROWS = {A: row(0.0), B: row(4.5)}


class Base(unittest.TestCase):
    def desk(self, normal=0.0, **cfg):
        d = cg.Desk({**CFG, **cfg})
        for i in range(30):
            t = T0 + 60 * i
            wob = (-1) ** i * 0.5
            d.scan(t, "X", {A: q(t, 100 + i / 1000), B: q(t, (100 + i / 1000) * (1 + (normal + wob) / 1e4))}, ROWS, True)
        self.t = T0 + 1800
        return d

    def pair(self, gap, **kw):
        return {A: q(self.t, 100.05, **kw), B: q(self.t, 100.05 * (1 + gap / 1e4), **kw)}

    def opened(self, gap=60, **cfg):
        d = self.desk(**cfg)
        s = d.scan(self.t, "X", self.pair(gap), ROWS, True)
        b = self.pair(gap)
        self.assertTrue(d.open(self.t + 2, s, b[A], b[B], ROWS))
        return d, d.s["pos"][0]


class SignalTests(Base):
    def test_buys_the_cheap_exchange_and_sells_the_expensive_one(self):
        d = self.desk()
        s = d.scan(self.t, "X", self.pair(60), ROWS, True)
        self.assertEqual((s["long"], s["short"]), (A, B))
        s = d.scan(self.t + 60, "X", self.pair(-60), ROWS, True)
        self.assertEqual((s["long"], s["short"]), (B, A))

    def test_net_is_gap_minus_four_fees_two_spreads_slippage(self):
        d = self.desk()
        e = d.scan(self.t, "X", self.pair(60), ROWS, True)["edge"]
        self.assertAlmostEqual(e["fees"], 9.0)
        self.assertAlmostEqual(e["net"], 60 - 2 - 2 - 9 - 2, delta=0.1)

    def test_a_permanent_difference_is_normal_not_a_signal(self):
        d = self.desk(normal=60)
        self.assertIsNone(d.scan(self.t, "X", self.pair(60), ROWS, True))
        self.assertIsNotNone(d.scan(self.t + 60, "X", self.pair(0), ROWS, True))  # its loss is the anomaly

    def test_no_signal_before_enough_history(self):
        d = cg.Desk()
        for i in range(100):
            self.t = T0 + 60 * i
            self.assertIsNone(d.scan(self.t, "X", self.pair(90), ROWS, True))
        self.assertEqual(d.why[("X", A, B)], "LEARNING")

    def test_estimated_funding_cost_blocks_but_income_never_helps(self):
        d = self.desk()
        b = self.pair(60)
        plain = d.edge(b[A], b[B], 0, 4.5, 0)["net"]
        b[A]["funding"] = 0.0002  # the long leg would pay 2 bps every hour, 48 bps in 24 h
        e = d.edge(b[A], b[B], 0, 4.5, 0)
        self.assertAlmostEqual(e["funding_cost"], 48)
        self.assertAlmostEqual(e["net"], plain - 48)
        self.assertIsNone(d.scan(self.t, "X", b, ROWS, True))
        b[A]["funding"], b[B]["funding"] = 0.0, 0.0002  # now it would be received
        self.assertAlmostEqual(d.edge(b[A], b[B], 0, 4.5, 0)["net"], plain)
        b[B]["funding"] = None
        self.assertIsNone(d.edge(b[A], b[B], 0, 4.5, 0))

    def test_different_products_and_bad_reads_are_refused(self):
        for change, want in ((dict(index=188.0), "INDEX_MISMATCH"), (dict(index=None), "NO_INDEX"),
                             (dict(at=0), "UNSYNCED")):
            d = self.desk()
            b = self.pair(60)
            b[B].update(change)
            self.assertIsNone(d.scan(self.t, "X", b, ROWS, True))
            self.assertEqual(d.why[("X", A, B)], want)

    def test_closed_session_huge_gap_and_frozen_book_do_not_trade(self):
        d = self.desk()
        self.assertIsNone(d.scan(self.t, "X", self.pair(60), ROWS, False))
        self.assertIsNone(d.scan(self.t + 1, "X", self.pair(900), ROWS, True))
        b = self.pair(60)
        d.scan(self.t + 2, "X", b, ROWS, True)
        late = {v: {**x, "at": x["at"] + 1000} for v, x in b.items()}
        self.assertIsNone(d.scan(self.t + 1002, "X", late, ROWS, True))


class PositionTests(Base):
    def test_gap_gone_on_the_second_book_cancels(self):
        d = self.desk()
        s = d.scan(self.t, "X", self.pair(60), ROWS, True)
        b = self.pair(3)
        self.assertFalse(d.open(self.t + 2, s, b[A], b[B], ROWS))
        self.assertEqual(d.events[-1]["kind"], "ENTRY_GONE")
        self.assertEqual(d.s["pos"], [])

    def test_round_trip_money(self):
        d, p = self.opened()
        b = self.pair(0)
        self.assertEqual(d.exit_reason(self.t + 600, p, b[A], b[B]), "CONVERGED")
        d.close(self.t + 600, p, b[A], b[B], "CONVERGED")
        c = d.s["closed"][0]
        self.assertAlmostEqual(c["net"], 300 * 45 / 1e4, delta=0.03)  # 60 - 9 fee - 4 spread - 2 slip
        self.assertAlmostEqual(c["fees"], 300 * 9 / 1e4, delta=0.01)
        self.assertAlmostEqual(d.total(), 1000 + c["net"])
        self.assertEqual(d.s["pos"], [])

    def test_both_legs_have_the_same_quantity_on_the_coarser_step(self):
        d = self.desk()
        rows = {A: row(0.0, step=0.001), B: row(4.5, step=0.25)}
        s = d.scan(self.t, "X", self.pair(60), rows, True)
        b = self.pair(60)
        d.open(self.t + 2, s, b[A], b[B], rows)
        self.assertAlmostEqual(d.s["pos"][0]["qty"], 2.75)
        d = self.desk()
        rows[B] = row(4.5, step=5.0)
        self.assertFalse(d.open(self.t + 2, s, b[A], b[B], rows))
        self.assertEqual(d.events[-1]["kind"], "SIZE_IMPOSSIBLE")

    def test_funding_is_booked_each_hour_with_the_right_sign(self):
        d, p = self.opened()
        p.update(rate_a=0.0001, rate_b=0.0003)
        d.accrue(self.t + 120, p)  # same hour
        self.assertEqual(p["funding_a"], 0)
        d.accrue(T0 + 3600, p)
        self.assertAlmostEqual(p["funding_a"], -0.0001 * p["qty"] * p["pa"])
        self.assertAlmostEqual(p["funding_b"], 0.0003 * p["qty"] * p["pb"])
        self.assertEqual(p["flags"], [])
        d.accrue(T0 + 4 * 3600, p)
        self.assertEqual(p["flags"], ["FUNDING_GAP"])

    def test_exits(self):
        d, p = self.opened()
        b = self.pair(60)
        self.assertIsNone(d.exit_reason(self.t + 60, p, b[A], b[B]))
        self.assertEqual(d.exit_reason(self.t + 25 * 3600, p, b[A], b[B]), "MAX_HOLD")
        w = self.pair(110)
        self.assertEqual(d.exit_reason(self.t + 60, p, w[A], w[B]), "STOP")
        up = {A: q(self.t, 150.0), B: q(self.t, 150.0 * 1.006)}
        self.assertEqual(d.exit_reason(self.t + 60, p, up[A], up[B]), "LIQUIDATED")
        d.s["cash"] = {v: 200.0 for v in cg.VENUES}
        p["funding_a"] = -300 * 46 / 1e4
        ok = self.pair(20)
        self.assertEqual(d.exit_reason(self.t + 60, p, ok[A], ok[B]), "FUNDING")

    def test_liquidation_loses_the_whole_margin_of_that_leg(self):
        d, p = self.opened()
        up = {A: q(self.t, 150.0), B: q(self.t, 150.0 * 1.006)}
        a, b = d.value(p, up[A], up[B])
        d.close(self.t + 60, p, up[A], up[B], "LIQUIDATED")
        self.assertAlmostEqual(d.s["closed"][0]["net"], a + min(b, -150))

    def test_limits(self):
        d, p = self.opened()
        s = dict(asset="Y", long=A, short="QFEX")
        self.assertEqual(d.blocked(s), "NO_MARGIN")  # Lighter's 200 $ already carries 150 $
        s["long"] = "RISEx"
        self.assertIsNone(d.blocked(s))
        self.assertEqual(d.blocked({**s, "asset": "X"}), "ASSET_OPEN")
        d.s["halted"] = True
        self.assertEqual(d.blocked(s), "HALTED")

    def test_loss_limit_halts(self):
        d, p = self.opened(halt_loss=0.001)
        w = self.pair(130)
        d.close(self.t + 60, p, w[A], w[B], "STOP")
        self.assertTrue(d.s["halted"])


class ReadTests(unittest.TestCase):
    def test_names(self):
        self.assertEqual(cg.ticker("xyz:GOLD"), ("XAU", 1))
        self.assertEqual(cg.ticker("kPEPE"), ("PEPE", 1000))
        self.assertEqual(cg.ticker("1000PEPE/USDC"), ("PEPE", 1000))
        self.assertEqual(cg.ticker("KAS"), ("KAS", 1))

    def test_vwap_needs_enough_depth(self):
        self.assertAlmostEqual(cg.vwap([(100, 1), (110, 10)], 210), 210 / 2)
        self.assertIsNone(cg.vwap([(100, 1)], 210))

    def test_book_is_scaled_per_unit_and_bad_books_are_refused(self):
        r = {**row(0.0), "k": 1000}
        good = dict(bids=[dict(price="9.9", remaining_base_amount="100")], asks=[dict(price="10.1", remaining_base_amount="100")])
        self.assertAlmostEqual(cg.book("Lighter", r, 300, lambda u: good)["mid"], 0.01)
        for bad in (dict(good, bids=[]), dict(good, bids=[dict(price="10.2", remaining_base_amount="100")]),
                    dict(good, asks=[dict(price="10.1", remaining_base_amount="1")])):
            with self.assertRaises(cg.BadData):
                cg.book("Lighter", r, 300, lambda u, bad=bad: bad)
        old = dict(levels=[[dict(px="9", sz="100")], [dict(px="10", sz="100")]], time=(T0 - 60) * 1000)
        with self.assertRaises(cg.BadData):
            cg.book("Hyperliquid", r, 300, lambda u, b: old, lambda: T0)

    def test_txflow_funding_is_a_percent_over_its_own_interval(self):
        def get(u, b):
            if b["type"] == "l2Book":
                return dict(data=dict(time=T0 * 1000, levels=[[dict(px="99", sz="100")], [dict(px="101", sz="100")]]))
            return dict(data=dict(nodeCtx=dict(oraclePx="100", funding="0.08", prevFundingTime=0, nextFundingTime=8 * 3600000)))
        x = cg.book("TxFlow", row(4.5), 300, get, lambda: T0)
        self.assertAlmostEqual(x["funding"], 0.0001)
        self.assertEqual(x["index"], 100)

    def test_listings(self):
        meta = [dict(universe=[dict(name="BTC", szDecimals=3, maxLeverage=40), dict(name="OLD", szDecimals=1, maxLeverage=3, isDelisted=True)]),
                [dict(oraclePx="100", funding="0.00001", dayNtlVlm="5")] * 2]
        xyz = [dict(universe=[dict(name="xyz:TSLA", szDecimals=3, maxLeverage=20, growthMode="enabled", deployerFeeScale="1.0"),
                              dict(name="xyz:ABC", szDecimals=3, maxLeverage=20, deployerFeeScale="0.5"),
                              dict(name="xyz:NOFEE", szDecimals=3, maxLeverage=20)]),
               [dict(oraclePx="100", funding="0", dayNtlVlm="5")] * 3]
        x = cg.list_hyperliquid(lambda u, b: xyz if "dex" in b else meta)
        self.assertEqual(sorted(x), ["ABC", "BTC", "TSLA"])  # an unknown fee is left out, not guessed
        self.assertAlmostEqual(x["TSLA"]["fee"], 0.9)
        self.assertAlmostEqual(x["ABC"]["fee"], 6.75)
        self.assertAlmostEqual(x["BTC"]["fee"], 4.5)
        d = dict(symbol="ETH", market_id=0, status="active", market_type="perp", taker_fee="0.0000", index_price="100",
                 supported_size_decimals=2, daily_quote_token_volume=1, min_base_amount="0.1", min_initial_margin_fraction=200)
        got = cg.list_lighter(lambda u: dict(order_book_details=[d, {**d, "symbol": "PAID", "taker_fee": "0.0500"}]) if "Details" in u
                              else dict(funding_rates=[dict(market_id=0, exchange="lighter", rate=0.0008), dict(market_id=0, exchange="binance", rate=1)]))
        self.assertEqual(list(got), ["ETH"])
        self.assertAlmostEqual(got["ETH"]["funding"], 0.0001)

    def test_qfex_calendar(self):
        h = dict(tz="America/New_York", monday=[dict(session="pre_market", open="04:00:00", close="09:30:00"),
                                                dict(session="open", open="09:30:00", close="16:00:00")],
                 friday=[dict(session="weekend", open="00:00:00", close="23:59:59")])
        self.assertTrue(cg.session_open(h, utc(2026, 12, 21, 15)))
        self.assertFalse(cg.session_open(h, utc(2026, 12, 21, 13)))
        self.assertFalse(cg.session_open(h, utc(2026, 12, 25, 15)))
        self.assertFalse(cg.session_open(None, utc(2026, 12, 21, 15)))
        self.assertFalse(cg.session_open(dict(h, tz="Asia/Seoul"), utc(2026, 12, 21, 15)))

    def test_choice_needs_two_exchanges_and_one_product(self):
        a = {"BTC": row(0), "QNT": {**row(0), "index": 62.0}, "SOLO": row(0)}
        b = {"BTC": row(0), "QNT": {**row(0), "index": 117.0}}
        self.assertEqual(cg.choose({"QFEX": a, "Lighter": b}, 10), ["BTC"])


class RoundTests(unittest.TestCase):
    """Whole rounds with a MOCK reader: history, entry, restart, exit."""

    class Reader:
        def __init__(self):
            self.t, self.gap, self.i = T0, 0.0, 0

        def clock(self):
            return self.t

        def lists(self):
            r = {A: {"X": row(0.0)}, B: {"X": row(4.5)}, "RISEx": {}, "TxFlow": {}}
            return r, {"QFEX": "URLError"}

        def books(self, want, lists, usd):
            self.i += 1
            m = 100 + self.i / 1000
            x = {A: q(self.t, m), B: q(self.t, m * (1 + (self.gap + (-1) ** self.i * 0.5) / 1e4))}
            return {"X": {v: x[v] for v, _ in want}}, {}

    def test_entry_restart_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "x.sqlite3")
            s, r = cg.Store(path), self.Reader()
            d = s.desk(CFG)
            for _ in range(30):
                cg.step(s, d, r)
                r.t += 60
            self.assertEqual(d.s["pos"], [])
            r.gap = 60
            _, ev = cg.step(s, d, r)
            self.assertEqual([e["kind"] for e in ev], ["OPEN"])
            hist = [tuple(x) for x in d.hist[("X", A, B)]]
            s.db.close()
            s = cg.Store(path)
            d2 = s.desk(CFG)
            self.assertEqual(d2.s, json.loads(json.dumps(d.s)))
            self.assertEqual([tuple(x) for x in d2.hist[("X", A, B)]], hist)
            r.t += 60
            r.gap = 0
            _, ev = cg.step(s, d2, r)
            self.assertEqual(ev[-1]["reason"], "CONVERGED")
            self.assertGreater(d2.total(), 1001)
            text = cg.report(s)
            self.assertIn("QFEX (URLError)", text)
            self.assertIn("CONVERGED", text)
            with self.assertRaises(SystemExit):
                s.desk(dict(CFG, leg_usd=100.0))
            s.db.close()

    def test_no_trading_vocabulary(self):
        with open(cg.__file__, encoding="utf8") as f:
            src = f.read()
        for word in ("/exchange", "private_key", "api_key", "Authorization", "signature", "wss://"):
            self.assertNotIn(word, src)


if __name__ == "__main__":
    unittest.main()
