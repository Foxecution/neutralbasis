"""Five-exchange paper funding + price-gap desk. Every price here is MOCK: these tests check mechanics
and accounting, they are not evidence that the strategy earns money."""
import datetime as dt
import json
import os
import tempfile
import unittest

import cross_gap as cg
import gap_streams as gs


def utc(*a):
    return dt.datetime(*a, tzinfo=dt.timezone.utc).timestamp()


T0 = utc(2026, 12, 21, 15, 1)
CFG = dict(min_obs=20, min_span_h=0.3, base_every_s=0, sample_s=0, leg_usd=300.0, leverage=2.0, balance=1000.0,
           max_positions=4, fund_positions=2,
           min_net_bps=10.0, max_skew_s=15)
A, B = "Lighter", "RISEx"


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
        d.s["pos"].append(dict(p, asset="Y", long="QFEX", short="Variational"))
        self.assertEqual(d.blocked(dict(s, asset="Z", long="Lighter", short="Extended")), "POSITION_LIMIT")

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
        self.assertEqual(d.why[("X", X, V)], "UNSYNCED")
        late = {V: q(T0 - 5, 100), X: q(T0 + 55, 105)}
        d.scan(T0 + 55, "X", late, {V: row(0), X: row(3.5)}, True)
        self.assertAlmostEqual(d.hist[("X", X, V)][0][1], 0)  # compared with 100, not 105
        d.scan(T0 + 58, "X", late, {V: row(0), X: row(3.5)}, True)
        self.assertEqual(len(d.hist[("X", X, V)]), 1)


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
        s["long"] = "Extended"
        self.assertIsNone(d.blocked(s))
        self.assertEqual(d.blocked({**s, "asset": "X"}), "ASSET_OPEN")
        d.s["halted"] = True
        self.assertEqual(d.blocked(s), "HALTED")

    def test_leverage_follows_the_stricter_market(self):
        d = cg.Desk()  # real settings: 200 $ margin, 5x
        for lev, want in ((None, 1000), (50.0, 1000), (5.0, 1000), (3.0003, 600), (2.0, 400), (1.0, 200), (0.5, None)):
            got = d.sizes({**ROWS[A], "lev": lev}, {**ROWS[B], "lev": 50.0})
            self.assertEqual(got[0] if got else None, want)

    def test_a_3x_coin_is_traded_with_600(self):
        d = self.desk(leg_usd=1000.0, leverage=5.0, balance=1250.0)
        rows = {A: {**ROWS[A], "lev": 3.0003}, B: ROWS[B]}
        s = d.scan(self.t, "X", self.pair(60), rows, True)
        b = self.pair(60)
        u = d.pick(s, lambda usd: (b[A], b[B]), rows)
        self.assertEqual(u, 600)
        self.assertTrue(d.open(self.t + 2, s, b[A], b[B], rows, usd=u))
        p = d.s["pos"][0]
        self.assertAlmostEqual(p["qty"] * p["pa"], 600, delta=0.2)
        self.assertEqual(p["margin"], 200)
        self.assertAlmostEqual(p["maint"], 0.2, delta=0.001)
        self.assertFalse(self.desk().open(self.t + 2, s, b[A], b[B], {**rows, A: {**ROWS[A], "lev": 0.5}}))

    def test_size_with_the_most_profit_is_picked(self):
        d = self.desk(leg_usd=1000.0, leverage=5.0, balance=1250.0)
        s = d.scan(self.t, "X", self.pair(60), ROWS, True)

        def legs(cost):
            return lambda u: cost.get(u) and tuple(q(self.t, x["mid"], half=cost[u]) for x in self.pair(60).values())
        # net bps is about 49 - 4 x half spread
        self.assertEqual(d.pick(s, legs({1000: 1, 800: 1, 600: 1, 400: 1, 200: 1}), ROWS), 1000)
        self.assertEqual(d.pick(s, legs({1000: 9, 800: 7, 600: 2, 400: 1, 200: 1}), ROWS), 600)
        self.assertEqual(d.pick(s, legs({400: 1, 200: 1}), ROWS), 400)  # book too thin for more
        self.assertEqual(d.pick(s, legs({1000: 30, 200: 30}), ROWS), 200)  # nothing pays: reported at the smallest
        self.assertIsNone(d.pick(s, legs({}), ROWS))
        d.cfg["min_profit_usd"] = 5.0
        self.assertFalse(d.good(s, s["edge"], 1000))

    def test_leaves_before_the_exchange_closes_a_leg(self):
        d, p = self.opened()  # 300 $ leg, 150 $ margin, 5% maintenance: a leg can lose 135 $
        x = {A: q(self.t, 136.0), B: q(self.t, 136.0 * 1.006)}
        self.assertEqual(d.exit_reason(self.t + 60, p, x[A], x[B]), "LIQ_NEAR")
        x = {A: q(self.t, 125.0), B: q(self.t, 125.0 * 1.006)}
        self.assertIsNone(d.exit_reason(self.t + 60, p, x[A], x[B]))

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
        thin = cg.book("Lighter", r, [900, 600, 300], lambda u: good)  # 990 $ on the bid
        self.assertEqual(sorted(thin["steps"]), [300, 600, 900])
        thin = cg.book("Lighter", r, [2000, 300], lambda u: good)
        self.assertEqual(list(thin["steps"]), [300])
        self.assertIsNone(cg.sized(thin, 2000))
        old = dict(bids=[["9", "100"]], asks=[["10", "100"]], timestamp=(T0 - 60) * 1000)
        with self.assertRaises(cg.BadData):
            cg.book("QFEX", r, 300, lambda u: old, lambda: T0)

    def test_listings(self):
        d = dict(symbol="ETH", market_id=0, status="active", market_type="perp", taker_fee="0.0000", index_price="100",
                 supported_size_decimals=2, daily_quote_token_volume=1, min_base_amount="0.1", min_initial_margin_fraction=200, strategy_index=2)
        got = cg.list_lighter(lambda u: dict(order_book_details=[
            d, {**d, "symbol": "PAID", "taker_fee": "0.0500"}, {**d, "symbol": "BTC"}, {**d, "symbol": "AAPL", "strategy_index": 5},
            {**d, "symbol": "IWM", "strategy_index": 5}, {**d, "symbol": "XAG", "strategy_index": 3}]) if "Details" in u
                              else dict(funding_rates=[dict(market_id=0, exchange="lighter", rate=0.0008), dict(market_id=0, exchange="binance", rate=1)]))
        self.assertEqual({a: (r["crypto"], r["us"]) for a, r in got.items()}, {
            "ETH": (True, False), "BTC": (True, False), "AAPL": (False, True), "IWM": (False, True), "XAG": (False, False)})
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

    def test_every_asset_on_two_exchanges_is_watched(self):
        a, b, c = {"BTC": 1, "SOLO": 1}, {"BTC": 1, "WLD": 1}, {"WLD": 1}
        self.assertEqual(cg.shared({"QFEX": a, "Lighter": b, "Extended": c}), ["BTC", "WLD"])

    def test_widen_keeps_the_earlier_price_and_adds_the_size_cost(self):
        x = cg.widen(q(T0, 100, half=1), q(T0 + 40, 200, half=5))
        self.assertAlmostEqual(x["sell"], 99.95)
        self.assertAlmostEqual(x["buy"], 100.05)
        self.assertEqual(x["at"], T0)


