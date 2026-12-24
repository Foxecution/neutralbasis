"""Cross-exchange PRICE-GAP desk: RISEx, Lighter, QFEX, Hyperliquid, TxFlow. PAPER ONLY.

Reads public market data and simulates everything else: no account, no key, no order.
It buys the cheap exchange and sells the expensive one when the gap between two order
books is abnormal AGAINST THAT PAIR'S OWN recorded normal level, and only if what is left
after the four taker fees, both spreads, slippage and the estimated funding cost for the
whole maximum holding time is still at least `min_net_bps`. Funding that would be RECEIVED
is never counted as expected profit.

Known limits, on purpose visible in the report:
  - books are read about once a minute; shorter gaps are not seen;
  - both legs are assumed to fill at the next book read about two seconds later; real legs can fail;
  - funding is booked every hour from the last published ESTIMATE, not from settled payments;
  - the RISEx taker fee is third-party information (no public official table was readable).

Usage: python cross_gap.py run [--minutes N] | once | status   [--db PATH]
"""
import argparse
import concurrent.futures as cf
import datetime as dt
import json
import os
import sqlite3
import statistics
import sys
import time
import urllib.request

DEFAULT_DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data-gap", "cross_gap.sqlite3")
HOUR = 3600
VENUES = ("RISEx", "Lighter", "QFEX", "Hyperliquid", "TxFlow")
API = {
    "RISEx": "https://api.rise.trade/v1/",
    "Lighter": "https://mainnet.zklighter.elliot.ai/api/v1/",
    "QFEX": "https://api.qfex.com/",
    "Hyperliquid": "https://api.hyperliquid.xyz/info",
    "TxFlow": "https://rpc.txflow.com/info",
}
QFEX_VERSION = "?api_version=2026-10-29"  # pinned contract
# Lowest-tier taker fees in bps, read 2026-12-24. Hyperliquid stock markets are computed per market.
FEES = {
    "RISEx": 3.0,         # NOT VERIFIED: several third-party pages agree; official page unreachable
    "Lighter": 0.0,       # docs.lighter.xyz, Standard account; the live market fee must also be 0
    "Hyperliquid": 4.5,   # Hyperliquid fees, tier 0
    "TxFlow": 4.5,        # docs.txflow.com/trade/fees, VIP 0
    "QFEX": 5.0,          # docs.qfex.com/qfex/fees, tier 5: commodities and indices
    "QFEX_EQUITY": 10.0,  # same page: single stocks
}
# Same underlying, different ticker. The live index comparison still has to confirm every pair.
ALIAS = {
    "GOLD": "XAU", "SILVER": "XAG", "BRENTOIL": "BZ", "BRENT": "BZ", "WTI": "CL", "SP500": "US500",
    "XYZ100": "US100", "SKHX": "SKHYNIX", "SKHYNIXUSD": "SKHYNIX", "SMSN": "SAMSUNG", "SAMSUNGUSD": "SAMSUNG",
    "HYUNDAIUSD": "HYUNDAI", "XCU": "COPPER", "NG": "NATGAS", "PLATINUM": "XPT", "PALLADIUM": "XPD",
}
CONFIG = dict(
    venue_balance=200.0, leg_usd=300.0, leverage=2.0, maintenance=0.05, slip_bps=0.5,
    min_net_bps=10.0, sigmas=3.0, max_dev_bps=500.0, max_index_bps=25.0,
    window_h=72, min_span_h=6, min_obs=240, base_every_s=300,
    converged_bps=2.0, stop_bps=40.0, max_hold_h=24, halt_loss=0.05,
    max_positions=2, universe=40, max_age_s=20, max_skew_s=15, frozen_s=900, poll_s=60,
)


class BadData(ValueError):
    pass


def num(x):
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if v == v and abs(v) != float("inf") else None


def ticker(s):
    """(asset, how many units one contract holds)"""
    s, k = s.split(":")[-1].split("/")[0], 1
    if s.startswith("1000") and len(s) > 4:
        s, k = s[4:], 1000
    elif len(s) > 2 and s[0] == "k" and s[1:].isupper():
        s, k = s[1:], 1000
    return ALIAS.get(s, s), k


def call(url, body=None, timeout=12):
    h = {"Accept": "application/json", "User-Agent": "Mozilla/5.0 (compatible; market-data-reader/1.0)"}
    if url == API["TxFlow"]:
        h["x-api-version"] = "2026-08-16"  # documented; the answer shape depends on it
    if body is not None:
        h["Content-Type"] = "application/json"
        body = json.dumps(body).encode()
    with urllib.request.urlopen(urllib.request.Request(url, body, h), timeout=timeout) as r:
        return json.loads(r.read(20_000_000))


