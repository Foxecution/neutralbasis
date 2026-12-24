"""Cross-exchange FUNDING + PRICE-GAP desk. PAPER ONLY.

RISEx, Lighter, QFEX, Hyperliquid, TxFlow, Variational, Extended. Reads public market data
and simulates everything else: no account, no key, no order. Always long one exchange and
short another, same quantity. Two reasons to open, one shared wallet:

  GAP      the gap between two books left that pair's OWN recorded normal level. Funding is
           counted only when it costs money.
  FUNDING  the short side is paid more than the long side pays. Counted with the lower of
           today's rate and the 24 h median, for 72 h; costs must be repaid within 36 h.

Both must leave `min_net_bps` after the four taker fees, both spreads and slippage.

Known limits, on purpose visible in the report:
  - books are read about once a minute; shorter gaps are not seen;
  - Variational publishes INDICATIVE quotes in one-minute batches, each 4-63 s old. They are
    compared only with a book of the other exchange read within 15 s of the quote, and a
    paper fill waits for a quote made after the signal;
  - both legs are assumed to fill; real legs can fail;
  - funding is booked at each exchange's own interval from the last published ESTIMATE;
  - the RISEx taker fee is third-party information (no public official table was readable).

Usage: python cross_gap.py run [--minutes N] | once | status   [--db PATH]
"""
import argparse
import concurrent.futures as cf
import datetime as dt
import json
import os
import re
import signal
import sqlite3
import statistics
import sys
import time
import urllib.error
import urllib.request

DEFAULT_DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data-gap", "cross_gap.sqlite3")
HOUR = 3600
VENUES = ("RISEx", "Lighter", "QFEX", "Hyperliquid", "TxFlow", "Variational", "Extended")
API = {
    "RISEx": "https://api.rise.trade/v1/",
    "Lighter": "https://mainnet.zklighter.elliot.ai/api/v1/",
    "QFEX": "https://api.qfex.com/",
    "Hyperliquid": "https://api.hyperliquid.xyz/info",
    "TxFlow": "https://rpc.txflow.com/info",
    "Variational": "https://omni-client-api.prod.ap-northeast-1.variational.io/metadata/v2/stats",
    "Extended": "https://api.starknet.extended.exchange/api/v1/info/markets",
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
    "Variational": 0.0,   # docs.variational.io: no trading fee, the cost is inside the quote
    "Extended": 3.5,      # docs.extended.exchange, tier 1: crypto
    "Extended_RWA": 1.5,  # same page: stocks, indices, commodities, currencies
}
# Same underlying, different ticker. The live index comparison still has to confirm every pair.
ALIAS = {
    "GOLD": "XAU", "SILVER": "XAG", "BRENTOIL": "BZ", "BRENT": "BZ", "WTI": "CL", "SP500": "US500",
    "XYZ100": "US100", "SKHX": "SKHYNIX", "SKHYNIXUSD": "SKHYNIX", "SMSN": "SAMSUNG", "SAMSUNGUSD": "SAMSUNG",
    "HYUNDAIUSD": "HYUNDAI", "XCU": "COPPER", "NG": "NATGAS", "PLATINUM": "XPT", "PALLADIUM": "XPD",
    "XBR": "BZ", "XNG": "NATGAS", "SPX500m": "US500", "TECH100m": "US100",
}
# Variational publishes no index and no contract month in this answer, so futures-based markets
# cannot be confirmed as the same instrument there.
CURVE = {"CL", "BZ", "NATGAS", "COPPER"}
CONFIG = dict(
    balance=1000.0, leg_usd=200.0, leverage=2.0, maintenance=0.05, slip_bps=0.5,
    min_net_bps=10.0, sigmas=3.0, max_dev_bps=500.0, max_index_bps=25.0, max_mark_bps=200.0,
    window_h=72, min_span_h=6, min_obs=120, sample_s=150, base_every_s=300,
    converged_bps=2.0, stop_bps=40.0, max_hold_h=24, halt_loss=0.05,
    fund_hold_h=72, fund_repay_h=36, fund_window_h=24, fund_min_h=12, fund_share=0.8,
    fund_max_hold_h=168, fund_stop_bps=80.0, fund_weak_h=2, fund_positions=2,
    max_positions=3, universe=50, by_funding=15, min_volume=250000.0, lighter_cap=45,
    max_skew_s=15, wait_s=240, frozen_s=900, poll_s=60,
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
    m = re.match(r"(1000000|1000)([A-Z].*)$", s)
    if m:
        s, k = m.group(2), int(m.group(1))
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
    for last in (False, True):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, body, h), timeout=timeout) as r:
                return json.loads(r.read(20_000_000))
        except urllib.error.HTTPError as ex:  # one polite retry when the server is busy
            if last or ex.code not in (429, 500, 502, 503, 504):
                raise
            time.sleep(1.5)


