"""Variational Omni swap/perp PRICE-GAP desk. PAPER ONLY.

Reads one public endpoint (/metadata/v2/stats) and simulates everything else: no account,
no key, no order. Funding is NOT a strategy here and is never counted as expected income,
but every open position still books the published swap/perp payments, because a real
position would pay or receive them.

Market facts used (docs.variational.io, read 2026-12-24):
  - no trading fee, the cost is the bid/ask spread; swap margin is isolated, max 5x;
  - swap funding applies once per weekday near 17:00 ET, longs pay a positive rate and
    shorts receive it; perp longs pay a positive rate;
  - commodity swap indices blend the front and second month and drift a little at every
    close; the daily funding offsets that drift ("curve carry");
  - CL/BZ perp indices roll on the 5th-9th trading day of each month;
  - liquidation at maintenance margin (half the initial margin) with a 0.5% penalty.

So USOIL vs CL drifts apart WITHOUT any mispricing. The desk measures the gap after
removing the published carry, against its own recorded normal level, and refuses entries
until enough history exists. Public quotes are INDICATIVE, not firm: paper results are
not proof of real fills.

Usage: python omni_gap.py run [--minutes N] | once | status   [--db PATH]
"""
import argparse
import datetime as dt
import json
import os
import sqlite3
import statistics
import sys
import time
import urllib.request

import variational_public as vp

DEFAULT_DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data-gap", "omni_gap.sqlite3")
# curve: the swap index drifts with the futures curve and the perp index rolls monthly.
PAIRS = {
    "USOIL": dict(swap="USOIL-SWAP", perp="CL-PERP", curve=True, reopen=18),
    "UKOIL": dict(swap="UKOIL-SWAP", perp="BZ-PERP", curve=True, reopen=20),
    "XAU": dict(swap="XAU-SWAP", perp="XAU-PERP", curve=False, reopen=18),
    "XAG": dict(swap="XAG-SWAP", perp="XAG-PERP", curve=False, reopen=18),
}
CONFIG = dict(
    balance=1000.0, leg_usd=800.0, leverage=2.0, slip_bps=1.0,
    min_net_bps=10.0, sigmas=2.0, window_h=120, min_span_h=48, min_obs=500,
    converged_bps=2.0, stop_bps=60.0, max_hold_h=120, halt_loss=0.05,
    max_age_s=180, max_skew_s=45, frozen_s=900, poll_s=60,
)
HOUR = 3600


# ---- New York time without a tz database (Windows has none by default) ----
def et(ts):
    u = dt.datetime.fromtimestamp(ts, dt.timezone.utc).replace(tzinfo=None)

    def sunday(month, nth):
        first = dt.datetime(u.year, month, 1)
        return first + dt.timedelta(days=(6 - first.weekday()) % 7 + 7 * (nth - 1))

    dst = sunday(3, 2) + dt.timedelta(hours=7) <= u < sunday(11, 1) + dt.timedelta(hours=6)
    return u - dt.timedelta(hours=4 if dst else 5)


def swap_open(pair, ts):
    """Standard weekly schedule. Exchange holidays are not known here (frozen quotes catch them)."""
    n, reopen = et(ts), PAIRS[pair]["reopen"]
    wd, h = n.weekday(), n.hour
    if wd == 5 or (wd == 6 and h < reopen) or (wd == 4 and h >= 17):
        return False
    return not 17 <= h < reopen


def before_weekend(ts):
    n = et(ts)
    return n.weekday() == 4 and n.hour >= 15


def perp_roll(pair, ts):
    """CL/BZ perp roll on trading days 5-9; weekdays 4-11 leave room for a holiday."""
    if not PAIRS[pair]["curve"]:
        return False
    day = et(ts).date()
    return 4 <= sum(day.replace(day=d).weekday() < 5 for d in range(1, day.day + 1)) <= 11


def closes(a, b):
    """Weekday 17:05 ET swap payment times in (a, b]."""
    out, t = [], a - a % 60
    t += (5 - et(t).minute) % 60 * 60
    while t <= b:
        n = et(t)
        if t > a and n.hour == 17 and n.weekday() < 5:
            out.append(t)
        t += HOUR
    return out