class StreamTests(unittest.TestCase):
    def test_messages_of_each_exchange(self):
        s = gs.Stream("Lighter")
        s.apply(dict(type="update/ticker", channel="ticker:7", ticker=dict(b=dict(price="9", size="1"), a=dict(price="10", size="2"))))
        s.apply(dict(type="connected"))
        self.assertEqual(s.top, {7: (9.0, 1.0, 10.0, 2.0)})
        s.apply(dict(type="update/ticker", channel="ticker:7", ticker=dict(b=dict(price="0", size="0"), a=dict(price="10", size="2"))))
        self.assertEqual(s.top, {})  # one side empty: no price
        s = gs.Stream("Extended")
        s.apply(dict(type="SNAPSHOT", data=dict(m="BTC-USD", b=[dict(p="9", q="1")], a=[dict(p="10", q="2")])))
        self.assertEqual(s.top["BTC-USD"], (9.0, 1.0, 10.0, 2.0))
        s = gs.Stream("QFEX")
        s.apply(dict(type="bbo", symbol="AAPL-USD", bid=[["9", "1"]], ask=[["10", "2"]]))
        s.apply(dict(type="subscribed", contents=[dict(symbol="X")]))
        self.assertEqual(s.top, {"AAPL-USD": (9.0, 1.0, 10.0, 2.0)})

    def test_risex_book_is_rebuilt_from_changes(self):
        def m(kind, bids, asks):
            return dict(channel="orderbook", type=kind, market_id="1", data=dict(
                bids=[dict(price=p, quantity=x) for p, x in bids], asks=[dict(price=p, quantity=x) for p, x in asks]))
        s = gs.Stream("RISEx")
        s.apply(m("update", [("9", "1")], [("10", "1")]))
        self.assertEqual(s.top, {})  # nothing before the full picture
        s.apply(m("snapshot", [("9", "1"), ("8", "5")], [("10", "1"), ("11", "4")]))
        s.apply(m("update", [("9", "0")], [("10", "0"), ("10.5", "3")]))
        self.assertEqual(s.top[1], (8.0, 5.0, 10.5, 3.0))

    def test_a_broken_link_forgets_every_price(self):
        class Fake:
            def __init__(self, url):
                self.n = 0

            def recv(self):
                self.n += 1
                if self.n > 1:
                    raise ConnectionError("closed")
                return json.dumps(dict(type="SNAPSHOT", data=dict(m="A", b=[dict(p="9", q="1")], a=[dict(p="10", q="1")])))

            def send(self, op, data=b""):
                pass

            def close(self):
                pass
        s = gs.Stream("Extended", connect=Fake)
        s.markets = ("A",)
        with self.assertRaises(ConnectionError):
            s.once()
        self.assertEqual((s.count, s.top, s.alive), (1, {}, 0.0))

    def test_only_public_subscriptions_can_be_sent(self):
        sent = json.dumps([gs.requests(v, m) for v, m in (("Lighter", [1]), ("QFEX", ["A-USD"]), ("RISEx", [2]), ("Extended", ["B"]))])
        self.assertEqual(json.loads(sent), [
            [dict(type="subscribe", channel="ticker/1")], [dict(type="subscribe", channels=["bbo"], symbols=["A-USD"])],
            [dict(method="subscribe", params=dict(channel="orderbook", market_ids=[2]))], []])
        with self.assertRaises(ValueError):
            gs.requests("Lighter", ["1/../../account"])

    def test_live_prices_need_a_living_stream(self):
        class S:
            top, alive, error, want = {"1": (99.0, 1.0, 101.0, 1.0)}, T0, None, staticmethod(lambda m: None)
        live = cg.Live(cg.CONFIG, clock=lambda: T0, streams={A: S(), B: S()})
        live.lists, live.universe = {A: {"X": row(0.0)}, B: {"X": row(3.0)}}, ["X"]
        live.read, live.next = {A: T0, B: T0}, {v: T0 + 99 for v in cg.VENUES}
        self.assertEqual(set(live.tick()[2]["X"]), {A, B})
        self.assertEqual(live.tick()[2]["X"][A]["mid"], 100)
        live.streams[B].alive = T0 - 60
        self.assertEqual(set(live.tick()[2]["X"]), {A})
        self.assertIn(B + " akis", live.tick()[1])

    def test_extended_fill_uses_the_pushed_price_not_its_old_full_book(self):
        class S:
            top, alive, error = {"1": (199.99, 1.0, 200.01, 1.0)}, T0, None
        stale = dict(data=dict(bid=[dict(price="99.9", qty="90")], ask=[dict(price="100.1", qty="90")]))
        live = cg.Live(cg.CONFIG, get=lambda u: stale, clock=lambda: T0, streams={"Extended": S()})
        x = live.depth("X", ["Extended"], {"Extended": {"X": row(3.5)}})["Extended"]
        self.assertAlmostEqual(x["mid"], 200)
        self.assertAlmostEqual(x["buy"], 200.2)
        live.streams["Extended"].alive = T0 - 60
        self.assertIsNone(live.depth("X", ["Extended"], {"Extended": {"X": row(3.5)}}))