# ---- listings: {asset: row}; prices and sizes are per ONE unit of the asset ----
def row(market, k, index, funding_h, step, fee, volume, crypto, minimum=0.0, max_leverage=None, every=1.0):
    if not index or index <= 0 or step is None:
        raise BadData("index or step")
    return dict(market=market, k=k, index=index / k, funding=funding_h, step=step * k, fee=fee,
                volume=volume, crypto=crypto, minimum=(minimum or 0.0) * k, lev=max_leverage, every=every)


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
                       num(c["min_order_size"]), num(c["max_leverage"]), hours)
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
                    num(q["target_volume"]), False, num(f["min_quantity"]), num(f["default_max_leverage"]),
                    q["funding_interval_minutes"] / 60)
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
                        volume=None, crypto=None, minimum=step * k, lev=num(d["maxLeverage"]), every=1.0)
        put(out, d["baseCurrency"], make)
    return clean(out)


def list_variational(get=call):
    """The listing already carries the quotes. `index` is the exchange's own mark (no index is
    published). The order size step is not published here: UNKNOWN, see /v1/instruments."""
    out = {}
    for q in get(API["Variational"])["listings"]:
        if not q["ticker"].endswith("-PERP") or ticker(q["ticker"][:-5])[0] in CURVE:
            continue

        def make(k, q=q):
            f, x = q["funding"], q["quotes"]
            hours = f["interval_seconds"] / HOUR
            rate = num((f.get("next") or {}).get("interval_rate"))
            r = row(q["ticker"], k, num(q["mark_price"]), None if rate is None else rate / hours, 1e-9,
                    FEES["Variational"], num(q["volume_24h"]), None, every=hours)
            at = dt.datetime.fromisoformat(x["updated_at"][:19] + "+00:00").timestamp()
            r["quote"] = (at, x)
            return r
        put(out, q["ticker"][:-5], make)
    return clean(out)


def list_extended(get=call):
    """Order-book markets only: on RFQ markets the visible book is indicative."""
    out = {}
    for q in get(API["Extended"])["data"]:
        def make(k, q=q):
            if q["status"] != "ACTIVE" or q["type"] != "PERPETUAL" or q["isRfq"]:
                return None
            s, c = q["marketStats"], q["tradingConfig"]
            crypto = q["category"] == "Crypto"
            return row(q["name"], k, num(s["indexPrice"]), num(s["fundingRate"]), num(c["minOrderSizeChange"]),
                       FEES["Extended" if crypto else "Extended_RWA"], num(s["dailyVolume"]), crypto,
                       num(c["minOrderSize"]), num(c["maxLeverage"]))
        put(out, q["assetName"].removesuffix("_24_5"), make)
    return clean(out)