# ---- public data ----
def fetch(timeout=25):
    req = urllib.request.Request(vp.URL, headers={
        "Accept": "application/json", "User-Agent": "Mozilla/5.0 (compatible; market-data-reader/1.0)"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read(20_000_000))


def snapshot(obj, pair, leg_usd):
    """Published values for one pair, or None when a needed field is missing (never defaulted)."""
    by = {x.get("ticker"): x for x in obj.get("listings") or []}
    s, p = by.get(PAIRS[pair]["swap"]), by.get(PAIRS[pair]["perp"])
    if not s or not p:
        return None
    size = "size_1k" if leg_usd <= 1000 else "size_100k" if leg_usd <= 100000 else None
    out = {}
    for name, x in (("swap", s), ("perp", p)):
        q = x.get("quotes") or {}
        side = q.get(size) or {}
        bid, ask, at = vp.num(side.get("bid")), vp.num(side.get("ask")), vp.iso(q.get("updated_at"))
        if not bid or not ask or not at or bid <= 0 or ask < bid:
            return None
        out[name] = [bid, ask]
        out[name + "_at"] = at
    nx = (s.get("funding") or {}).get("next") or {}
    pf = p.get("funding") or {}
    out.update(
        swap_long=vp.num(nx.get("interval_long_rate")), swap_short=vp.num(nx.get("interval_short_rate")),
        swap_next=vp.num((s.get("funding") or {}).get("next_timestamp")) if nx else None,
        perp_rate=vp.num((pf.get("last") or {}).get("interval_rate")),
        perp_next=vp.num(pf.get("next_timestamp")), perp_interval=vp.num(pf.get("interval_seconds")),
    )
    return out


def mid(q):
    return (q[0] + q[1]) / 2


class Desk:
    """Pure engine: feed it observations in time order. State is JSON, so a restart resumes."""

    def __init__(self, cfg=None, state=None):
        self.cfg = {**CONFIG, **(cfg or {})}
        self.s = state or dict(pairs={}, pos=None, pending=None, closed=[], cash=self.cfg["balance"],
                               halted=False, started=None)
        self.hist = {}
        self.events = []

    def event(self, ts, kind, pair, **kw):
        self.events.append(dict(ts=ts, kind=kind, pair=pair, **kw))

    # -- published payments -----------------------------------------------------------
    def payments(self, ts, pair, m, snap):
        """Apply the payment whose terms were published BEFORE it was due. A payment that was
        not observed is flagged, never invented."""
        prev, terms, pos = m.get("last_ts"), m.get("terms") or {}, self.s["pos"]
        pos = pos if pos and pos["pair"] == pair else None
        if prev:
            due = terms.get("swap_next")
            paid = due if due and prev < due <= ts and terms.get("swap_long") is not None \
                and terms.get("swap_short") is not None else None
            if paid:
                m["carry"] -= terms["swap_long"] * 1e4
                if pos:
                    rate = -terms["swap_long"] if pos["side"] > 0 else terms["swap_short"]
                    pos["funding_swap"] += rate * pos["qty"] * mid(snap["swap"])
            missing = [c for c in closes(prev, ts)
                       if not (due and (due > c + 600 or (paid and abs(c - due) <= 600)))]
            if missing:
                if PAIRS[pair]["curve"]:
                    self.reset(m, pair)
                if pos:
                    pos["flags"].append("SWAP_PAYMENT_UNKNOWN")
            due = terms.get("perp_next")
            if pos and due and prev < due <= ts:
                if terms.get("perp_rate") is None:
                    pos["flags"].append("PERP_PAYMENT_UNKNOWN")
                else:
                    pos["funding_perp"] += pos["side"] * terms["perp_rate"] * pos["qty"] * mid(snap["perp"])
                step = terms.get("perp_interval")
                if not step or ts >= due + step:
                    pos["flags"].append("PERP_PAYMENT_UNKNOWN")
        m["terms"] = {k: snap[k] for k in ("swap_long", "swap_short", "swap_next",
                                           "perp_rate", "perp_next", "perp_interval")}

    def reset(self, m, pair):
        m["epoch"] += 1
        self.hist[pair] = []

    # -- one observation --------------------------------------------------------------
    def observe(self, ts, pair, snap):
        """Returns (status, values). Only status OK is tradable and enters the history."""
        c = self.cfg
        if self.s["started"] is None:
            self.s["started"] = ts
        m = self.s["pairs"].setdefault(pair, dict(carry=0.0, epoch=0, terms=None, last_ts=None,
                                                  swap_q=None, swap_q_at=None))
        if snap is None:
            return "NO_DATA", {}
        self.payments(ts, pair, m, snap)
        m["last_ts"] = ts
        if snap["swap"] != m["swap_q"]:
            m["swap_q"], m["swap_q_at"] = snap["swap"], ts
        gap = (mid(snap["perp"]) / mid(snap["swap"]) - 1) * 1e4
        adj = gap - (m["carry"] if PAIRS[pair]["curve"] else 0.0)
        v = dict(gap=gap, adj=adj, epoch=m["epoch"], carry=m["carry"])
        if not swap_open(pair, ts):
            self.closed_swap(pair, snap)
            return "CLOSED", v
        ages = [ts - snap["swap_at"], ts - snap["perp_at"]]
        if max(ages) > c["max_age_s"] or min(ages) < -30:
            return "STALE", v
        if ts - m["swap_q_at"] > c["frozen_s"]:
            self.closed_swap(pair, snap)
            return "FROZEN", v
        if perp_roll(pair, ts):
            if self.hist.get(pair):
                self.reset(m, pair)
            v["epoch"] = m["epoch"]
            self.manage(ts, pair, snap, v, "ROLL")
            return "ROLL", v
        if abs(snap["swap_at"] - snap["perp_at"]) > c["max_skew_s"]:
            return "UNSYNCED", v
        v.update(self.normal(ts, pair))
        self.manage(ts, pair, snap, v, "OK")
        self.hist.setdefault(pair, []).append((ts, adj))
        return "OK", v

    def closed_swap(self, pair, snap):
        """The perp trades on while the swap is shut: record that its leg ran out of margin."""
        pos = self.s["pos"]
        if pos and pos["pair"] == pair and pos["margin"] + self.legs(pos, snap)[1] <= pos["leg_usd"] / 10:
            pos["flags"].append("PERP_LIQUIDATION_WHILE_SWAP_CLOSED")

    def normal(self, ts, pair):
        """Normal level from EARLIER observations only."""
        c = self.cfg
        h = [x for x in self.hist.get(pair, []) if x[0] >= ts - c["window_h"] * HOUR]
        self.hist[pair] = h
        if len(h) < c["min_obs"] or h[-1][0] - h[0][0] < c["min_span_h"] * HOUR:
            return dict(base=None, sigma=None, hours=(h[-1][0] - h[0][0]) / HOUR if h else 0.0)
        a = [x[1] for x in h]
        base = statistics.median(a)
        return dict(base=base, sigma=1.4826 * statistics.median(abs(x - base) for x in a),
                    hours=(h[-1][0] - h[0][0]) / HOUR)

    # -- decisions --------------------------------------------------------------------
    def edge(self, snap, v, side):
        """Expected net in bps of one leg if the gap returns to normal. side +1: long swap,
        short perp. Payments count only when they cost money (24 h at the current terms)."""
        s, p, c = snap["swap"], snap["perp"], self.cfg
        carry = v["adj"] - v["gap"]
        if side > 0:
            capture = (p[0] / s[1] - 1) * 1e4 + carry - v["base"]
        else:
            capture = v["base"] - ((p[1] / s[0] - 1) * 1e4 + carry)
        half_exit = ((s[1] - s[0]) / mid(s) + (p[1] - p[0]) / mid(p)) / 2 * 1e4
        cost = 0.0
        if snap["perp_rate"] is None or not snap["perp_interval"]:
            return None
        cost += max(0.0, -side * snap["perp_rate"] * 86400 / snap["perp_interval"] * 1e4)
        if not v.get("curve"):
            rate = snap["swap_long"] if side > 0 else snap["swap_short"]
            if rate is None:
                return None
            cost += max(0.0, side * rate * 1e4)
        return capture - half_exit - 4 * c["slip_bps"] - cost

    def signal(self, pair, snap, v):
        if v["base"] is None:
            return None
        dev = v["adj"] - v["base"]
        side = 1 if dev > 0 else -1
        net = self.edge(snap, {**v, "curve": PAIRS[pair]["curve"]}, side)
        if net is None or net < self.cfg["min_net_bps"] or abs(dev) < self.cfg["sigmas"] * v["sigma"]:
            return None
        return dict(side=side, net=net, dev=dev)

    def manage(self, ts, pair, snap, v, mode):
        pend, pos, c = self.s["pending"], self.s["pos"], self.cfg
        fresh = lambda d: snap["swap_at"] > d["swap_at"] and snap["perp_at"] > d["perp_at"]
        if pend and pend["pair"] == pair and fresh(pend):
            self.s["pending"] = None
            if pend["kind"] == "EXIT":
                self.close(ts, snap, pend["reason"])
                return
            sig = self.signal(pair, snap, v) if mode == "OK" else None
            if sig and sig["side"] == pend["side"]:
                self.open(ts, pair, snap, v, sig)
            else:
                self.event(ts, "ENTRY_GONE", pair)
            return
        if pend and pend["pair"] == pair:
            return
        stamp = dict(pair=pair, swap_at=snap["swap_at"], perp_at=snap["perp_at"])
        if pos and pos["pair"] == pair:
            reason = self.exit_reason(ts, snap, v, mode, pos)
            if reason == "LIQUIDATED":  # the venue does not wait for a second quote
                self.close(ts, snap, reason)
            elif reason:
                self.s["pending"] = dict(kind="EXIT", reason=reason, **stamp)
            return
        if pos or pend or mode != "OK" or self.s["halted"] or before_weekend(ts):
            return
        sig = self.signal(pair, snap, v)
        if sig:
            self.s["pending"] = dict(kind="ENTRY", side=sig["side"], **stamp)

    def legs(self, pos, snap, slip=0.0):
        """Executable value now: (swap PnL, perp PnL) in USD including booked payments."""
        k, s, p = slip / 1e4, snap["swap"], snap["perp"]
        if pos["side"] > 0:
            a = (s[0] * (1 - k) - pos["swap_px"]) * pos["qty"]
            b = (pos["perp_px"] - p[1] * (1 + k)) * pos["qty"]
        else:
            a = (pos["swap_px"] - s[1] * (1 + k)) * pos["qty"]
            b = (p[0] * (1 - k) - pos["perp_px"]) * pos["qty"]
        return a + pos["funding_swap"], b + pos["funding_perp"]

    def exit_reason(self, ts, snap, v, mode, pos):
        c, legs = self.cfg, self.legs(pos, snap, self.cfg["slip_bps"])
        # Maintenance = half the initial margin at the swap's 5x cap; each leg stands alone.
        maintenance = pos["leg_usd"] / 5 / 2
        if any(pos["margin"] + x <= maintenance for x in legs):
            return "LIQUIDATED"
        if "SWAP_PAYMENT_UNKNOWN" in pos["flags"]:
            return "DATA_GAP"
        net = sum(legs)
        if net <= -c["stop_bps"] / 1e4 * pos["leg_usd"]:
            return "STOP"
        if mode == "ROLL":
            return "PERP_ROLL"
        if before_weekend(ts):
            return "WEEKEND"
        if ts - pos["opened"] >= c["max_hold_h"] * HOUR:
            return "MAX_HOLD"
        if v["epoch"] == pos["epoch"] and pos["side"] * (v["adj"] - pos["base"]) <= c["converged_bps"] and net > 0:
            return "CONVERGED"
        return None

    def open(self, ts, pair, snap, v, sig):
        c, k = self.cfg, self.cfg["slip_bps"] / 1e4
        s, p, side = snap["swap"], snap["perp"], sig["side"]
        swap_px = s[1] * (1 + k) if side > 0 else s[0] * (1 - k)
        perp_px = p[0] * (1 - k) if side > 0 else p[1] * (1 + k)
        margin = c["leg_usd"] / c["leverage"]
        if 2 * margin > self.s["cash"]:
            self.event(ts, "NO_MARGIN", pair)
            return
        self.s["pos"] = dict(pair=pair, side=side, opened=ts, qty=c["leg_usd"] / swap_px, swap_px=swap_px,
                             perp_px=perp_px, leg_usd=c["leg_usd"], margin=margin, base=v["base"],
                             epoch=v["epoch"], expected_bps=sig["net"], funding_swap=0.0,
                             funding_perp=0.0, flags=[],
                             entry_cost=((s[1] - s[0]) + (p[1] - p[0])) / 2 * c["leg_usd"] / swap_px
                             + 2 * k * c["leg_usd"])
        self.event(ts, "OPEN", pair, side=side, swap=swap_px, perp=perp_px, expected_bps=sig["net"])

    def close(self, ts, snap, reason):
        pos, c = self.s["pos"], self.cfg
        a, b = self.legs(pos, snap, c["slip_bps"])
        if reason == "LIQUIDATED":  # penalty on the leg that ran out of margin
            low = pos["leg_usd"] / 10
            hit = 0.005 * pos["leg_usd"]
            a, b = (a - hit if pos["margin"] + a <= low else a), (b - hit if pos["margin"] + b <= low else b)
        s, p = snap["swap"], snap["perp"]
        cost = pos["entry_cost"] + ((s[1] - s[0]) + (p[1] - p[0])) / 2 * pos["qty"] + 2 * c["slip_bps"] / 1e4 * pos["leg_usd"]
        funding = pos["funding_swap"] + pos["funding_perp"]
        self.s["closed"].append(dict(pair=pos["pair"], side=pos["side"], opened=pos["opened"], closed=ts,
                                     net=a + b, price=a + b - funding, funding=funding, cost=cost, reason=reason,
                                     expected_bps=pos["expected_bps"], flags=sorted(set(pos["flags"]))))
        self.s["cash"] += a + b
        self.s["pos"] = None
        self.event(ts, "CLOSE", pos["pair"], net=a + b, reason=reason)
        if self.s["cash"] <= c["balance"] * (1 - c["halt_loss"]):
            self.s["halted"] = True
            self.event(ts, "HALTED", pos["pair"], cash=self.s["cash"])


# ---- storage ----
SCHEMA = """
create table if not exists obs(pair text, ts real, status text, gap real, adj real, epoch integer,
  carry real, base real, sigma real, raw text, primary key(pair, ts));
create table if not exists events(id integer primary key, ts real, kind text, pair text, data text);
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
        saved = self.get("config")
        want = {**CONFIG, **(cfg or {})}
        if saved and saved != want:
            raise SystemExit("Ayarlar bu veritabanindaki donemle farkli. Yeni donem icin --db ile yeni dosya ver.")
        d = Desk(cfg, self.get("state"))
        for pair in PAIRS:
            m = d.s["pairs"].get(pair)
            if m:
                last = self.db.execute("select max(ts) from obs where pair=?", (pair,)).fetchone()[0] or 0
                d.hist[pair] = self.db.execute(
                    "select ts, adj from obs where pair=? and status='OK' and epoch=? and ts>=? order by ts",
                    (pair, m["epoch"], last - want["window_h"] * HOUR)).fetchall()
        return d

    def save(self, ts, desk, rows):
        with self.db:
            self.db.executemany("insert or replace into obs values(?,?,?,?,?,?,?,?,?,?)", rows)
            self.db.executemany("insert into events(ts,kind,pair,data) values(?,?,?,?)",
                                [(e["ts"], e["kind"], e["pair"], json.dumps(e)) for e in desk.events])
            for k, v in (("state", desk.s), ("config", desk.cfg), ("heartbeat", dict(ts=ts, pid=os.getpid()))):
                self.db.execute("insert or replace into kv values(?,?)", (k, json.dumps(v)))
        out, desk.events = desk.events, []
        return out


def step(store, desk, obj, ts):
    rows = []
    for pair in PAIRS:
        snap = snapshot(obj, pair, desk.cfg["leg_usd"])
        status, v = desk.observe(ts, pair, snap)
        rows.append((pair, ts, status, v.get("gap"), v.get("adj"), v.get("epoch"), v.get("carry"),
                     v.get("base"), v.get("sigma"), json.dumps(snap)))
    return rows, store.save(ts, desk, rows)


# ---- report ----
def report(store):
    st, now = store.get("state"), time.time()
    if not st:
        return "Henuz kayit yok."
    ts = [r[0] for r in store.db.execute("select distinct ts from obs order by ts")]
    down = sum(b - a for a, b in zip(ts, ts[1:]) if b - a > 600)
    days, done = (ts[-1] - ts[0]) / 86400, st["closed"]
    net, cost = sum(t["net"] for t in done), sum(t["cost"] for t in done)
    best = sum(sorted((t["net"] for t in done), reverse=True)[:3])
    checks = [
        ("en az 30 gun", days >= 30, "%.1f gun" % days),
        ("en az 40 kapanmis islem", len(done) >= 40, str(len(done))),
        ("net pozitif", net > 0, "%.2f $" % net),
        ("maliyet 2 katiyken de pozitif", net - cost > 0, "%.2f $" % (net - cost)),
        ("en iyi 3 islem netin yarisindan az", net > 0 and best < net / 2, "%.2f $" % best),
        ("tasfiye yok", not any(t["reason"] == "LIQUIDATED" or "PERP_LIQUIDATION_WHILE_SWAP_CLOSED" in t["flags"] for t in done), ""),
        ("bilinmeyen odeme yok", not any(t["flags"] for t in done), ""),
        ("kesinti en cok %5", days > 0 and down <= 0.05 * (ts[-1] - ts[0]), "%.1f saat" % (down / HOUR)),
    ]
    out = ["PAPER - simule sonuc. Fiyatlar gercek ama gosterge niteliginde; gercek emir yok.",
           "Son kayit %.0f dk once | sanal bakiye %.2f $ | islem %d%s" % (
               (now - ts[-1]) / 60, st["cash"], len(done), " | DURDURULDU (zarar siniri)" if st["halted"] else ""), ""]
    for pair in PAIRS:
        r = store.db.execute("select status,gap,adj,base,sigma from obs where pair=? order by ts desc limit 1", (pair,)).fetchone()
        n, lo, hi = store.db.execute("select count(*),min(ts),max(ts) from obs where pair=? and status='OK' and epoch=?",
                                     (pair, st["pairs"].get(pair, {}).get("epoch", 0))).fetchone()
        if not r or r[1] is None:
            out.append("%-6s veri yok" % pair)
        elif r[3] is None:
            out.append("%-6s %-8s ham fark %6.1f bp | normal seviye ogreniliyor: %.0f/48 saat, %d kayit" % (
                pair, r[0], r[1], (hi - lo) / HOUR if n else 0, n))
        else:
            out.append("%-6s %-8s ham fark %6.1f bp | normalden sapma %+.1f bp (olagan oynama %.1f)" % (
                pair, r[0], r[1], r[2] - r[3], r[4]))
    if st["pos"]:
        p = st["pos"]
        out += ["", "Acik: %s, %s, %.1f saat" % (p["pair"], "swap long / perp short" if p["side"] > 0 else "swap short / perp long",
                                               (ts[-1] - p["opened"]) / HOUR)]
    out += ["", "Gercek para icin degerlendirme sartlari:"]
    out += ["  [%s] %s %s" % ("x" if ok else " ", name, "(%s)" % val if val else "") for name, ok, val in checks]
    return "\n".join(out)


def run(store, minutes=None):
    beat = store.get("heartbeat")
    if beat and beat["pid"] != os.getpid() and time.time() - beat["ts"] < 150:
        raise SystemExit("Bu veritabaninda zaten bir kayit calisiyor.")
    desk, end = store.desk(), None if minutes is None else time.time() + minutes * 60
    while True:
        t0 = time.time()
        try:
            obj = fetch()
            rows, events = step(store, desk, obj, time.time())
            print(time.strftime("%H:%M:%S"), " ".join("%s:%s:%s" % (
                r[0], r[2], "-" if r[3] is None else "%.1f" % r[3]) for r in rows), flush=True)
            for e in events:
                print("  PAPER", json.dumps(e), flush=True)
        except (OSError, ValueError) as ex:  # network or bad answer: nothing is recorded for this round
            print(time.strftime("%H:%M:%S"), "okuma hatasi:", type(ex).__name__, flush=True)
        if end is not None and time.time() + desk.cfg["poll_s"] > end:
            return
        time.sleep(max(5, desk.cfg["poll_s"] - (time.time() - t0)))


def main(argv=None):
    a = argparse.ArgumentParser(description="Variational swap/perp fiyat farki - PAPER")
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
