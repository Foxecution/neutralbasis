"""Cross-exchange FUNDING + PRICE-GAP desk. PAPER ONLY.

Extended, Lighter, Variational, RISEx, QFEX. Reads public market data and simulates everything
else: no account, no key, no order. Always long one exchange and short another, same quantity.
Two reasons to open, one shared wallet:

  GAP      the gap between two books left that pair's OWN recorded normal level. Funding is
           counted only when it costs money.
  FUNDING  the short side is paid more than the long side pays. Counted with the lower of
           today's rate and the 24 h median, for 72 h; costs must be repaid within 36 h.

After four taker fees, both spreads and slippage a GAP must leave 5 bps, a FUNDING trade 10 bps.

How it looks at prices:
  - four exchanges push their best bid/ask (gap_streams.py); every pair of every asset listed on at
    least two exchanges is compared every 2 seconds;
  - before a paper fill both full order books are read again and the whole test is repeated on them;
  - Variational publishes INDICATIVE quotes in one-minute batches, each 4-63 s old. A quote is compared
    with the other exchange's price AT THE MOMENT of that quote, and a paper fill waits for the next one.

Known limits:
  - both legs are assumed to fill at the second reading; real legs can fail;
  - Extended's full book is up to a minute old, so only its size cost is used, never its price;
  - funding is booked at each exchange's own interval from the last published ESTIMATE;
  - the RISEx taker fee is third-party information (its official fee answer needs a login).

Usage: python cross_gap.py run [--minutes N] | status   [--db PATH]
"""
import argparse
import concurrent.futures as cf
import datetime as dt
import gzip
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

from gap_streams import AGENT, Stream

DEFAULT_DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data-gap", "cross_gap.sqlite3")
HOUR = 3600
VENUES = ("Extended", "Lighter", "Variational", "RISEx", "QFEX")
API = {
    "RISEx": "https://api.rise.trade/v1/",
    "Lighter": "https://mainnet.zklighter.elliot.ai/api/v1/",
    "QFEX": "https://api.qfex.com/",
    "Variational": "https://omni-client-api.prod.ap-northeast-1.variational.io/metadata/v2/stats",
    "Extended": "https://api.starknet.extended.exchange/api/v1/info/markets",
}
QFEX_VERSION = "?api_version=2026-10-29"  # pinned contract
# Lowest-tier taker fees in bps, read 2026-12-24.
FEES = {
    "RISEx": 3.0,         # NOT VERIFIED: several third-party pages agree; /v1/user/fees needs a login
    "Lighter": 0.0,       # docs.lighter.xyz, Standard account; the live market fee must also be 0
    "QFEX": 5.0,          # docs.qfex.com/qfex/fees, tier 5: commodities and indices
    "QFEX_EQUITY": 10.0,  # same page: single stocks
    "Variational": 0.0,   # docs.variational.io: no trading fee, the cost is inside the quote
    "Extended": 3.5,      # docs.extended.exchange, tier 1: crypto
    "Extended_RWA": 1.5,  # same page: stocks, indices, commodities, currencies
}
# Same underlying, different ticker. The live index comparison still has to confirm every pair.
ALIAS = {
    "GOLD": "XAU", "SILVER": "XAG", "BRENTOIL": "BZ", "BRENT": "BZ", "WTI": "CL", "SP500": "US500",
    "SKHX": "SKHYNIX", "SKHYNIXUSD": "SKHYNIX", "SMSN": "SAMSUNG", "SAMSUNGUSD": "SAMSUNG",
    "HYUNDAIUSD": "HYUNDAI", "XCU": "COPPER", "NG": "NATGAS", "PLATINUM": "XPT", "PALLADIUM": "XPD",
    "XBR": "BZ", "XNG": "NATGAS", "SPX500m": "US500", "TECH100m": "US100",
}
# Variational publishes no index and no contract month in this answer, so futures-based markets
# cannot be confirmed as the same instrument there.
CURVE = {"CL", "BZ", "NATGAS", "COPPER"}
CONFIG = dict(
    balance=1250.0, leg_usd=1000.0, leverage=5.0, maintenance=0.05, slip_bps=0.5,  # leg_usd / leverage = margin per leg
    sizes=[1.0, 0.8, 0.6, 0.4, 0.2], min_profit_usd=0.2, liq_near=0.75,
    min_net_bps=5.0, fund_min_net_bps=10.0, sigmas=3.0, max_dev_bps=500.0, max_index_bps=25.0, max_mark_bps=200.0,
    window_h=72, min_span_h=6, min_obs=100, sample_s=180, base_every_s=300,
    converged_bps=2.0, stop_bps=40.0, max_hold_h=24, halt_loss=0.05,
    fund_hold_h=72, fund_repay_h=36, fund_window_h=24, fund_min_h=12, fund_share=0.8,
    fund_max_hold_h=168, fund_stop_bps=80.0, fund_weak_h=2, fund_positions=1,
    max_positions=2, max_skew_s=5, wait_s=240, frozen_s=900,
    tick_s=2, list_s=60, quote_s=15, save_s=30, check_s=3, cool_s=30, blind_s=60, keep_days=14,
    lag_s=1.0, limit_bps=2.5,  # assumed order delay; how much worse than decided a leg may still fill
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


def call(url, timeout=12):
    h = {"Accept": "application/json", "User-Agent": AGENT, "Accept-Encoding": "gzip"}
    for last in (False, True):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, None, h), timeout=timeout) as r:
                data = r.read(20_000_000)
                return json.loads(gzip.decompress(data) if r.headers.get("Content-Encoding") == "gzip" else data)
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