# ---- listings: {asset: row}; prices and sizes are per ONE unit of the asset ----
def row(market, k, index, funding_h, step, fee, volume, crypto, minimum=0.0, max_leverage=None):
    if not index or index <= 0 or step is None:
        raise BadData("index or step")
    return dict(market=market, k=k, index=index / k, funding=funding_h, step=step * k, fee=fee,
                volume=volume, crypto=crypto, minimum=(minimum or 0.0) * k, lev=max_leverage)


def put(out, name, make):
    """A malformed or doubly listed market is left out, never guessed."""
    asset, k = ticker(name)
    try:
        r = make(k)
    except (KeyError, TypeError, ValueError):
        return
    if r is not None:
        out[asset] = None if asset in out else r


def clean(out):
    return {a: r for a, r in out.items() if r}


def list_hyperliquid(get=call):
    out = {}
    for dex in (None, "xyz"):
        body = {"type": "metaAndAssetCtxs"}
        if dex:
            body["dex"] = dex
        meta, ctx = get(API["Hyperliquid"], body)
        for u, x in zip(meta["universe"], ctx):
            def make(k, u=u, x=x):
                if u.get("isDelisted") or (dex and u.get("haltTrading")):
                    return None
                fee = FEES["Hyperliquid"]
                if dex:  # HIP-3: 1+scale below 1, else 2*scale; growth mode pays a tenth
                    s = float(u["deployerFeeScale"])
                    fee *= (1 + s if s < 1 else 2 * s) * (0.1 if u.get("growthMode") == "enabled" else 1)
                return row(u["name"], k, num(x["oraclePx"]), num(x["funding"]), 10.0 ** -u["szDecimals"], fee,
                           num(x["dayNtlVlm"]), not dex, max_leverage=num(u["maxLeverage"]))
            put(out, u["name"], make)
    return clean(out)


def list_lighter(get=call):
    details = get(API["Lighter"] + "orderBookDetails")["order_book_details"]
    # "rate" is an 8-hour equivalent for every exchange in this answer
    rates = {q["market_id"]: num(q["rate"]) for q in get(API["Lighter"] + "funding-rates")["funding_rates"]
             if q.get("exchange") == "lighter"}
    out = {}
    for q in details:
        def make(k, q=q):
            if q["status"] != "active" or q["market_type"] != "perp" or num(q["taker_fee"]) != 0 \
                    or (q.get("market_config") or {}).get("force_reduce_only"):
                return None
            r = rates.get(q["market_id"])
            return row(q["market_id"], k, num(q["index_price"]), None if r is None else r / 8,
                       10.0 ** -q["supported_size_decimals"], FEES["Lighter"], num(q["daily_quote_token_volume"]),
                       None, num(q["min_base_amount"]), 1e4 / q["min_initial_margin_fraction"])
        put(out, q["symbol"], make)
    return clean(out)


def list_risex(get=call):
    out = {}
    for q in get(API["RISEx"] + "markets")["data"]["markets"]:
        def make(k, q=q):
            c = q["config"]
            if not q["active"] or not c["unlocked"] or q.get("reduce_only") or q.get("post_only") \
                    or "deprecated" in q["underlying"]:
                return None
            hours = float(q["funding_interval"]) / 3.6e12
            r = num(q["current_funding_rate"])
            return row(q["market_id"], k, num(q["index_price"]), None if r is None else r / hours,
                       num(c["step_size"]), FEES["RISEx"], num(q["quote_volume_24h"]), q["category"] == "crypto",
                       num(c["min_order_size"]), num(c["max_leverage"]))
        put(out, q.get("underlying") or "?", make)
    return clean(out)


def list_qfex(get=call):
    ref = get(API["QFEX"] + "refdata" + QFEX_VERSION)
    ref = {q["symbol"]: q for q in (ref["data"] if isinstance(ref, dict) else ref)}
    out = {}
    for q in get(API["QFEX"] + "md/contracts" + QFEX_VERSION)["data"]:
        def make(k, q=q):
            f = ref[q["ticker_id"]]
            if f["status"] != "ACTIVE" or f["quote_asset"] != "USD":
                return None
            r = num(q["funding_rate"])
            fee = FEES["QFEX_EQUITY" if f["product_category"] == "EQUITY" else "QFEX"]
            x = row(q["ticker_id"], k, num(q["index_price"]),
                    None if r is None else r * 60 / q["funding_interval_minutes"], num(f["lot_size"]), fee,
                    num(q["target_volume"]), False, num(f["min_quantity"]), num(f["default_max_leverage"]))
            x["hours"] = f["market_hours"]
            return x
        put(out, q["base_currency"], make)
    return clean(out)