LISTS = {"Variational": list_variational, "Extended": list_extended, "RISEx": list_risex, "Lighter": list_lighter, "QFEX": list_qfex,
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
    if venue == "Variational":
        at, x = r["quote"]
        side = x["size_1k" if usd <= 1000 else "size_100k"]
        bid, ask = num(side["bid"]), num(side["ask"])
        if not bid or not ask or bid >= ask:
            raise BadData("empty or crossed quote")
        if clock() - at > 150:
            raise BadData("old quote")
        k = r["k"]
        return dict(at=at, sell=bid / k, buy=ask / k, mid=(bid + ask) / 2 / k, index=r["index"],
                    funding=r["funding"], every=r["every"])
    if venue == "RISEx":
        d = get(API["RISEx"] + "orderbook?market_id=%s&limit=50" % m)["data"]
        bids, asks, at = [[(num(x["price"]), num(x["quantity"])) for x in d[s]] for s in ("bids", "asks")] + [None]
    elif venue == "Lighter":
        d = get(API["Lighter"] + "orderBookOrders?market_id=%s&limit=50" % m)
        bids, asks, at = [[(num(x["price"]), num(x["remaining_base_amount"])) for x in d[s]] for s in ("bids", "asks")] + [None]
    elif venue == "Extended":
        d = get(API["Extended"] + "/%s/orderbook" % m)["data"]
        bids, asks, at = [[(num(x["price"]), num(x["qty"])) for x in d[s]] for s in ("bid", "ask")] + [None]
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
            extra = dict(index=num(c["oraclePx"]) / r["k"], funding=num(c["funding"]) / 100 / hours,  # percent
                         every=hours)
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
                index=r["index"], funding=r["funding"], every=r["every"]) | extra


def choose(lists, size, by_funding=0, min_volume=0.0, lighter_cap=10 ** 9):
    """Mostly the assets with the most trading on their SECOND most active exchange, plus the
    widest funding differences among those with some real volume."""
    found = []
    for a in sorted({a for v in lists.values() for a in v}):
        rows = [v[a] for v in lists.values() if a in v]
        idx = [r["index"] for r in rows if r["index"]]
        if idx:  # a same-named but different product must not hide the real ones
            centre = max(idx, key=lambda x: sum(abs(y / x - 1) < 0.02 for y in idx))
            rows = [r for r in rows if not r["index"] or abs(r["index"] / centre - 1) < 0.02]
        if len(rows) < 2:
            continue
        vol = sorted((r["volume"] or 0.0 for r in rows), reverse=True)
        rates = [r["funding"] for r in rows if r["funding"] is not None and (r["volume"] or 0) >= min_volume]
        found.append((a, vol[1], vol[0], max(rates) - min(rates) if len(rates) > 1 else 0.0))
    liquid = [x[0] for x in sorted(found, key=lambda x: (-x[1], -x[2], x[0]))]
    funded = [x[0] for x in sorted(found, key=lambda x: -x[3]) if x[3] > 0]
    out, lighter = [], 0
    for group, limit in ((liquid, size - by_funding), (funded, size), (liquid, size)):
        for a in group:
            if len(out) >= limit:
                break
            on = a in lists.get("Lighter", {})
            if a not in out and (not on or lighter < lighter_cap):
                out.append(a)
                lighter += on
    return out