class RoundTests(unittest.TestCase):
    """Whole rounds with MOCK live prices: history, entry, restart, exit."""

    class Live:
        rows, other = {A: {"X": row(0.0)}, B: {"X": row(4.5)}}, {"QFEX": "URLError"}
        universe = ["X"]

        def __init__(self):
            self.t, self.gap, self.i, self.full = T0, 0.0, 0, None
            self.waits, self.after = 0, []  # what each delay changes, in turn

        def clock(self):
            return self.t

        def quotes(self, gap):
            m = 100 + self.i / 1000
            return {v: q(self.t, m * (1 + x / 1e4)) for v, x in zip(self.rows, (0, gap))}

        def tick(self):
            self.i += 1
            return self.rows, self.other, {"X": self.quotes(self.gap + (-1) ** self.i * 0.5)}

        def wait(self, seconds):
            self.t += seconds
            self.waits += 1

        def depth(self, asset, venues, lists, partial=False):
            x = self.quotes(self.gap if self.full is None else self.full)
            if self.waits and self.after:
                x.update(self.after[min(self.waits, len(self.after)) - 1])
            return {v: x[v] for v in venues if x[v]}

    def test_entry_restart_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "x.sqlite3")
            s, r = cg.Store(path), self.Live()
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
            self.assertEqual(d2.rates[("X", A)], d.rates[("X", A)])
            text = cg.report(s)
            self.assertIn("QFEX (URLError)", text)
            self.assertIn("CONVERGED", text)
            total = d2.total()
            d3 = s.desk(dict(CFG, leg_usd=100.0))  # changed settings: new money, old result kept
            self.assertEqual((d3.total(), d3.s["closed"]), (1000, []))
            self.assertGreater(len(d3.hist[("X", A, B)]), 20)
            old = json.loads(s.db.execute("select v from kv where k like 'period:%'").fetchone()[0])
            self.assertAlmostEqual(sum(old["state"]["cash"].values()), total)
            s.db.close()

    def test_variational_waits_for_a_quote_made_after_the_signal(self):
        V, X = "Variational", "Extended"

        class Slow(self.Live):
            rows, other = {V: {"X": {**row(0.0), "step": 1e-9}}, X: {"X": row(3.5)}}, {}
        s, r = cg.Store(":memory:"), Slow()
        d = s.desk(CFG)
        for _ in range(30):
            cg.step(s, d, r)
            r.t += 60
        r.gap = 60
        cg.step(s, d, r)
        self.assertEqual((len(d.s["pos"]), len(d.s["pending"])), (0, 1))
        cg.step(s, d, r)  # still the same quote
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

    def test_a_gap_that_is_not_in_the_full_books_is_not_traded(self):
        s, r = cg.Store(":memory:"), self.Live()
        d = s.desk(CFG)
        for _ in range(30):
            cg.step(s, d, r)
            r.t += 60
        r.gap, r.full = 60, 5
        self.assertEqual([e["kind"] for e in cg.step(s, d, r)[1]], ["ENTRY_GONE"])
        r.t += 4
        self.assertEqual(cg.step(s, d, r)[1], [])  # rests before asking for the books again
        self.assertEqual(d.s["pos"], [])
        s.db.close()

    def ready(self, live=None):
        s, r = cg.Store(":memory:"), live or self.Live()
        self.addCleanup(s.db.close)
        d = s.desk(CFG)
        for _ in range(30):
            cg.step(s, d, r)
            r.t += 60
        r.gap = 60
        return s, d, r

    def test_fill_is_at_the_late_price(self):
        s, d, r = self.ready()
        r.after = [{A: q(r.t, 100.031 * 1.0002)}]  # 2 bps worse after the delay: still within the limit
        _, ev = cg.step(s, d, r)
        self.assertEqual([e["kind"] for e in ev], ["OPEN"])
        self.assertAlmostEqual(ev[0]["lag"], 1.0)
        self.assertAlmostEqual(ev[0]["shift"], 2.0, delta=0.05)
        self.assertAlmostEqual(d.s["pos"][0]["pa"], 100.031 * 1.0002 * 1.00015, delta=0.001)
        self.assertIn("ortalama kayip: 2.0", cg.report(s))

    def test_one_leg_alone_is_closed_at_a_loss(self):
        s, d, r = self.ready()
        m = 100.031
        r.after = [{B: q(r.t, m)}, {A: q(r.t, m * 0.999)}]  # B's price ran away; then A falls 10 bps
        _, ev = cg.step(s, d, r)
        self.assertEqual([e["kind"] for e in ev], ["ONE_LEG"])
        self.assertEqual((ev[0]["filled"], ev[0]["missed"]), (A, B))
        self.assertEqual(d.s["pos"], [])
        t = d.s["closed"][0]
        self.assertEqual(t["reason"], "ONE_LEG")
        self.assertAlmostEqual(t["net"], -300 * 13 / 1e4, delta=0.01)  # 10 move + 2 spread + 1 slip, no fee on A
        self.assertAlmostEqual(d.s["cash"][A], 200 + t["net"])
        self.assertAlmostEqual(d.s["cash"][B], 200)
        text = cg.report(s)
        self.assertIn("1 kez tek bacak", text)
        self.assertIn("en az 40 kapanmis islem (0)", text)

    def test_one_leg_on_the_sold_side_pays_its_fee(self):
        s, d, r = self.ready()
        r.after = [{A: q(r.t, 100.031 * 1.001)}]
        cg.step(s, d, r)
        t = d.s["closed"][0]
        self.assertAlmostEqual(t["net"], -300 * 12 / 1e4, delta=0.01)  # 2 spread + 1 slip + 9 fee on B
        self.assertAlmostEqual(d.s["cash"][B], 200 + t["net"])

    def test_nothing_fills_when_both_prices_ran_away_or_cannot_be_read(self):
        for after in ({A: q(0, 101.0), B: q(0, 100.0)}, {A: None, B: None}):
            s, d, r = self.ready()
            r.after = [after]
            _, ev = cg.step(s, d, r)
            self.assertEqual([e["kind"] for e in ev], ["MISSED"])
            self.assertEqual((d.s["pos"], d.s["closed"], d.total()), ([], [], 1000))

    def test_exit_is_at_the_late_price_and_is_retried(self):
        s, d, r = self.ready()
        cg.step(s, d, r)
        r.t, r.gap, r.waits = r.t + 60, 0, 0
        r.after = [{B: None}]
        _, ev = cg.step(s, d, r)
        self.assertEqual([e["kind"] for e in ev], ["EXIT_RETRY"])
        self.assertEqual(len(d.s["pos"]), 1)
        r.t, r.waits = r.t + 60, 0
        r.after = [{B: q(r.t, 100.033 * 1.002)}]  # 20 bps against us between deciding and filling
        cg.step(s, d, r)
        t = d.s["closed"][0]
        self.assertEqual(t["reason"], "CONVERGED")
        self.assertAlmostEqual(t["net"], 300 * 25 / 1e4, delta=0.03)  # 45 without the delay

    def test_variational_is_never_left_alone(self):
        V, X = "Variational", "Extended"

        class Slow(self.Live):
            rows, other = {V: {"X": {**row(0.0), "step": 1e-9}}, X: {"X": row(3.5)}}, {}
        s, d, r = self.ready(Slow())
        cg.step(s, d, r)
        r.t += 60
        r.after = [{X: q(r.t, 100.0)}]  # the other exchange fell 60 bps during the delay
        _, ev = cg.step(s, d, r)
        self.assertEqual([e["kind"] for e in ev], ["MISSED"])
        self.assertEqual((d.s["pos"], d.s["closed"]), ([], []))

    def test_rejected_signals_say_why(self):
        s, d, r = self.ready()
        r.full = 5
        self.assertEqual(cg.step(s, d, r)[1][0]["cause"], "GAP_CLOSED")
        s, d, r = self.ready()
        wide = {v: q(r.t, x["mid"], half=30.0) for v, x in r.quotes(60).items()}
        r.depth = lambda *a, **k: wide
        self.assertEqual(cg.step(s, d, r)[1][0]["cause"], "SIZE_COST")
        self.assertIn("miktarin masrafi 1", cg.report(s))

    def test_no_trading_vocabulary(self):
        for module in (cg, gs):
            with open(module.__file__, encoding="utf8") as f:
                src = f.read()
            for word in ("/exchange", "private_key", "api_key", "signature", "sendTx", "auth_v2", "makers", "orders"):
                self.assertNotIn(word, src)


if __name__ == "__main__":
    unittest.main()