def list_txflow(get=call):
    """Names only: index and funding come per market with the book (no bulk endpoint exists)."""
    out = {}
    for d in get(API["TxFlow"], {"type": "perpMeta", "exchangeId": "all"})["data"]["universe"]:
        def make(k, d=d):
            if d["haltTrading"] or d["delisted"] or d["quoteCurrency"] != "USDC":
                return None
            step = num(d["basePrecision"])
            return dict(market=str(d["index"]), k=k, index=None, funding=None, step=step * k, fee=FEES["TxFlow"],
                        volume=None, crypto=None, minimum=step * k, lev=num(d["maxLeverage"]))
        put(out, d["baseCurrency"], make)
    return clean(out)


LISTS = {"RISEx": list_risex, "Lighter": list_lighter, "QFEX": list_qfex,
         "Hyperliquid": list_hyperliquid, "TxFlow": list_txflow}


# ---- order books ----
def vwap(levels, usd):
    """Average price for `usd` of notional, or None when the visible book is too thin."""
    left = usd
    qty = 0.0
    for p, q in levels:
        take = min(left, p * q)
        qty += take / p
        left -= take
        if left <= 1e-9:
            return usd / qty
    return None


def ny(ts):
    """New York wall time by rule (Windows has no tz database by default)."""
    u = dt.datetime.fromtimestamp(ts, dt.timezone.utc).replace(tzinfo=None)

    def sunday(month, nth):
        first = dt.datetime(u.year, month, 1)
        return first + dt.timedelta(days=(6 - first.weekday()) % 7 + 7 * (nth - 1))

    dst = sunday(3, 2) + dt.timedelta(hours=7) <= u < sunday(11, 1) + dt.timedelta(hours=6)
    return u - dt.timedelta(hours=4 if dst else 5)


ZONES = {"America/New_York": 0, "America/Chicago": -1}


def session_open(hours, ts):
    """True only when QFEX's own published calendar (holidays included) says 'open'."""
    if not hours or hours.get("tz") not in ZONES:
        return False
    t = ny(ts) + dt.timedelta(hours=ZONES[hours["tz"]])
    day = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")[t.weekday()]
    now = t.strftime("%H:%M:%S")
    return any(s["session"] == "open" and s["open"] <= now <= s["close"] for s in hours.get(day) or [])


def book(venue, r, usd, get=call, clock=time.time):
    """Fresh executable prices for one market, per unit of the asset."""
    m, extra = r["market"], {}
    if venue == "RISEx":
        d = get(API["RISEx"] + "orderbook?market_id=%s&limit=50" % m)["data"]
        bids, asks, at = [[(num(x["price"]), num(x["quantity"])) for x in d[s]] for s in ("bids", "asks")] + [None]
    elif venue == "Lighter":
        d = get(API["Lighter"] + "orderBookOrders?market_id=%s&limit=50" % m)
        bids, asks, at = [[(num(x["price"]), num(x["remaining_base_amount"])) for x in d[s]] for s in ("bids", "asks")] + [None]
    elif venue == "QFEX":
        d = get(API["QFEX"] + "md/orderbook/" + m + QFEX_VERSION)
        bids, asks, at = [[(num(x[0]), num(x[1])) for x in d[s]] for s in ("bids", "asks")] + [d["timestamp"] / 1000]
    else:
        d = get(API[venue], {"type": "l2Book", "coin": m})
        d = d.get("data") or d
        bids, asks, at = [[(num(x["px"]), num(x["sz"])) for x in s] for s in d["levels"]] + [d["time"] / 1000]
        if venue == "TxFlow":
            c = get(API["TxFlow"], {"type": "activeAssetCtx", "coin": m})
            c = (c.get("data") or c)["nodeCtx"]
            hours = (c["nextFundingTime"] - c["prevFundingTime"]) / 3.6e6
            extra = dict(index=num(c["oraclePx"]) / r["k"], funding=num(c["funding"]) / 100 / hours)  # percent
    got = clock()
    if at is not None and abs(got - at) > 30:
        raise BadData("old book")
    bids = sorted(((p, q) for p, q in bids if p and q and p > 0 and q > 0), reverse=True)
    asks = sorted((p, q) for p, q in asks if p and q and p > 0 and q > 0)
    if not bids or not asks or bids[0][0] >= asks[0][0]:
        raise BadData("empty or crossed book")
    sell, buy = vwap(bids, usd), vwap(asks, usd)
    if not sell or not buy:
        raise BadData("thin book")
    k = r["k"]
    return dict(at=got, sell=sell / k, buy=buy / k, mid=(bids[0][0] + asks[0][0]) / 2 / k,
                index=r["index"], funding=r["funding"]) | extra