# ---- engine ----
class Desk:
    """Pure engine; state is JSON, so a restart resumes."""

    def __init__(self, cfg=None, state=None):
        self.cfg = {**CONFIG, **(cfg or {})}
        self.s = state or dict(pos=[], pending=[], closed=[], halted=False, started=None, universe=[],
                               universe_at=0, cash={v: self.cfg["balance"] / len(VENUES) for v in VENUES})
        self.hist, self.base, self.seen, self.events, self.why = {}, {}, {}, [], {}
        self.past, self.used, self.rates, self.radar, self.skipped = {}, {}, {}, {}, {}

    def event(self, ts, kind, **kw):
        self.events.append(dict(ts=ts, kind=kind, **kw))

    def total(self):
        return sum(self.s["cash"].values())

    def record(self, ts, asset, a, b, gap):
        h = self.hist.setdefault((asset, a, b), [])
        if not h or ts - h[-1][0] >= self.cfg["sample_s"]:
            h.append((ts, gap))

    def learn_rates(self, ts, asset, books):
        """One published rate per exchange and hour: the last one seen in that hour."""
        hour = int(ts // HOUR)
        for v, q in books.items():
            if q["funding"] is not None:
                h = self.rates.setdefault((asset, v), {})
                h[hour] = q["funding"]
                for old in [x for x in h if x < hour - self.cfg["fund_window_h"]]:
                    del h[old]

    def funding_view(self, ts, asset, lo, hi, cur):
        """Funding per hour (bps) that may be counted for long lo / short hi, or None."""
        c, a, b = self.cfg, self.rates.get((asset, lo), {}), self.rates.get((asset, hi), {})
        d = [(b[h] - a[h]) * 1e4 for h in a if h in b and h > ts // HOUR - c["fund_window_h"]]
        if cur is None or cur <= 0 or len(d) < c["fund_min_h"] or sum(x > 0 for x in d) < c["fund_share"] * len(d):
            return None
        rate = min(cur, statistics.median(d))
        return rate if rate > 0 else None

    def pairs(self, asset, books):
        """(a, b, book a, book b, problem). A Variational quote is matched with the other
        exchange's book read nearest to the moment of that quote, and used once per pair."""
        for v, q in books.items():
            h = self.past.setdefault((asset, v), [])
            if not h or h[-1]["at"] != q["at"]:
                h.append(q)
                del h[:-3]
        ok = {v: q for v, q in books.items() if not self.frozen(v, asset, q)}
        names = [v for v in VENUES if v in ok]
        for i, a in enumerate(names):
            for b in names[i + 1:]:
                qa, qb = ok[a], ok[b]
                if "Variational" in (a, b):
                    at = ok["Variational"]["at"]
                    if a == "Variational":
                        qb = min(self.past[(asset, b)], key=lambda x: abs(x["at"] - at))
                    else:
                        qa = min(self.past[(asset, a)], key=lambda x: abs(x["at"] - at))
                    if self.used.get((asset, a, b)) == at:
                        yield a, b, qa, qb, "WAITING"
                        continue
                bad = self.usable(qa, qb, "Variational" in (a, b))
                if not bad and "Variational" in (a, b):
                    self.used[(asset, a, b)] = at
                yield a, b, qa, qb, bad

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

    def usable(self, qa, qb, mark=False):
        """Why this pair of books may not be compared, or None."""
        c = self.cfg
        if abs(qa["at"] - qb["at"]) > c["max_skew_s"]:
            return "UNSYNCED"
        if not qa["index"] or not qb["index"]:
            return "NO_INDEX"
        if abs(qa["index"] / qb["index"] - 1) * 1e4 > c["max_mark_bps" if mark else "max_index_bps"]:
            return "INDEX_MISMATCH"  # another instrument, contract month, unit or a broken feed
        return None

    def frozen(self, venue, asset, q):
        key, now = (venue, asset), (q["sell"], q["buy"])
        last = self.seen.get(key)
        if not last or last[0] != now:
            self.seen[key] = (now, q["at"])
            return False
        return q["at"] - last[1] > self.cfg["frozen_s"]

    def edge(self, qa, qb, fee_a, fee_b, base, income=None):
        """Long a / short b, every part in bps of one leg; None if funding is unknown.
        `income`: bps per hour that the FUNDING reason may count. Without it only a cost counts."""
        c = self.cfg
        if qa["funding"] is None or qb["funding"] is None:
            return None
        gross = (qb["sell"] / qa["buy"] - 1) * 1e4 - base
        exit_half = ((qa["mid"] - qa["sell"]) / qa["mid"] + (qb["buy"] - qb["mid"]) / qb["mid"]) * 1e4
        fees, slip = 2 * (fee_a + fee_b), 4 * c["slip_bps"]
        hourly = (qb["funding"] - qa["funding"]) * 1e4  # short receives b, long pays a
        fund = min(0.0, hourly * c["max_hold_h"]) if income is None else income * c["fund_hold_h"]
        out = dict(gross=gross, exit=exit_half, fees=fees, slip=slip, funding=fund, funding_hourly=hourly,
                   net=gross - exit_half - fees - slip + fund)
        if income:
            out["repay_h"] = max(0.0, (exit_half + fees + slip - gross) / income)
        return out

    def scan(self, ts, asset, books, rows, tradable):
        """Compare every pair of exchanges for one asset; returns the best signal or None."""
        c, best = self.cfg, None
        self.learn_rates(ts, asset, books)
        self.matched = {}
        for a, b, qa, qb, bad in self.pairs(asset, books):
            if bad != "WAITING":
                self.matched[(a, b)] = None if bad else (qa, qb)
            if not bad and not tradable:
                bad = "SESSION"
            if bad:
                if bad != "WAITING":
                    self.why[(asset, a, b)] = bad
                continue
            self.watch(asset, a, b, qa, qb, rows)
            gap = (qb["mid"] / qa["mid"] - 1) * 1e4
            n = self.normal(ts, (asset, a, b))
            self.record(ts, asset, a, b, gap)
            if n is None:
                self.why[(asset, a, b)] = "LEARNING"
                continue
            self.why[(asset, a, b)] = "OK"
            dev, back = gap - n[0], ((1 / (1 + n[0] / 1e4)) - 1) * 1e4
            if abs(dev) > c["max_dev_bps"]:
                continue
            for lo, hi, ql, qh, base, sign in ((a, b, qa, qb, n[0], 1), (b, a, qb, qa, back, -1)):
                found = []
                if sign * dev > 0 and abs(dev) >= c["sigmas"] * n[1]:
                    found.append(("GAP", self.edge(ql, qh, rows[lo]["fee"], rows[hi]["fee"], base)))
                e = self.edge(ql, qh, rows[lo]["fee"], rows[hi]["fee"], base)
                rate = e and self.funding_view(ts, asset, lo, hi, e["funding_hourly"])
                if rate:
                    e = self.edge(ql, qh, rows[lo]["fee"], rows[hi]["fee"], base, rate)
                    if e["repay_h"] <= c["fund_repay_h"]:
                        found.append(("FUNDING", e))
                for why, e in found:
                    if e and e["net"] >= c["min_net_bps"] and (best is None or e["net"] > best["edge"]["net"]):
                        best = dict(asset=asset, why=why, long=lo, short=hi, base=base, dev=sign * dev, edge=e,
                                    rate=rate if why == "FUNDING" else None, at=ts)
        return best

    def watch(self, asset, a, b, qa, qb, rows):
        """Report only: how long today's funding difference needs to repay a full round trip."""
        if qa["funding"] is None or qb["funding"] is None:
            return
        lo, hi, ql, qh = (a, b, qa, qb) if qb["funding"] >= qa["funding"] else (b, a, qb, qa)
        hourly = (qh["funding"] - ql["funding"]) * 1e4
        cost = ((ql["buy"] - ql["sell"]) / ql["mid"] + (qh["buy"] - qh["sell"]) / qh["mid"]) * 1e4 \
            + 2 * (rows[a]["fee"] + rows[b]["fee"]) + 4 * self.cfg["slip_bps"]
        self.radar["%s|%s|%s" % (asset, a, b)] = [lo, hi, hourly, cost]

    def blocked(self, sig):
        margin = self.cfg["leg_usd"] / self.cfg["leverage"]
        used = {v: 0.0 for v in VENUES}
        for p in self.s["pos"]:
            used[p["long"]] += p["margin"]
            used[p["short"]] += p["margin"]
        if self.s["halted"]:
            return "HALTED"
        if len(self.s["pos"]) >= self.cfg["max_positions"] or sig["why"] == "FUNDING" and \
                sum(p["why"] == "FUNDING" for p in self.s["pos"]) >= self.cfg["fund_positions"]:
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
        bad = self.usable(qa, qb, "Variational" in (sig["long"], sig["short"]))
        e = None if bad else self.edge(qa, qb, ra["fee"], rb["fee"], sig["base"], sig["rate"])
        if not e or e["net"] < c["min_net_bps"] or e.get("repay_h", 0) > c["fund_repay_h"] \
                or sig["why"] == "FUNDING" and e["funding_hourly"] <= 0:
            self.event(ts, "ENTRY_GONE", asset=sig["asset"], long=sig["long"], short=sig["short"])
            return False
        pa, pb, step = qa["buy"] * (1 + k), qb["sell"] * (1 - k), max(ra["step"], rb["step"])
        qty = int(c["leg_usd"] / pa / step + 1e-9) * step
        if qty <= 0 or qty < max(ra["minimum"], rb["minimum"]) or qty * pa < 0.8 * c["leg_usd"] \
                or any(r["lev"] and r["lev"] < c["leverage"] for r in (ra, rb)):
            self.event(ts, "SIZE_IMPOSSIBLE", asset=sig["asset"], long=sig["long"], short=sig["short"])
            return False
        fee = qty * (pa * ra["fee"] + pb * rb["fee"]) / 1e4
        p = dict(asset=sig["asset"], why=sig["why"], long=sig["long"], short=sig["short"], opened=ts, last=ts, qty=qty, pa=pa, pb=pb,
                 fee_a=ra["fee"], fee_b=rb["fee"], fees=fee, base=sig["base"], margin=c["leg_usd"] / c["leverage"],
                 funding_a=0.0, funding_b=0.0, rate_a=qa["funding"], rate_b=qb["funding"],
                 every_a=qa["every"], every_b=qb["every"], weak=None, exit=None, edge=e, flags=[])
        self.s["pos"].append(p)
        self.event(ts, "OPEN", why=p["why"], asset=p["asset"], long=p["long"], short=p["short"], qty=qty, buy=pa, sell=pb, edge=e)
        return True

    def accrue(self, ts, p, qa=None, qb=None):
        """Funding at each exchange's own interval, from the last estimate seen before it."""
        for leg, sign in (("a", -1), ("b", 1)):
            size = p["every_" + leg] * HOUR
            n = int(ts // size) - int(p["last"] // size)
            if n > 0 and p["rate_" + leg] is None:
                p["flags"].append("FUNDING_UNKNOWN")
            elif n > 0:
                p["funding_" + leg] += sign * p["rate_" + leg] * p["every_" + leg] * n * p["qty"] * p["p" + leg]
                if n > 1 or ts - p["last"] > HOUR:
                    p["flags"].append("FUNDING_GAP")
        p["last"] = ts
        for leg, q in (("a", qa), ("b", qb)):
            if q:
                p["rate_" + leg], p["every_" + leg] = q["funding"], q["every"]
        if p["rate_a"] is not None and p["rate_b"] is not None and p["rate_b"] > p["rate_a"]:
            p["weak"] = None
        elif p["weak"] is None:
            p["weak"] = ts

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
        net, carry = sum(legs), p["why"] == "FUNDING"
        if net <= -c["fund_stop_bps" if carry else "stop_bps"] / 1e4 * notional:
            return "STOP"
        if ts - p["opened"] >= c["fund_max_hold_h" if carry else "max_hold_h"] * HOUR:
            return "MAX_HOLD"
        if carry:
            return "FUNDING_FLIP" if p["weak"] and ts - p["weak"] >= c["fund_weak_h"] * HOUR else None
        paid = -(p["funding_a"] + p["funding_b"])
        if paid > p["edge"]["net"] / 1e4 * notional:
            return "FUNDING_COST"  # holding on has already eaten the expected profit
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
        self.s["closed"].append(dict(asset=p["asset"], why=p["why"], long=p["long"], short=p["short"], opened=p["opened"], closed=ts,
                                     net=a + b, fees=fees, cost=fees + spread + slip, funding=p["funding_a"] + p["funding_b"],
                                     expected=p["edge"]["net"], reason=reason, flags=sorted(set(p["flags"]))))
        self.event(ts, "CLOSE", why=p["why"], asset=p["asset"], net=a + b, reason=reason)
        if self.total() <= self.cfg["balance"] * (1 - self.cfg["halt_loss"]):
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
        """Changed settings start a new money period; the recorded prices stay useful."""
        want, saved, state = {**CONFIG, **(cfg or {})}, self.get("config"), self.get("state")
        if saved and saved != want:
            with self.db:
                self.db.execute("insert or replace into kv values(?,?)",
                                ("period:%d" % ((state or {}).get("started") or 0), json.dumps(dict(config=saved, state=state))))
                self.db.execute("delete from kv where k in ('state','config')")
            print("Ayarlar degismis: yeni sanal donem basladi. Eski sonuc dosyada sakli, fiyat gecmisi kullaniliyor.")
            state = None
        d = Desk(cfg, state)
        last = self.db.execute("select max(ts) from obs").fetchone()[0] or 0
        rnd, now = {}, None

        def flush():
            for asset, q in rnd.items():
                d.learn_rates(now, asset, q)
                for a, b, qa, qb, bad in d.pairs(asset, q):
                    if not bad and asset in live:
                        d.record(now, asset, a, b, (qb["mid"] / qa["mid"] - 1) * 1e4)
        live = set()
        for ts, asset, v, mid, sell, buy, idx, fund, at, ok in self.db.execute(
                "select ts,asset,venue,mid,sell,buy,idx,funding,at,tradable from obs where ts>=? order by ts",
                (last - want["window_h"] * HOUR,)):
            if ts != now:
                flush()
                rnd, now, live = {}, ts, set()
            if ok:
                live.add(asset)
            rnd.setdefault(asset, {})[v] = dict(mid=mid, sell=sell, buy=buy, index=idx, funding=fund, every=1.0, at=at)
        flush()
        return d

    def save(self, ts, desk, obs, health):
        with self.db:
            self.db.executemany("insert into obs values(?,?,?,?,?,?,?,?,?,?)", obs)
            self.db.executemany("insert into events(ts,kind,data) values(?,?,?)",
                                [(e["ts"], e["kind"], json.dumps(e)) for e in desk.events])
            why = ["|".join(k) + "|" + v for k, v in desk.why.items()]
            for k, v in (("state", desk.s), ("config", desk.cfg), ("heartbeat", dict(ts=ts, pid=os.getpid())),
                         ("health", health), ("why", why), ("radar", desk.radar)):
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
        s["universe"], s["universe_at"] = choose(lists, c["universe"], c["by_funding"], c["min_volume"], c["lighter_cap"]), ts
        desk.why, desk.radar = {}, {}
    assets = list(dict.fromkeys([p["asset"] for p in s["pos"] + s["pending"]] + s["universe"]))
    books, bad = reader.books([(v, a) for a in assets for v in VENUES if a in lists.get(v, {})], lists, c["leg_usd"])
    ts = clock()
    signals, obs, matched = [], [], {}
    for a in assets:
        hours = lists.get("QFEX", {}).get(a, {}).get("hours")
        tradable = is_crypto(a, lists) or session_open(hours, ts)
        q = books.get(a, {})
        obs += [(ts, a, v, x["mid"], x["sell"], x["buy"], x["index"], x["funding"], x["at"], int(tradable)) for v, x in q.items()]
        sig = desk.scan(ts, a, q, {v: r[a] for v, r in lists.items() if a in r}, tradable)
        matched[a] = desk.matched
        if sig:
            signals.append(sig)

    def pair(asset, long, short):
        """This round's comparable books of a pair, whichever way round it was compared."""
        m = matched.get(asset, {})
        if m.get((long, short)):
            return m[(long, short)]
        return m[(short, long)][::-1] if m.get((short, long)) else None

    def slow(x):
        return "Variational" in (x["long"], x["short"])

    def again(x):
        """A second, later pair of books (not possible for Variational, which has to wait)."""
        got, _ = reader.books([(x["long"], x["asset"]), (x["short"], x["asset"])], lists, c["leg_usd"])
        got = got.get(x["asset"], {})
        return (got[x["long"]], got[x["short"]]) if len(got) == 2 else None

    def later(q, after):
        """Both prices were made after the decision."""
        return q and min(q[0]["at"], q[1]["at"]) > after

    def rows(asset):
        return {v: r[asset] for v, r in lists.items() if asset in r}

    for p in list(s["pos"]):
        q = books.get(p["asset"], {})
        desk.accrue(ts, p, q.get(p["long"]), q.get(p["short"]))
        now = pair(p["asset"], p["long"], p["short"])
        if p["exit"]:
            if later(now, p["exit"][1]):
                desk.close(ts, p, *now, p["exit"][0])
            continue
        reason = now and desk.exit_reason(ts, p, *now)
        if reason and slow(p):
            p["exit"] = [reason, ts]
        elif reason:
            now = again(p)
            if now:
                desk.close(clock(), p, *now, reason)
    for sig in list(s["pending"]):
        now = pair(sig["asset"], sig["long"], sig["short"])
        if later(now, sig["at"]) or ts - sig["at"] > c["wait_s"]:
            s["pending"].remove(sig)
            if later(now, sig["at"]) and not desk.blocked(sig):
                desk.open(ts, sig, *now, rows(sig["asset"]))
    for sig in sorted(signals, key=lambda x: -x["edge"]["net"]):
        stop = desk.blocked(sig) or (any(x["asset"] == sig["asset"] for x in s["pending"]) and "PENDING")
        if stop:
            key = (sig["why"], sig["asset"], sig["long"], sig["short"])
            if desk.skipped.get(key) != stop:  # once, not every minute
                desk.skipped[key] = stop
                desk.event(ts, "SKIPPED", reason=stop, **{k: sig[k] for k in ("why", "asset", "long", "short")})
        elif slow(sig):
            s["pending"].append(sig)
        else:
            now = again(sig)
            if now:
                desk.open(clock(), sig, *now, rows(sig["asset"]))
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
    ts = [t for t in ts if t >= (st["started"] or 0) - 60] or ts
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
                 SESSION="borsa seansi kapali", UNSYNCED="okumalar ayni ana denk gelmedi", NO_INDEX="endeks yok")
    out.append("Ciftler: " + ", ".join("%s %d" % (label.get(k, k), n) for k, n in sorted(
        {k: sum(w[3] == k for w in why) for k in {w[3] for w in why}}.items(), key=lambda x: -x[1])))
    for why, name in (("GAP", "Fiyat farki"), ("FUNDING", "Fonlama")):
        t = [x for x in done if x["why"] == why]
        out.append("%-12s kapanan %d, karli %d | fiyat %+.2f, fonlama %+.2f, komisyon -%.2f | net %+.2f $" % (
            name, len(t), sum(x["net"] > 0 for x in t), sum(x["net"] - x["funding"] + x["fees"] for x in t),
            sum(x["funding"] for x in t), sum(x["fees"] for x in t), sum(x["net"] for x in t)))
    radar = [(k.split("|"), v) for k, v in (store.get("radar") or {}).items() if v[2] > 0]
    line = "  %-8s al %-11s sat %-11s fark yilda %%%-6.1f masraf %4.1f bp | masrafi cikarma %s"

    def show(x):
        h = x[1][3] / x[1][2]
        return line % (x[0][0], x[1][0], x[1][1], x[1][2] * 87.6, x[1][3], "%.0f saat" % h if h < 1000 else "%.0f gun" % (h / 24))
    radar.sort(key=lambda x: x[1][3] / x[1][2])
    if radar:
        out += ["", "Su an en iyi fonlama farklari (islem icin 36 saat alti ve 12 saatlik kayit gerekir):"]
        out += [show(x) for x in radar[:6]]
        both = [x for x in radar if {x[0][1], x[0][2]} == {"Variational", "Extended"}]
        out += ["Variational-Extended:"] + [show(x) for x in both[:5]] if both else []
        out.append("")
    for p in st["pos"]:
        out.append("Acik [" + p["why"] + "]: %s | al %s / sat %s | %.1f saat | tahmini fonlama %+.2f $" % (
            p["asset"], p["long"], p["short"], (ts[-1] - p["opened"]) / HOUR, p["funding_a"] + p["funding_b"]))
    if done:
        out += ["", "Son islemler (tur | net $ | komisyon | fonlama | neden):"]
        out += ["  %-7s %-8s %s>%s  %+.2f | %.2f | %+.2f | %s" % (
            t["why"], t["asset"], t["long"], t["short"], t["net"], t["fees"], t["funding"], t["reason"]) for t in done[-10:]]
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
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))  # a server stop is a clean stop
    try:
        loop(store, desk, reader, end)
    finally:
        with store.db:
            store.db.execute("delete from kv where k='heartbeat'")


def loop(store, desk, reader, end):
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
    a = argparse.ArgumentParser(description="7 borsa fonlama + fiyat farki - PAPER")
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