def list_lighter(get=call):
    details = get(API["Lighter"] + "orderBookDetails")["order_book_details"]
    # "rate" is an 8-hour equivalent for every exchange in this answer
    rates = {q["market_id"]: num(q["rate"]) for q in get(API["Lighter"] + "funding-rates")["funding_rates"]
             if q.get("exchange") == "lighter"}
    # Lighter puts every market in a risk group; BTC's group is crypto, AAPL's is US stocks
    group = {q["symbol"]: q.get("strategy_index") for q in details}
    coin, stock = group.get("BTC"), group.get("AAPL")
    out = {}
    for q in details:
        def make(k, q=q):
            if q["status"] != "active" or q["market_type"] != "perp" or num(q["taker_fee"]) != 0 \
                    or (q.get("market_config") or {}).get("force_reduce_only"):
                return None
            r = rates.get(q["market_id"])
            x = row(q["market_id"], k, num(q["index_price"]), None if r is None else r / 8,
                       10.0 ** -q["supported_size_decimals"], FEES["Lighter"], num(q["daily_quote_token_volume"]),
                    None if coin is None else q["strategy_index"] == coin, num(q["min_base_amount"]),
                    1e4 / q["min_initial_margin_fraction"])
            x["us"] = stock is not None and q["strategy_index"] == stock
            return x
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
            return row(int(q["market_id"]), k, num(q["index_price"]), None if r is None else r / hours,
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


LISTS = {"Variational": list_variational, "Extended": list_extended, "RISEx": list_risex,
         "Lighter": list_lighter, "QFEX": list_qfex}


def shared(lists):
    """Every asset listed on at least two exchanges."""
    return sorted(a for a in {a for v in lists.values() for a in v} if sum(a in v for v in lists.values()) > 1)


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


def book(venue, r, sizes, get=call, clock=time.time):
    """Fresh executable prices for one market, per unit of the asset; `steps` has them for every size
    in USD that the visible book can take."""
    sizes = sizes if isinstance(sizes, (list, tuple)) else [sizes]
    m = r["market"]
    if venue == "Variational":
        at, x = r["quote"]
        side = x["size_1k" if max(sizes) <= 1000 else "size_100k"]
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
    else:
        d = get(API["QFEX"] + "md/orderbook/" + m + QFEX_VERSION)
        bids, asks, at = [[(num(x[0]), num(x[1])) for x in d[s]] for s in ("bids", "asks")] + [d["timestamp"] / 1000]
    got = clock()
    if at is not None and abs(got - at) > 30:
        raise BadData("old book")
    bids = sorted(((p, q) for p, q in bids if p and q and p > 0 and q > 0), reverse=True)
    asks = sorted((p, q) for p, q in asks if p and q and p > 0 and q > 0)
    if not bids or not asks or bids[0][0] >= asks[0][0]:
        raise BadData("empty or crossed book")
    k = r["k"]
    steps = {u: (vwap(bids, u), vwap(asks, u)) for u in sizes}
    steps = {u: (x[0] / k, x[1] / k) for u, x in steps.items() if x[0] and x[1]}
    if not steps:
        raise BadData("thin book")
    return sized(dict(at=got, mid=(bids[0][0] + asks[0][0]) / 2 / k, index=r["index"], funding=r["funding"],
                      every=r["every"], steps=steps), max(steps))


def sized(q, usd):
    """The quote for a leg of `usd`, or None when the book is too thin for it."""
    if "steps" not in q:
        return q  # Variational: one published quote for everything up to 1,000 USD
    x = q["steps"].get(usd)
    return x and dict(q, sell=x[0], buy=x[1])


def best(r, top, at):
    """A pushed best bid/ask as a quote. Size is checked later, on the full books."""
    bid, _, ask, _ = top
    if not 0 < bid < ask:
        return None
    k = r["k"]
    return dict(at=at, sell=bid / k, buy=ask / k, mid=(bid + ask) / 2 / k, index=r["index"], funding=r["funding"], every=r["every"])


def widen(q, full):
    """The price at the earlier moment `q`, with the order-size cost of the full book read now."""
    return dict(q, sell=q["mid"] * min(q["sell"] / q["mid"], full["sell"] / full["mid"]),
                buy=q["mid"] * max(q["buy"] / q["mid"], full["buy"] / full["mid"]))


def moved(q, was, now):
    """`q` carried along by the measured move of the same exchange's full book from `was` to `now`."""
    r = now["mid"] / was["mid"]
    return widen(dict(q, **{k: q[k] * r for k in ("mid", "sell", "buy")}), now)


# ---- engine ----
class Desk:
    """Pure engine; state is JSON, so a restart resumes."""

    def __init__(self, cfg=None, state=None):
        self.cfg = {**CONFIG, **(cfg or {})}
        self.s = state or dict(pos=[], pending=[], closed=[], halted=False, started=None,
                               cash={v: self.cfg["balance"] / len(VENUES) for v in VENUES})
        self.hist, self.base, self.seen, self.events, self.why = {}, {}, {}, [], {}
        self.past, self.used, self.rates, self.radar, self.skipped = {}, {}, {}, {}, {}
        self.cool, self.new, self.fresh, self.last_check = {}, [], {}, 0.0

    def event(self, ts, kind, **kw):
        self.events.append(dict(ts=ts, kind=kind, **kw))

    def total(self):
        return sum(self.s["cash"].values())

    def record(self, ts, asset, a, b, gap):
        h = self.hist.setdefault((asset, a, b), [])
        if h and ts - h[-1][0] < self.cfg["sample_s"]:
            return False
        h.append((ts, gap))
        return True

    def learn_rates(self, ts, asset, books):
        """One published rate per exchange and hour: the last one seen in that hour."""
        hour = int(ts // HOUR)
        for v, q in books.items():
            h = self.rates.setdefault((asset, v), {})
            if q["funding"] is not None and h.get(hour) != q["funding"]:
                h[hour] = q["funding"]
                self.fresh[(hour, asset, v)] = q["funding"]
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
        exchange's price at the moment of that quote, and used once per pair."""
        slow = books.get("Variational")
        if slow:
            for v, q in books.items():
                if v != "Variational":
                    h = self.past.setdefault((asset, v), [])
                    h.append(q)
                    while h[0]["at"] < q["at"] - 160:
                        h.pop(0)
        names = [v for v in VENUES if v in books and not self.frozen(v, asset, books[v])]
        for i, a in enumerate(names):
            for b in names[i + 1:]:
                qa, qb = books[a], books[b]
                if "Variational" not in (a, b):
                    yield a, b, qa, qb, self.usable(qa, qb)
                    continue
                at = slow["at"]
                if self.used.get((asset, a, b)) == at:
                    yield a, b, qa, qb, "WAITING"
                    continue
                self.used[(asset, a, b)] = at
                near = min(self.past[(asset, b if a == "Variational" else a)], key=lambda x: abs(x["at"] - at))
                qa, qb = (qa, near) if a == "Variational" else (near, qb)
                yield a, b, qa, qb, self.usable(qa, qb, True)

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
            gap = (qb["mid"] / qa["mid"] - 1) * 1e4
            n = self.normal(ts, (asset, a, b))
            if self.record(ts, asset, a, b, gap):
                self.watch(ts, asset, a, b, qa, qb, rows, gap)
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
                    if e and e["net"] >= self.need(why) and (best is None or e["net"] > best["edge"]["net"]):
                        best = dict(asset=asset, why=why, long=lo, short=hi, base=base, dev=sign * dev, edge=e,
                                    rate=rate if why == "FUNDING" else None, at=ts)
        return best

    def need(self, why):
        return self.cfg["fund_min_net_bps" if why == "FUNDING" else "min_net_bps"]

    def watch(self, ts, asset, a, b, qa, qb, rows, gap):
        """Kept with every sample: the gap, the full round-trip cost and the funding difference."""
        cost = ((qa["buy"] - qa["sell"]) / qa["mid"] + (qb["buy"] - qb["sell"]) / qb["mid"]) * 1e4 \
            + 2 * (rows[a]["fee"] + rows[b]["fee"]) + 4 * self.cfg["slip_bps"]
        hourly = None if qa["funding"] is None or qb["funding"] is None else (qb["funding"] - qa["funding"]) * 1e4
        self.new.append((ts, asset, a, b, gap, cost))
        if hourly is not None:
            self.radar["%s|%s|%s" % (asset, a, b)] = [a, b, hourly, cost] if hourly >= 0 else [b, a, -hourly, cost]

    def blocked(self, sig):
        margin = self.margin()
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

    def margin(self):
        return self.cfg["leg_usd"] / self.cfg["leverage"]

    def sizes(self, ra, rb):
        """Leg sizes in USD, largest first, that the lower leverage limit of the two markets allows."""
        c = self.cfg
        cap = self.margin() * min([c["leverage"]] + [r["lev"] for r in (ra, rb) if r["lev"]])
        return [u for u in (round(c["leg_usd"] * x, 2) for x in c["sizes"]) if u <= cap * 1.001]

    def good(self, sig, e, usd):
        return bool(e) and e["net"] >= self.need(sig["why"]) and e["net"] * usd / 1e4 >= self.cfg["min_profit_usd"] \
            and e.get("repay_h", 0) <= self.cfg["fund_repay_h"] and (sig["why"] != "FUNDING" or e["funding_hourly"] > 0)

    def pick(self, sig, legs, rows):
        """The size with the largest expected profit in USD; the smallest readable one if none is good enough."""
        ra, rb = rows[sig["long"]], rows[sig["short"]]
        found = []
        for u in self.sizes(ra, rb):
            q = legs(u)
            e = q and self.edge(*q, ra["fee"], rb["fee"], sig["base"], sig["rate"])
            if e:
                found.append((self.good(sig, e, u), e["net"] * u if self.good(sig, e, u) else -u, u))
        return max(found)[2] if found else None

    def gone(self, sig, qa, qb, bad, e):
        """Why a signal failed on the full books."""
        if bad or not e:
            return bad or "NO_FUNDING"
        lost = sig["edge"]["net"] - e["net"]
        if e["net"] >= self.need(sig["why"]) or lost <= 0:
            return "FUNDING" if sig["why"] == "FUNDING" else "SMALL_PROFIT"
        left = (qb["mid"] / qa["mid"] - 1) * 1e4 - sig["base"]
        return "GAP_CLOSED" if sig["dev"] - left >= lost / 2 else "SIZE_COST"

    def open(self, ts, sig, qa, qb, rows, sent=None, unwind=None, usd=None):
        """Decide on a SECOND, later pair of books; the whole test is repeated on them. Then the simulated
        fills come late: `sent()` gives (time, book a, book b) after the delay, None for a leg that cannot
        be read. A leg fills only within `limit_bps` of the decided price. If one leg fills alone it is closed
        again at `unwind(exchange)` and the loss is booked."""
        c, k = self.cfg, self.cfg["slip_bps"] / 1e4
        ra, rb, usd = rows[sig["long"]], rows[sig["short"]], usd or c["leg_usd"]
        bad = self.usable(qa, qb, "Variational" in (sig["long"], sig["short"]))
        e = None if bad else self.edge(qa, qb, ra["fee"], rb["fee"], sig["base"], sig["rate"])
        if not self.good(sig, e, usd):
            self.event(ts, "ENTRY_GONE", asset=sig["asset"], long=sig["long"], short=sig["short"],
                       cause=self.gone(sig, qa, qb, bad, e), seen=sig["edge"]["net"], net=e and e["net"], usd=usd)
            return False
        pa, pb, step = qa["buy"] * (1 + k), qb["sell"] * (1 - k), max(ra["step"], rb["step"])
        qty = int(usd / pa / step + 1e-9) * step
        if qty <= 0 or qty < max(ra["minimum"], rb["minimum"]) or qty * pa < 0.8 * usd or usd not in self.sizes(ra, rb):
            self.event(ts, "SIZE_IMPOSSIBLE", asset=sig["asset"], long=sig["long"], short=sig["short"])
            return False
        shift, lag = 0.0, 0.0
        if sent:
            then, na, nb = sent()
            lag, tol = then - ts, c["limit_bps"] / 1e4
            ok_a = bool(na) and na["buy"] <= qa["buy"] * (1 + tol)
            ok_b = bool(nb) and nb["sell"] >= qb["sell"] * (1 - tol)
            # Variational is asked last, once the other leg is in: it can never be left alone
            if not (ok_a and ok_b) and (not (ok_a or ok_b) or (sig["long"] if ok_a else sig["short"]) == "Variational"):
                self.event(then, "MISSED", asset=sig["asset"], long=sig["long"], short=sig["short"], lag=lag)
                return False
            if not (ok_a and ok_b):
                self.one_leg(then, sig, qty, na if ok_a else nb, ok_a, (ra if ok_a else rb)["fee"], e, unwind, usd)
                return False
            shift = ((na["buy"] / qa["buy"] - 1) - (nb["sell"] / qb["sell"] - 1)) * 1e4
            ts, qa, qb = then, na, nb
            pa, pb = qa["buy"] * (1 + k), qb["sell"] * (1 - k)
        fee = qty * (pa * ra["fee"] + pb * rb["fee"]) / 1e4
        p = dict(asset=sig["asset"], why=sig["why"], long=sig["long"], short=sig["short"], opened=ts, last=ts, qty=qty, pa=pa, pb=pb,
                 fee_a=ra["fee"], fee_b=rb["fee"], fees=fee, base=sig["base"], margin=self.margin(), usd=usd,
                 maint=max([c["maintenance"]] + [0.6 / r["lev"] for r in (ra, rb) if r["lev"]]),
                 funding_a=0.0, funding_b=0.0, rate_a=qa["funding"], rate_b=qb["funding"],
                 every_a=qa["every"], every_b=qb["every"], weak=None, exit=None, edge=e, flags=[])
        self.s["pos"].append(p)
        self.event(ts, "OPEN", why=p["why"], asset=p["asset"], long=p["long"], short=p["short"], qty=qty, buy=pa, sell=pb, edge=e,
                   lag=lag, shift=shift, usd=usd, leverage=usd / self.margin())
        return True

    def one_leg(self, ts, sig, qty, q, bought, fee, e, unwind, usd):
        """Only one side filled: that leg is closed again at the next price, for whatever it costs."""
        v, k = sig["long"] if bought else sig["short"], self.cfg["slip_bps"] / 1e4
        out = unwind(v)
        x = out or q  # unreadable: the other side of the last book that was read
        first = q["buy"] * (1 + k) if bought else q["sell"] * (1 - k)
        last = x["sell"] * (1 - k) if bought else x["buy"] * (1 + k)
        fees = qty * (first + last) * fee / 1e4
        net = (last - first if bought else first - last) * qty - fees
        self.event(ts, "ONE_LEG", asset=sig["asset"], filled=v, missed=sig["short"] if bought else sig["long"],
                   net=net, old_price=out is None)
        self.settle(ts, dict(asset=sig["asset"], why=sig["why"], long=sig["long"], short=sig["short"], opened=ts, closed=ts,
                             net=net, fees=fees, cost=fees + (q["buy"] - q["sell"]) * qty + 2 * k * qty * first,
                             funding=0.0, expected=e["net"], reason="ONE_LEG", flags=[], usd=usd), {v: net})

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
        room = p["margin"] - p["maint"] * notional  # what one leg can lose before its exchange closes it
        if any(x <= -room for x in legs):
            return "LIQUIDATED"
        if any(x <= -c["liq_near"] * room for x in legs):
            return "LIQ_NEAR"  # both legs are closed while that is still our choice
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
            limit = p["margin"] - p["maint"] * p["qty"] * p["pa"]
            a, b = (min(a, -p["margin"]) if a <= -limit else a), (min(b, -p["margin"]) if b <= -limit else b)
        fees = p["qty"] * (p["fee_a"] * (p["pa"] + qa["sell"]) + p["fee_b"] * (p["pb"] + qb["buy"])) / 1e4
        spread = ((qa["buy"] - qa["sell"]) + (qb["buy"] - qb["sell"])) * p["qty"]
        slip = 4 * self.cfg["slip_bps"] / 1e4 * p["qty"] * p["pa"]
        self.s["pos"].remove(p)
        self.event(ts, "CLOSE", why=p["why"], asset=p["asset"], net=a + b, reason=reason)
        self.settle(ts, dict(asset=p["asset"], why=p["why"], long=p["long"], short=p["short"], opened=p["opened"], closed=ts,
                             net=a + b, fees=fees, cost=fees + spread + slip, funding=p["funding_a"] + p["funding_b"],
                             expected=p["edge"]["net"], reason=reason, flags=sorted(set(p["flags"])), usd=p["usd"]),
                    {p["long"]: a, p["short"]: b})

    def settle(self, ts, trade, cash):
        for v, x in cash.items():
            self.s["cash"][v] += x
        self.s["closed"].append(trade)
        if self.total() <= self.cfg["balance"] * (1 - self.cfg["halt_loss"]):
            self.s["halted"] = True
            self.event(ts, "HALTED", total=self.total())


# ---- storage ----
SCHEMA = """
create table if not exists gaps(ts real, asset text, a text, b text, gap real, cost real);
create index if not exists gaps_ts on gaps(ts);
create table if not exists rates(hour integer, asset text, venue text, rate real, primary key(hour, asset, venue));
create table if not exists beats(ts real primary key);
create table if not exists events(id integer primary key, ts real, kind text, data text);
create table if not exists kv(k text primary key, v text);
"""


class Store:
    def __init__(self, path):
        if path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self.db = sqlite3.connect(path, timeout=20)
        self.db.executescript(SCHEMA)
        self.pruned, self.saved = 0.0, None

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
        last = self.db.execute("select max(ts) from gaps").fetchone()[0] or 0
        for ts, asset, a, b, gap in self.db.execute("select ts,asset,a,b,gap from gaps where ts>=? order by ts",
                                                    (last - want["window_h"] * HOUR,)):
            d.hist.setdefault((asset, a, b), []).append((ts, gap))
        for hour, asset, v, rate in self.db.execute("select hour,asset,venue,rate from rates where hour>=?",
                                                    (last // HOUR - want["fund_window_h"],)):
            d.rates.setdefault((asset, v), {})[hour] = rate
        return d

    def save(self, ts, desk, health):
        with self.db:
            self.db.executemany("insert into gaps values(?,?,?,?,?,?)", desk.new)
            self.db.executemany("insert or replace into rates values(?,?,?,?)", [k + (x,) for k, x in desk.fresh.items()])
            self.db.execute("insert or replace into beats values(?)", (ts,))
            if ts - self.pruned > HOUR:
                self.pruned = ts
                self.db.execute("delete from gaps where ts<?", (ts - desk.cfg["keep_days"] * 86400,))
            self.db.executemany("insert into events(ts,kind,data) values(?,?,?)",
                                [(e["ts"], e["kind"], json.dumps(e)) for e in desk.events])
            why = ["|".join(k) + "|" + v for k, v in desk.why.items()]
            for k, v in (("state", desk.s), ("config", desk.cfg), ("heartbeat", dict(ts=ts, pid=os.getpid())),
                         ("health", health), ("why", why), ("radar", desk.radar)):
                self.db.execute("insert or replace into kv values(?,?)", (k, json.dumps(v)))
        desk.new, desk.fresh = [], {}
        out, desk.events = desk.events, []
        return out


# ---- live prices ----
class Live:
    """Listings in the background, pushed prices from the streams, full books on demand."""

    def __init__(self, cfg, get=call, clock=time.time, streams=None):
        self.cfg, self.get, self.clock = cfg, get, clock
        self.streams = {v: Stream(v) for v in VENUES if v != "Variational"} if streams is None else streams
        self.pool = {v: cf.ThreadPoolExecutor(3) for v in VENUES}
        self.lists, self.read, self.jobs, self.next, self.bad = {}, {}, {}, {}, {}
        self.wanted, self.universe, self.quotes = {}, [], {}

    def start(self):
        for v in VENUES:
            self.jobs[v] = self.pool[v].submit(LISTS[v], self.get)
            self.next[v] = self.clock() + self.cfg["list_s"]
        cf.wait(self.jobs.values(), 40)
        self.collect(self.clock())
        for s in self.streams.values():
            s.start()

    def collect(self, now):
        new = False
        for v in VENUES:
            j = self.jobs.get(v)
            if j and j.done():
                del self.jobs[v]
                try:
                    self.lists[v], self.read[v] = j.result(), now
                    self.bad.pop(v, None)
                    new = True
                except Exception as ex:  # one exchange down must not stop the others
                    self.bad[v] = type(ex).__name__
            if v in self.lists and now - self.read[v] > 240:  # its index and funding are too old to use
                del self.lists[v]
                new = True
            if v not in self.jobs and now >= self.next.get(v, 0):
                self.jobs[v] = self.pool[v].submit(LISTS[v], self.get)
                self.next[v] = now + self.cfg["quote_s" if v == "Variational" else "list_s"]
        if new:
            self.universe = shared(self.lists)
            self.quotes = {}
            for a, r in self.lists.get("Variational", {}).items():
                try:
                    self.quotes[a] = book("Variational", r, self.cfg["leg_usd"], clock=lambda: now)
                except (BadData, KeyError, TypeError):
                    pass
            for v, s in self.streams.items():  # only grows, so a short outage does not re-subscribe
                self.wanted.setdefault(v, set()).update(
                    self.lists[v][a]["market"] for a in self.universe if a in self.lists.get(v, {}))
                s.want(self.wanted[v])

    def tick(self):
        """(lists, problems, {asset: {venue: quote}}) as of now."""
        now = self.clock()
        self.collect(now)
        bad, books = dict(self.bad), {}
        up = {}
        for v, s in self.streams.items():
            if now - s.alive < 25:
                up[v] = s.top
            else:
                bad[v + " akis"] = s.error or "baglaniyor"
        for a in self.universe:
            q = {}
            for v, rows in self.lists.items():
                if a not in rows:
                    continue
                if v == "Variational":
                    x = self.quotes.get(a)
                    x = x if x and now - x["at"] < 150 else None
                else:
                    top = up.get(v, {}).get(rows[a]["market"])
                    x = top and best(rows[a], top, now)
                if x:
                    q[v] = x
            if q:
                books[a] = q
        return self.lists, bad, books

    def wait(self, seconds):
        time.sleep(seconds)

    def depth(self, asset, venues, lists, partial=False):
        """Full books read now, at the same time; None unless every one is good (`partial`: the good ones).
        Extended rebuilds its public full book only once a minute (measured 2026-12-24: up to 57 s old,
        5-17 bps off), so there the PRICE is the pushed one and the book only gives the cost of the size."""
        c = self.cfg
        sizes = [round(c["leg_usd"] * x, 2) for x in c["sizes"]]
        jobs = {v: self.pool[v].submit(book, v, lists[v][asset], sizes, self.get, self.clock)
                for v in venues if asset in lists.get(v, {})}
        out = {}
        for v in venues:
            try:
                x = jobs[v].result()
                if v == "Extended":
                    s, now, r = self.streams[v], self.clock(), lists[v][asset]
                    top = best(r, s.top[r["market"]], now) if now - s.alive < 25 else None
                    wide = {u: widen(top, sized(x, u)) for u in x["steps"]}
                    x = dict(wide[max(wide)], steps={u: (w["sell"], w["buy"]) for u, w in wide.items()})
                out[v] = x
            except Exception:  # a book that cannot be read, is too thin or has no live price is not used
                pass
        return out if partial or len(out) == len(venues) else None


# ---- one round ----
def is_crypto(asset, lists):
    known = [r[asset]["crypto"] for r in lists.values() if asset in r and r[asset]["crypto"] is not None]
    return bool(known) and all(known)


def step(store, desk, live):
    c, clock, s = desk.cfg, live.clock, desk.s
    lists, down, books = live.tick()
    ts = clock()
    s["started"] = s["started"] or ts
    signals, matched = [], {}
    for a, q in books.items():
        rows = {v: r[a] for v, r in lists.items() if a in r}
        hours = rows.get("QFEX", {}).get("hours")
        if not hours and rows.get("Lighter", {}).get("us"):  # a US stock that QFEX does not list
            hours = lists.get("QFEX", {}).get("AAPL", {}).get("hours")
        tradable = is_crypto(a, lists) or session_open(hours, ts)
        sig = desk.scan(ts, a, q, rows, tradable)
        matched[a] = desk.matched
        if sig:
            signals.append(sig)

    def pair(x):
        """This round's comparable prices of a pair, whichever way round it was compared."""
        m = matched.get(x["asset"], {})
        if m.get((x["long"], x["short"])):
            return m[(x["long"], x["short"])]
        return m[(x["short"], x["long"])][::-1] if m.get((x["short"], x["long"])) else None

    def slow(x):
        return "Variational" in (x["long"], x["short"])

    def fill(x, now):
        """(function: leg size in USD -> prices of both legs, or None if too thin; the full books), read after the signal."""
        legs = (x["long"], x["short"])
        full = live.depth(x["asset"], [v for v in legs if v != "Variational"], lists)
        if not full:
            return None

        def at(usd):
            q = {v: sized(b, usd) for v, b in full.items()}
            if not all(q.values()):
                return None
            if not slow(x):
                return q[legs[0]], q[legs[1]]
            return tuple(p if v == "Variational" else widen(p, q[v]) for v, p in zip(legs, now))
        return at, full

    def arrive(x, usd, legs, full):
        """(time, both legs) when the simulated fills come. Variational publishes about once a minute, so its
        accepted quote stays and only the other exchange's measured move is added."""
        live.wait(c["lag_s"])
        new = {v: sized(b, usd) for v, b in live.depth(x["asset"], list(full), lists, partial=True).items()}
        return (clock(),) + tuple(
            q if v == "Variational" else None if not new.get(v) else moved(q, sized(full[v], usd), new[v]) if slow(x) else new[v]
            for v, q in zip((x["long"], x["short"]), legs))

    def leave(p, legs, full, reason):
        """Exits come late too and take whatever price is there."""
        if reason != "LIQUIDATED":
            at, qa, qb = arrive(p, p["usd"], legs, full)
            if not qa or not qb:
                desk.event(at, "EXIT_RETRY", asset=p["asset"], reason=reason)
                return
            legs = (qa, qb)
            reason = "LIQUIDATED" if desk.exit_reason(at, p, qa, qb) == "LIQUIDATED" else reason
        desk.close(clock(), p, *legs, reason)

    def later(q, after):
        """Both prices were made after the decision."""
        return q and min(q[0]["at"], q[1]["at"]) > after

    def enter(sig, now):
        f, key = fill(sig, now), (sig["asset"], sig["long"], sig["short"])
        desk.last_check = clock()
        rows = {v: r[sig["asset"]] for v, r in lists.items() if sig["asset"] in r}
        usd = f and desk.pick(sig, f[0], rows)
        if not usd:
            desk.event(clock(), "NO_BOOK", asset=key[0], long=key[1], short=key[2])

        def unwind(v):
            live.wait(c["lag_s"])
            x = live.depth(sig["asset"], [v], lists, partial=True).get(v)
            return x and sized(x, usd)
        legs = usd and f[0](usd)
        if not usd or not desk.open(clock(), sig, *legs, rows, lambda: arrive(sig, usd, legs, f[1]), unwind, usd):
            desk.cool[key] = clock() + c["cool_s"]

    for p in list(s["pos"]):
        q, now = books.get(p["asset"], {}), pair(p)
        desk.accrue(ts, p, q.get(p["long"]), q.get(p["short"]))
        if slow(p):
            if now and p["exit"] and later(now, p["exit"][1]):
                f = fill(p, now)
                legs = f and f[0](p["usd"])
                reason = legs and desk.exit_reason(ts, p, *legs)
                if reason:
                    leave(p, legs, f[1], reason)
                elif f:
                    p["exit"] = None  # the next quote was not good enough to accept
            elif now and not p["exit"]:
                reason = desk.exit_reason(ts, p, *now)
                p["exit"] = [reason, ts] if reason else None
            continue
        if ts < desk.cool.get(p["asset"], 0) or now and not desk.exit_reason(ts, p, *now):
            continue
        f = fill(p, now)  # a reason to leave, or no pushed price for this pair
        desk.cool[p["asset"]] = ts + c["check_s" if now else "blind_s"]
        legs = f and f[0](p["usd"])
        reason = legs and desk.exit_reason(clock(), p, *legs)
        if reason:
            leave(p, legs, f[1], reason)
    for sig in list(s["pending"]):
        now = pair(sig)
        ready = later(now, sig["at"])
        if ready or ts - sig["at"] > c["wait_s"]:
            s["pending"].remove(sig)
            if ready and not desk.blocked(sig):
                enter(sig, now)
    for sig in sorted(signals, key=lambda x: -x["edge"]["net"]):
        key = (sig["asset"], sig["long"], sig["short"])
        stop = desk.blocked(sig) or (any(x["asset"] == sig["asset"] for x in s["pending"]) and "PENDING")
        if stop:
            if desk.skipped.get(key + (sig["why"],)) != stop:  # once, not every round
                desk.skipped[key + (sig["why"],)] = stop
                desk.event(ts, "SKIPPED", reason=stop, **{k: sig[k] for k in ("why", "asset", "long", "short")})
        elif ts < desk.cool.get(key, 0):
            continue
        elif slow(sig):
            s["pending"].append(sig)
        elif clock() - desk.last_check >= c["check_s"]:  # keeps the full-book reads far below the limits
            enter(sig, None)
    desk.why = {k: v for k, v in desk.why.items() if k[1] in books.get(k[0], {}) and k[2] in books.get(k[0], {})}
    health = dict(down=down, books={v: sum(v in q for q in books.values()) for v in VENUES}, assets=len(live.universe))
    if desk.events or ts - (store.saved or 0) >= c["save_s"]:
        store.saved = ts
        return health, store.save(ts, desk, health)
    return health, []


# ---- report ----
def report(store):
    st = store.get("state")
    if not st:
        return "Henuz kayit yok."
    now, health, why = time.time(), store.get("health"), [w.split("|") for w in store.get("why") or []]
    ts = [r[0] for r in store.db.execute("select ts from beats order by ts")]
    done, cash = st["closed"], sum(st["cash"].values())
    ts = [t for t in ts if t >= (st["started"] or 0) - 60] or ts
    days = (ts[-1] - ts[0]) / 86400 if ts else 0.0
    down = sum(b - a for a, b in zip(ts, ts[1:]) if b - a > 600)
    net, cost = sum(t["net"] for t in done), sum(t["cost"] for t in done)
    best = sum(sorted((t["net"] for t in done), reverse=True)[:3])
    out = ["PAPER - simule sonuc. Fiyatlar gercek, islemler sahte; gercek emir yok.",
           "Son kayit %.0f dk once | sanal bakiye %.2f $ | kapanan islem %d%s" % (
               (now - ts[-1]) / 60 if ts else 0, cash, len(done), " | DURDURULDU (zarar siniri)" if st["halted"] else ""),
           "Izlenen urun: %d (en az 2 borsada) | canli fiyat: %s" % (
               health["assets"], ", ".join("%s %d" % x for x in health["books"].items()))]
    if health["down"]:
        out.append("Okunamayan borsa: " + ", ".join("%s (%s)" % x for x in health["down"].items()))
    label = dict(OK="hazir", LEARNING="normal farki ogreniyor", INDEX_MISMATCH="endeks uyusmuyor, elendi",
                 SESSION="borsa seansi kapali", UNSYNCED="okumalar ayni ana denk gelmedi", NO_INDEX="endeks yok")
    out.append("Ciftler: " + ", ".join("%s %d" % (label.get(k, k), n) for k, n in sorted(
        {k: sum(w[3] == k for w in why) for k in {w[3] for w in why}}.items(), key=lambda x: -x[1])))
    seen = {}
    for kind, data in store.db.execute("select kind,data from events where ts>=?", (st["started"] or 0,)):
        seen.setdefault(kind, []).append(json.loads(data))
    n, cause = (lambda k: len(seen.get(k, []))), [x.get("cause") for x in seen.get("ENTRY_GONE", [])]
    out.append("Yakalanan fark: %d acildi | %d ikinci okumada elendi (fark kapandi %d, miktarin masrafi %d, diger %d)" % (
        n("OPEN"), len(cause), cause.count("GAP_CLOSED"), cause.count("SIZE_COST"),
        len(cause) - cause.count("GAP_CLOSED") - cause.count("SIZE_COST")))
    alone = [x["net"] for x in done if x["reason"] == "ONE_LEG"]
    out.append("Emir gecikmesi: %d firsat kacti | %d kez tek bacak doldu (%+.2f $) | %d icin tam defter yetmedi" % (
        n("MISSED"), len(alone), sum(alone), n("NO_BOOK") + n("SIZE_IMPOSSIBLE")))
    if n("OPEN"):
        out.append("Acilirken gecikme yuzunden ortalama kayip: %.1f baz puan" % statistics.mean(x["shift"] for x in seen["OPEN"]))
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
        out += ["", "Son islemler (tur | bacak | net $ | komisyon | fonlama | neden):"]
        out += ["  %-7s %-8s %s>%s  %.0f $ | %+.2f | %.2f | %+.2f | %s" % (
            t["why"], t["asset"], t["long"], t["short"], t["usd"], t["net"], t["fees"], t["funding"], t["reason"]) for t in done[-10:]]
    checks = [
        ("en az 30 gun", days >= 30, "%.1f gun" % days),
        ("en az 40 kapanmis islem", len(done) - len(alone) >= 40, str(len(done) - len(alone))),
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
    desk = store.desk()
    live = Live(desk.cfg)
    live.start()
    end = None if minutes is None else time.time() + minutes * 60
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))  # a server stop is a clean stop
    try:
        loop(store, desk, live, end)
    finally:
        with store.db:
            store.db.execute("delete from kv where k='heartbeat'")


def loop(store, desk, live, end):
    said = 0.0
    while end is None or time.time() < end:
        t0 = time.time()
        health, events = step(store, desk, live)
        for e in events:
            print(time.strftime("%H:%M:%S"), "PAPER", json.dumps(e), flush=True)
        if t0 - said >= 60:
            said = t0
            print("%s urun %d | canli: %s | hazir cift %d | acik %d | bakiye %.2f $%s" % (
                time.strftime("%H:%M:%S"), health["assets"], " ".join("%s %d" % x for x in health["books"].items()),
                sum(v == "OK" for v in desk.why.values()), len(desk.s["pos"]), desk.total(),
                " | sorun: " + ", ".join("%s (%s)" % x for x in health["down"].items()) if health["down"] else ""), flush=True)
        time.sleep(max(0.2, desk.cfg["tick_s"] - (time.time() - t0)))


def main(argv=None):
    a = argparse.ArgumentParser(description="5 borsa fonlama + fiyat farki - PAPER")
    a.add_argument("command", choices=("run", "status"))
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
        run(store, o.minutes)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