def choose(lists, size):
    """The shared assets with the most trading on their SECOND most active exchange."""
    rank = []
    for a in {a for v in lists.values() for a in v}:
        rows = [v[a] for v in lists.values() if a in v]
        vol = sorted((r["volume"] or 0.0 for r in rows), reverse=True)
        idx = [r["index"] for r in rows if r["index"]]
        if len(rows) > 1 and (len(idx) < 2 or max(idx) / min(idx) - 1 < 0.02):
            rank.append((-(vol[1]), -vol[0], a))
    return [a for _, _, a in sorted(rank)[:size]]


# ---- engine ----
class Desk:
    """Pure engine; state is JSON, so a restart resumes."""

    def __init__(self, cfg=None, state=None):
        self.cfg = {**CONFIG, **(cfg or {})}
        self.s = state or dict(pos=[], closed=[], halted=False, started=None, universe=[], universe_at=0,
                               cash={v: self.cfg["venue_balance"] for v in VENUES})
        self.hist, self.base, self.seen, self.events, self.why = {}, {}, {}, [], {}

    def event(self, ts, kind, **kw):
        self.events.append(dict(ts=ts, kind=kind, **kw))

    def total(self):
        return sum(self.s["cash"].values())

    def record(self, ts, asset, a, b, gap):
        self.hist.setdefault((asset, a, b), []).append((ts, gap))

    def normal(self, ts, key):
        """(base, sigma) from EARLIER observations only, refreshed every few minutes."""
        c, old = self.cfg, self.base.get(key)
        if old and 0 <= ts - old[0] < c["base_every_s"]:
            return old[1]
        h = [x for x in self.hist.get(key, []) if ts - c["window_h"] * HOUR <= x[0] < ts]
        self.hist[key] = h
        out = None
        if len(h) >= c["min_obs"] and h[-1][0] - h[0][0] >= c["min_span_h"] * HOUR:
            g = [x[1] for x in h]
            base = statistics.median(g)
            out = (base, 1.4826 * statistics.median(abs(x - base) for x in g))
        self.base[key] = (ts, out)
        return out

    def usable(self, qa, qb):
        """Why this pair of books may not be compared, or None."""
        c = self.cfg
        if abs(qa["at"] - qb["at"]) > c["max_skew_s"]:
            return "UNSYNCED"
        if not qa["index"] or not qb["index"]:
            return "NO_INDEX"
        if abs(qa["index"] / qb["index"] - 1) * 1e4 > c["max_index_bps"]:
            return "INDEX_MISMATCH"  # another instrument, contract month, unit or a broken feed
        return None

    def frozen(self, venue, asset, q):
        key, now = (venue, asset), (q["sell"], q["buy"])
        last = self.seen.get(key)
        if not last or last[0] != now:
            self.seen[key] = (now, q["at"])
            return False
        return q["at"] - last[1] > self.cfg["frozen_s"]

    def edge(self, qa, qb, fee_a, fee_b, base):
        """Long a / short b. Every part in bps of one leg; None if funding is unknown."""
        c = self.cfg
        if qa["funding"] is None or qb["funding"] is None:
            return None
        gross = (qb["sell"] / qa["buy"] - 1) * 1e4 - base
        exit_half = ((qa["mid"] - qa["sell"]) / qa["mid"] + (qb["buy"] - qb["mid"]) / qb["mid"]) * 1e4
        fees = 2 * (fee_a + fee_b)
        hourly = (qb["funding"] - qa["funding"]) * 1e4  # short receives b, long pays a
        funding_cost = max(0.0, -hourly * c["max_hold_h"])
        net = gross - exit_half - fees - 4 * c["slip_bps"] - funding_cost
        return dict(gross=gross, exit=exit_half, fees=fees, slip=4 * c["slip_bps"], funding_cost=funding_cost,
                    funding_hourly=hourly, net=net)

    def scan(self, ts, asset, books, rows, tradable):
        """Compare every pair of exchanges for one asset; returns the best signal or None."""
        c, best = self.cfg, None
        ok = {v: q for v, q in books.items() if not self.frozen(v, asset, q)}
        names = [v for v in VENUES if v in ok]
        for i, a in enumerate(names):
            for b in names[i + 1:]:
                bad = self.usable(ok[a], ok[b])
                if not tradable:
                    bad = bad or "SESSION"
                if bad:
                    self.why[(asset, a, b)] = bad
                    continue
                gap = (ok[b]["mid"] / ok[a]["mid"] - 1) * 1e4
                n = self.normal(ts, (asset, a, b))
                self.record(ts, asset, a, b, gap)
                if n is None:
                    self.why[(asset, a, b)] = "LEARNING"
                    continue
                self.why[(asset, a, b)] = "OK"
                dev = gap - n[0]
                if not c["sigmas"] * n[1] <= abs(dev) <= c["max_dev_bps"]:
                    continue
                lo, hi, base = (a, b, n[0]) if dev > 0 else (b, a, ((1 / (1 + n[0] / 1e4)) - 1) * 1e4)
                e = self.edge(ok[lo], ok[hi], rows[lo]["fee"], rows[hi]["fee"], base)
                if e and e["net"] >= c["min_net_bps"] and (best is None or e["net"] > best["edge"]["net"]):
                    best = dict(asset=asset, long=lo, short=hi, base=base, dev=abs(dev), edge=e)
        return best

    def blocked(self, sig):
        margin = self.cfg["leg_usd"] / self.cfg["leverage"]
        used = {v: 0.0 for v in VENUES}
        for p in self.s["pos"]:
            used[p["long"]] += p["margin"]
            used[p["short"]] += p["margin"]
        if self.s["halted"]:
            return "HALTED"
        if len(self.s["pos"]) >= self.cfg["max_positions"]:
            return "POSITION_LIMIT"
        if any(p["asset"] == sig["asset"] for p in self.s["pos"]):
            return "ASSET_OPEN"
        if any(self.s["cash"][v] - used[v] < margin * 1.02 for v in (sig["long"], sig["short"])):
            return "NO_MARGIN"
        return None

    def open(self, ts, sig, qa, qb, rows):
        """Fill on a SECOND, later pair of books; the whole test is repeated on them."""
        c, k = self.cfg, self.cfg["slip_bps"] / 1e4
        ra, rb = rows[sig["long"]], rows[sig["short"]]
        bad = self.usable(qa, qb)
        e = None if bad else self.edge(qa, qb, ra["fee"], rb["fee"], sig["base"])
        if not e or e["net"] < c["min_net_bps"]:
            self.event(ts, "ENTRY_GONE", asset=sig["asset"], long=sig["long"], short=sig["short"])
            return False
        pa, pb, step = qa["buy"] * (1 + k), qb["sell"] * (1 - k), max(ra["step"], rb["step"])
        qty = int(c["leg_usd"] / pa / step + 1e-9) * step
        if qty <= 0 or qty < max(ra["minimum"], rb["minimum"]) or qty * pa < 0.8 * c["leg_usd"] \
                or any(r["lev"] and r["lev"] < c["leverage"] for r in (ra, rb)):
            self.event(ts, "SIZE_IMPOSSIBLE", asset=sig["asset"], long=sig["long"], short=sig["short"])
            return False
        fee = qty * (pa * ra["fee"] + pb * rb["fee"]) / 1e4
        p = dict(asset=sig["asset"], long=sig["long"], short=sig["short"], opened=ts, last=ts, qty=qty, pa=pa, pb=pb,
                 fee_a=ra["fee"], fee_b=rb["fee"], fees=fee, base=sig["base"], margin=c["leg_usd"] / c["leverage"],
                 funding_a=0.0, funding_b=0.0, rate_a=qa["funding"], rate_b=qb["funding"], edge=e, flags=[])
        self.s["pos"].append(p)
        self.event(ts, "OPEN", asset=p["asset"], long=p["long"], short=p["short"], qty=qty, buy=pa, sell=pb, edge=e)
        return True

    def accrue(self, ts, p, qa=None, qb=None):
        """Hourly funding from the last estimate seen BEFORE the hour. Longer blanks are flagged."""
        hours = int(ts // HOUR) - int(p["last"] // HOUR)
        if hours > 0:
            if hours > 1:
                p["flags"].append("FUNDING_GAP")
            for leg, sign in (("a", -1), ("b", 1)):
                if p["rate_" + leg] is None:
                    p["flags"].append("FUNDING_UNKNOWN")
                else:
                    p["funding_" + leg] += sign * p["rate_" + leg] * hours * p["qty"] * p["p" + leg]
        p["last"] = ts
        if qa and qb:
            p["rate_a"], p["rate_b"] = qa["funding"], qb["funding"]

    def value(self, p, qa, qb):
        """(long leg, short leg) result in USD if closed now, all fees and booked funding included."""
        k = self.cfg["slip_bps"] / 1e4
        xa, xb = qa["sell"] * (1 - k), qb["buy"] * (1 + k)
        a = (xa - p["pa"]) * p["qty"] - (p["pa"] + xa) * p["qty"] * p["fee_a"] / 1e4 + p["funding_a"]
        b = (p["pb"] - xb) * p["qty"] - (p["pb"] + xb) * p["qty"] * p["fee_b"] / 1e4 + p["funding_b"]
        return a, b

    def exit_reason(self, ts, p, qa, qb):
        c, legs = self.cfg, self.value(p, qa, qb)
        notional = p["qty"] * p["pa"]
        if any(x <= -(p["margin"] - c["maintenance"] * notional) for x in legs):
            return "LIQUIDATED"
        net = sum(legs)
        if net <= -c["stop_bps"] / 1e4 * notional:
            return "STOP"
        if ts - p["opened"] >= c["max_hold_h"] * HOUR:
            return "MAX_HOLD"
        paid = -(p["funding_a"] + p["funding_b"])
        if paid > p["edge"]["net"] / 1e4 * notional:
            return "FUNDING"  # holding on has already eaten the expected profit
        left = (qb["mid"] / qa["mid"] - 1) * 1e4 - p["base"]
        if left <= c["converged_bps"] and net > 0:
            return "CONVERGED"
        return None

    def close(self, ts, p, qa, qb, reason):
        a, b = self.value(p, qa, qb)
        if reason == "LIQUIDATED":  # the dead leg loses its whole margin
            limit = p["margin"] - self.cfg["maintenance"] * p["qty"] * p["pa"]
            a, b = (min(a, -p["margin"]) if a <= -limit else a), (min(b, -p["margin"]) if b <= -limit else b)
        fees = p["qty"] * (p["fee_a"] * (p["pa"] + qa["sell"]) + p["fee_b"] * (p["pb"] + qb["buy"])) / 1e4
        spread = ((qa["buy"] - qa["sell"]) + (qb["buy"] - qb["sell"])) * p["qty"]
        slip = 4 * self.cfg["slip_bps"] / 1e4 * p["qty"] * p["pa"]
        self.s["pos"].remove(p)
        self.s["cash"][p["long"]] += a
        self.s["cash"][p["short"]] += b
        self.s["closed"].append(dict(asset=p["asset"], long=p["long"], short=p["short"], opened=p["opened"], closed=ts,
                                     net=a + b, fees=fees, cost=fees + spread + slip, funding=p["funding_a"] + p["funding_b"],
                                     expected=p["edge"]["net"], reason=reason, flags=sorted(set(p["flags"]))))
        self.event(ts, "CLOSE", asset=p["asset"], net=a + b, reason=reason)
        if self.total() <= self.cfg["venue_balance"] * len(VENUES) * (1 - self.cfg["halt_loss"]):
            self.s["halted"] = True
            self.event(ts, "HALTED", total=self.total())


# ---- storage ----
SCHEMA = """
create table if not exists obs(ts real, asset text, venue text, mid real, sell real, buy real, idx real, funding real, at real, tradable integer);
create index if not exists obs_ts on obs(ts);
create table if not exists events(id integer primary key, ts real, kind text, data text);
create table if not exists kv(k text primary key, v text);
"""


class Store:
    def __init__(self, path):
        if path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self.db = sqlite3.connect(path, timeout=20)
        self.db.executescript(SCHEMA)

    def get(self, k):
        r = self.db.execute("select v from kv where k=?", (k,)).fetchone()
        return json.loads(r[0]) if r else None

    def desk(self, cfg=None):
        want, saved = {**CONFIG, **(cfg or {})}, self.get("config")
        if saved and saved != want:
            raise SystemExit("Ayarlar bu kayittaki donemle farkli. Yeni donem icin --db ile yeni dosya ver.")
        d = Desk(cfg, self.get("state"))
        last = self.db.execute("select max(ts) from obs").fetchone()[0] or 0
        rnd, now = {}, None

        def flush():
            for asset, q in rnd.items():
                names = [v for v in VENUES if v in q and not d.frozen(v, asset, q[v])]
                for i, a in enumerate(names):
                    for b in names[i + 1:]:
                        if not d.usable(q[a], q[b]):
                            d.record(now, asset, a, b, (q[b]["mid"] / q[a]["mid"] - 1) * 1e4)
        for ts, asset, v, mid, sell, buy, idx, at in self.db.execute(
                "select ts,asset,venue,mid,sell,buy,idx,at from obs where ts>=? and tradable=1 order by ts",
                (last - want["window_h"] * HOUR,)):
            if ts != now:
                flush()
                rnd, now = {}, ts
            rnd.setdefault(asset, {})[v] = dict(mid=mid, sell=sell, buy=buy, index=idx, at=at)
        flush()
        return d

    def save(self, ts, desk, obs, health):
        with self.db:
            self.db.executemany("insert into obs values(?,?,?,?,?,?,?,?,?,?)", obs)
            self.db.executemany("insert into events(ts,kind,data) values(?,?,?)",
                                [(e["ts"], e["kind"], json.dumps(e)) for e in desk.events])
            why = ["|".join(k) + "|" + v for k, v in desk.why.items()]
            for k, v in (("state", desk.s), ("config", desk.cfg), ("heartbeat", dict(ts=ts, pid=os.getpid())),
                         ("health", health), ("why", why)):
                self.db.execute("insert or replace into kv values(?,?)", (k, json.dumps(v)))
        out, desk.events = desk.events, []
        return out


# ---- one round ----
class Reader:
    def __init__(self, get=call, clock=time.time):
        self.get, self.clock = get, clock
        self.pool = {v: cf.ThreadPoolExecutor(4) for v in VENUES}

    def lists(self):
        jobs = {v: self.pool[v].submit(LISTS[v], self.get) for v in VENUES}
        out, bad = {}, {}
        for v, j in jobs.items():
            try:
                out[v] = j.result()
            except Exception as ex:  # one exchange down must not stop the others
                bad[v] = type(ex).__name__
        return out, bad

    def books(self, want, lists, usd):
        """want: [(venue, asset)] -> ({asset: {venue: book}}, {venue: failures})"""
        jobs = [(v, a, self.pool[v].submit(book, v, lists[v][a], usd, self.get, self.clock)) for v, a in want]
        out, bad = {}, {}
        for v, a, j in jobs:
            try:
                out.setdefault(a, {})[v] = j.result()
            except Exception as ex:
                bad.setdefault(v, {}).setdefault(str(ex) if isinstance(ex, BadData) else type(ex).__name__, []).append(a)
        return out, bad


def is_crypto(asset, lists):
    known = [r[asset]["crypto"] for r in lists.values() if asset in r and r[asset]["crypto"] is not None]
    return bool(known) and all(known)


def step(store, desk, reader):
    c, clock = desk.cfg, reader.clock
    lists, down = reader.lists()
    ts = clock()
    s = desk.s
    s["started"] = s["started"] or ts
    if len(lists) >= 4 and (not s["universe"] or ts - s["universe_at"] > 24 * HOUR):
        s["universe"], s["universe_at"] = choose(lists, c["universe"]), ts
    assets = list(dict.fromkeys([p["asset"] for p in s["pos"]] + s["universe"]))
    books, bad = reader.books([(v, a) for a in assets for v in VENUES if a in lists.get(v, {})], lists, c["leg_usd"])
    ts = clock()
    signals, obs = [], []
    for a in assets:
        hours = lists.get("QFEX", {}).get(a, {}).get("hours")
        tradable = is_crypto(a, lists) or session_open(hours, ts)
        q = books.get(a, {})
        obs += [(ts, a, v, x["mid"], x["sell"], x["buy"], x["index"], x["funding"], x["at"], int(tradable)) for v, x in q.items()]
        sig = desk.scan(ts, a, q, {v: r[a] for v, r in lists.items() if a in r}, tradable)
        if sig:
            signals.append(sig)
    for p in list(s["pos"]):
        q = books.get(p["asset"], {})
        qa, qb = q.get(p["long"]), q.get(p["short"])
        desk.accrue(ts, p, qa, qb)
        if qa and qb and abs(qa["at"] - qb["at"]) <= c["max_skew_s"]:
            reason = desk.exit_reason(ts, p, qa, qb)
            if reason:  # close on a second, later pair of books
                again, _ = reader.books([(p["long"], p["asset"]), (p["short"], p["asset"])], lists, c["leg_usd"])
                again = again.get(p["asset"], {})
                if len(again) == 2:
                    desk.close(clock(), p, again[p["long"]], again[p["short"]], reason)
    for sig in sorted(signals, key=lambda x: -x["edge"]["net"]):
        stop = desk.blocked(sig)
        if stop:
            desk.event(ts, "SKIPPED", reason=stop, **{k: sig[k] for k in ("asset", "long", "short")})
            continue
        again, _ = reader.books([(sig["long"], sig["asset"]), (sig["short"], sig["asset"])], lists, c["leg_usd"])
        again = again.get(sig["asset"], {})
        if len(again) == 2:
            desk.open(clock(), sig, again[sig["long"]], again[sig["short"]],
                      {v: r[sig["asset"]] for v, r in lists.items() if sig["asset"] in r})
    count = {v: sum(v in q for q in books.values()) for v in VENUES}
    health = dict(down=down, books=count, failed={v: {k: len(x) for k, x in b.items()} for v, b in bad.items()})
    return health, store.save(ts, desk, obs, health)


# ---- report ----
def report(store):
    st = store.get("state")
    if not st:
        return "Henuz kayit yok."
    now, health, why = time.time(), store.get("health"), [w.split("|") for w in store.get("why") or []]
    ts = [r[0] for r in store.db.execute("select distinct ts from obs order by ts")]
    done, cash = st["closed"], sum(st["cash"].values())
    days = (ts[-1] - ts[0]) / 86400 if ts else 0.0
    down = sum(b - a for a, b in zip(ts, ts[1:]) if b - a > 600)
    net, cost = sum(t["net"] for t in done), sum(t["cost"] for t in done)
    best = sum(sorted((t["net"] for t in done), reverse=True)[:3])
    out = ["PAPER - simule sonuc. Fiyatlar gercek, islemler sahte; gercek emir yok.",
           "Son kayit %.0f dk once | sanal bakiye %.2f $ | kapanan islem %d%s" % (
               (now - ts[-1]) / 60 if ts else 0, cash, len(done), " | DURDURULDU (zarar siniri)" if st["halted"] else ""),
           "Okunan defter: " + ", ".join("%s %d" % x for x in health["books"].items())]
    if health["down"]:
        out.append("Okunamayan borsa: " + ", ".join("%s (%s)" % x for x in health["down"].items()))
    label = dict(OK="hazir", LEARNING="normal farki ogreniyor", INDEX_MISMATCH="endeks uyusmuyor, elendi",
                 SESSION="borsa seansi kapali", UNSYNCED="okumalar es zamanli degil", NO_INDEX="endeks yok")
    out.append("Ciftler: " + ", ".join("%s %d" % (label.get(k, k), n) for k, n in sorted(
        {k: sum(w[3] == k for w in why) for k in {w[3] for w in why}}.items(), key=lambda x: -x[1])))
    for p in st["pos"]:
        out.append("Acik: %s | al %s / sat %s | %.1f saat | tahmini fonlama %+.2f $" % (
            p["asset"], p["long"], p["short"], (ts[-1] - p["opened"]) / HOUR, p["funding_a"] + p["funding_b"]))
    if done:
        out += ["", "Son islemler (net $ | komisyon | fonlama | neden):"]
        out += ["  %-8s %s>%s  %+.2f | %.2f | %+.2f | %s" % (
            t["asset"], t["long"], t["short"], t["net"], t["fees"], t["funding"], t["reason"]) for t in done[-10:]]
    checks = [
        ("en az 30 gun", days >= 30, "%.1f gun" % days),
        ("en az 40 kapanmis islem", len(done) >= 40, str(len(done))),
        ("net pozitif", net > 0, "%.2f $" % net),
        ("maliyet 2 katiyken de pozitif", net - cost > 0, "%.2f $" % (net - cost)),
        ("en iyi 3 islem netin yarisindan az", net > 0 and best < net / 2, "%.2f $" % best),
        ("tasfiye yok", bool(done) and all(t["reason"] != "LIQUIDATED" for t in done), ""),
        ("fonlama boslugu yok", bool(done) and not any(t["flags"] for t in done), ""),
        ("kesinti en cok %5", days > 0 and down <= 0.05 * (ts[-1] - ts[0]), "%.1f saat" % (down / HOUR)),
        ("RISEx ucreti resmi kaynaktan dogrulandi", False, "elle"),
    ]
    out += ["", "Gercek para icin degerlendirme sartlari:"]
    out += ["  [%s] %s%s" % ("x" if ok else " ", n, " (%s)" % v if v else "") for n, ok, v in checks]
    return "\n".join(out)


def run(store, minutes=None):
    beat = store.get("heartbeat")
    if beat and beat["pid"] != os.getpid() and time.time() - beat["ts"] < 90:
        raise SystemExit("Bu dosyada calisan bir kayit var (ya da az once kapandi). 2 dakika sonra tekrar dene.")
    desk, reader = store.desk(), Reader()
    end = None if minutes is None else time.time() + minutes * 60
    while True:
        t0 = time.time()
        health, events = step(store, desk, reader)
        print("%s defter: %s | hazir cift %d | acik %d | bakiye %.2f $%s" % (
            time.strftime("%H:%M:%S"), " ".join("%s %d" % x for x in health["books"].items()),
            sum(v == "OK" for v in desk.why.values()), len(desk.s["pos"]), desk.total(),
            " | okunamadi: " + ", ".join(health["down"]) if health["down"] else ""), flush=True)
        for e in events:
            print("  PAPER", json.dumps(e), flush=True)
        if end is not None and time.time() + desk.cfg["poll_s"] > end:
            return
        time.sleep(max(5, desk.cfg["poll_s"] - (time.time() - t0)))


def main(argv=None):
    a = argparse.ArgumentParser(description="5 borsa fiyat farki - PAPER")
    a.add_argument("command", choices=("run", "once", "status"))
    a.add_argument("--db", default=DEFAULT_DB)
    a.add_argument("--minutes", type=float)
    o = a.parse_args(argv)
    if o.command == "status" and not os.path.exists(o.db):
        print("Henuz kayit yok.")
        return
    store = Store(o.db)
    if o.command == "status":
        print(report(store))
    else:
        run(store, 0 if o.command == "once" else o.minutes)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
