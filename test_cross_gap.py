"""Seven-exchange paper funding + price-gap desk. Every price here is MOCK: these tests check mechanics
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
CFG = dict(min_obs=20, min_span_h=0.3, base_every_s=0, sample_s=0, leg_usd=300.0, balance=1400.0)
A, B = "Lighter", "Hyperliquid"


def q(ts, mid=100.0, half=1.0, index=100.0, funding=0.0):
    """MOCK executable quote: `half` bps from mid to the average fill price."""
    return dict(at=ts, mid=mid, sell=mid * (1 - half / 1e4), buy=mid * (1 + half / 1e4), index=index, funding=funding, every=1.0)


def row(fee, step=0.001, crypto=True, **kw):
    return dict(market="1", k=1, index=100.0, funding=0.0, step=step, fee=fee, volume=1e6, crypto=crypto,
                minimum=0.0, lev=20.0, every=1.0, **kw)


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
        self.assertAlmostEqual(e["funding"], -48)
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


class FundingTests(Base):
    """MOCK rates: B (short) pays 3 bps an hour more than A for a day."""

    def carry(self, rate=0.0003, hours=14, **cfg):
        d = cg.Desk({**CFG, **cfg})
        for i in range(hours * 4):
            self.t = T0 + 900 * i
            b = self.pair((-1) ** i * 0.5)
            for x in b.values():  # a price that never moves is treated as a frozen book
                for k in ("mid", "sell", "buy"):
                    x[k] *= 1 + i / 1e6
            b[A]["funding"], b[B]["funding"] = 0.0, rate if not callable(rate) else rate(i)
            s = d.scan(self.t, "X", b, ROWS, True)
        return d, s, b

    def test_opens_when_funding_repays_the_costs_in_time(self):
        d, s, b = self.carry()
        self.assertEqual((s["why"], s["long"], s["short"]), ("FUNDING", A, B))
        e = s["edge"]
        self.assertAlmostEqual(e["funding"], 3 * 72, places=4)
        self.assertAlmostEqual(e["net"], 3 * 72 - 15, delta=1.5)  # 9 fee, 4 spread, 2 slippage
        self.assertAlmostEqual(e["repay_h"], 5, delta=0.5)

    def test_refuses_short_history_weak_unstable_or_slow_funding(self):
        self.assertIsNone(self.carry(hours=10)[1])
        self.assertIsNone(self.carry(rate=0.00003)[1])  # 0.3 bps an hour needs 50 h
        self.assertIsNone(self.carry(rate=lambda i: 0.0009 if (i // 4) % 2 else -0.0003)[1])

    def test_a_spike_counts_only_at_the_daily_median(self):
        _, s, _ = self.carry(rate=lambda i: 0.003 if i > 50 else 0.0002)
        self.assertAlmostEqual(s["rate"], 2.0, places=4)

    def test_position_limit_flip_and_hold(self):
        d, s, b = self.carry()
        self.assertTrue(d.open(self.t + 2, s, b[A], b[B], ROWS))
        p = d.s["pos"][0]
        self.assertIsNone(d.exit_reason(self.t + 30 * 3600, p, b[A], b[B]))  # not a 24 h trade
        self.assertEqual(d.exit_reason(self.t + 169 * 3600, p, b[A], b[B]), "MAX_HOLD")
        b[B]["funding"] = -0.0001
        d.accrue(self.t + 60, p, b[A], b[B])
        self.assertIsNone(d.exit_reason(self.t + 3600, p, b[A], b[B]))
        self.assertEqual(d.exit_reason(self.t + 3 * 3600, p, b[A], b[B]), "FUNDING_FLIP")
        b[B]["funding"] = 0.0002
        d.accrue(self.t + 120, p, b[A], b[B])
        self.assertIsNone(d.exit_reason(self.t + 3 * 3600, p, b[A], b[B]))
        d.s["pos"].append(dict(p, asset="Y", long="QFEX", short="TxFlow"))
        self.assertEqual(d.blocked(dict(s, asset="Z", long="RISEx", short="Extended")), "POSITION_LIMIT")

    def test_payment_follows_the_exchange_interval(self):
        d, p = self.opened()
        p.update(rate_a=0.0, rate_b=0.0001, every_b=8.0, last=utc(2026, 12, 21, 15, 30))
        d.accrue(utc(2026, 12, 21, 15, 59), p)
        for h in range(16, 24):
            d.accrue(utc(2026, 12, 21, h, 0), p)
        self.assertAlmostEqual(p["funding_b"], 0.0008 * p["qty"] * p["pb"])  # one payment, at 16:00
        self.assertEqual(p["flags"], [])


class MatchTests(Base):
    def test_variational_quote_meets_the_nearest_earlier_book_once(self):
        d = cg.Desk(CFG)
        V, X = "Variational", "Extended"
        d.scan(T0, "X", {V: q(T0 - 300), X: q(T0, 100)}, {V: row(0), X: row(3.5)}, True)
        self.assertEqual(d.why[("X", V, X)], "UNSYNCED")
        late = {V: q(T0 - 5, 100), X: q(T0 + 55, 105)}
        d.scan(T0 + 55, "X", late, {V: row(0), X: row(3.5)}, True)
        self.assertAlmostEqual(d.hist[("X", V, X)][0][1], 0)  # compared with 100, not 105
        d.scan(T0 + 58, "X", late, {V: row(0), X: row(3.5)}, True)
        self.assertEqual(len(d.hist[("X", V, X)]), 1)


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
        self.assertAlmostEqual(d.total(), 1400 + c["net"])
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
        d.accrue(self.t + 120, p, dict(q(0), funding=0.0001), dict(q(0), funding=0.0003))  # same hour
        self.assertEqual(p["funding_a"], 0)
        d.accrue(T0 + 3600, p)
        self.assertAlmostEqual(p["funding_a"], -0.0001 * p["qty"] * p["pa"])
        self.assertAlmostEqual(p["funding_b"], 0.0003 * p["qty"] * p["pb"])
        self.assertEqual(p["flags"], [])
        p["every_b"] = 8.0  # the short exchange pays every 8 hours: nothing is due yet
        d.accrue(T0 + 3660, p)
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
        p["funding_a"] = -300 * 46 / 1e4
        ok = self.pair(20)
        self.assertEqual(d.exit_reason(self.t + 60, p, ok[A], ok[B]), "FUNDING_COST")

    def test_liquidation_loses_the_whole_margin_of_that_leg(self):
        d, p = self.opened()
        up = {A: q(self.t, 150.0), B: q(self.t, 150.0 * 1.006)}
        a, b = d.value(p, up[A], up[B])
        d.close(self.t + 60, p, up[A], up[B], "LIQUIDATED")
        self.assertAlmostEqual(d.s["closed"][0]["net"], a + min(b, -150))

    def test_limits(self):
        d, p = self.opened()
        s = dict(asset="Y", why="GAP", long=A, short="QFEX")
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
        self.assertEqual(cg.ticker("1000000MOG"), ("MOG", 1000000))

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

    def test_variational_and_extended_listings(self):
        def m(t, **kw):
            return dict(dict(ticker=t, mark_price="10", volume_24h="5", quotes=dict(
                updated_at="2026-12-21T15:00:55.123456789Z", size_1k=dict(bid="9.99", ask="10.01")),
                funding=dict(interval_seconds=28800, next=dict(interval_rate="0.0008"))), **kw)
        x = cg.list_variational(lambda u: dict(listings=[m("1000PEPE-PERP"), m("CL-PERP"), m("XAU-SWAP"), m("BAD-PERP", mark_price=None)]))
        self.assertEqual(list(x), ["PEPE"])  # no oil: the contract month is not published
        self.assertAlmostEqual(x["PEPE"]["funding"], 0.0001)
        b = cg.book("Variational", x["PEPE"], 200, clock=lambda: T0)
        self.assertAlmostEqual(b["mid"], 0.01)
        self.assertEqual((b["at"], b["every"]), (T0 - 5, 8.0))
        with self.assertRaises(cg.BadData):
            cg.book("Variational", x["PEPE"], 200, clock=lambda: T0 + 200)

        def e(name, cat="Crypto", rfq=False):
            return dict(name=name + "-USD", assetName=name, status="ACTIVE", type="PERPETUAL", category=cat, isRfq=rfq,
                        marketStats=dict(indexPrice="10", fundingRate="0.0001", dailyVolume="7"),
                        tradingConfig=dict(minOrderSizeChange="0.1", minOrderSize="1", maxLeverage="10"))
        x = cg.list_extended(lambda u: dict(data=[e("BTC"), e("NVDA_24_5", "RWA"), e("XBR", "RWA"), e("ADA", rfq=True)]))
        self.assertEqual({a: r["fee"] for a, r in x.items()}, {"BTC": 3.5, "NVDA": 1.5, "BZ": 1.5})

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
        b["QNT"], c = {**row(0), "index": 62.1}, {"QNT": {**row(0), "index": 117.0}}
        self.assertIn("QNT", cg.choose({"QFEX": a, "Lighter": b, "Extended": c}, 10))  # one odd product hides nothing

    def test_choice_adds_wide_funding_and_respects_the_lighter_limit(self):
        def x(vol, rate):
            return {**row(0), "volume": vol, "funding": rate}
        a = {"BIG": x(9e9, 0), "MID": x(9e8, 0), "XMR": x(1e6, -0.001), "TINY": x(1e3, 0.01)}
        b = {"BIG": x(9e9, 0), "MID": x(9e8, 0), "XMR": x(1e6, 0.0), "TINY": x(1e3, 0)}
        self.assertEqual(cg.choose({"QFEX": a, "Extended": b}, 2, 1, 1e5), ["BIG", "XMR"])
        self.assertEqual(cg.choose({"QFEX": a, "Lighter": b}, 4, 0, 1e5, 1), ["BIG"])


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
            total = d2.total()
            d3 = s.desk(dict(CFG, leg_usd=100.0))  # changed settings: new money, old result kept
            self.assertEqual((d3.total(), d3.s["closed"]), (1400, []))
            self.assertGreater(len(d3.hist[("X", A, B)]), 20)
            old = json.loads(s.db.execute("select v from kv where k like 'period:%'").fetchone()[0])
            self.assertAlmostEqual(sum(old["state"]["cash"].values()), total)
            s.db.close()

    def test_variational_waits_for_a_quote_made_after_the_signal(self):
        V, X = "Variational", "Extended"

        class Slow(self.Reader):
            def lists(self):
                return {V: {"X": {**row(0.0), "step": 1e-9}}, X: {"X": row(3.5)}, "RISEx": {}, "TxFlow": {}}, {}

            def books(self, want, lists, usd):
                self.i += 1
                m = 100 + self.i / 1000
                x = {V: {**q(self.t - 8, m), "index": 100.4}, X: q(self.t, m * (1 + (self.gap + (-1) ** self.i * 0.5) / 1e4))}
                return {"X": {v: x[v] for v, _ in want}}, {}
        s, r = cg.Store(":memory:"), Slow()
        d = s.desk(CFG)
        for _ in range(30):
            cg.step(s, d, r)
            r.t += 60
        r.gap = 60
        cg.step(s, d, r)
        self.assertEqual((len(d.s["pos"]), len(d.s["pending"])), (0, 1))
        r.t += 60
        _, ev = cg.step(s, d, r)
        self.assertEqual([e["kind"] for e in ev if e["kind"] == "OPEN"], ["OPEN"])
        self.assertEqual(d.s["pending"], [])
        r.t += 60
        r.gap = 0
        cg.step(s, d, r)
        self.assertEqual(d.s["pos"][0]["exit"][0], "CONVERGED")
        r.t += 60
        cg.step(s, d, r)
        self.assertEqual(d.s["closed"][0]["reason"], "CONVERGED")
        s.db.close()

    def test_no_trading_vocabulary(self):
        with open(cg.__file__, encoding="utf8") as f:
            src = f.read()
        for word in ("/exchange", "private_key", "api_key", "Authorization", "signature", "wss://"):
            self.assertNotIn(word, src)


if __name__ == "__main__":
    unittest.main()
