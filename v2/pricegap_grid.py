"""Price GAP adaptive grid (V3 phase D, strategy B). PAPER research library; OFF.

Nothing in the desk or the V2 runtime calls this module: it runs only from tests or an
offline replay tool, and it never places, signs or sends anything.

Data contract: a time-ordered stream of SYNCHRONIZED executable order-book snapshots of
ONE pair (venue X, venue Y, same verified underlying):

    dict(ts=<decision time s>, books={venue: dict(bids=[(px, qty)...] best first,
                                                  asks=[...], received=<s>, ts=<venue s>,
                                                  kind="executable_l2")})

and a provenance label. Only "RECORDED_SYNCHRONIZED_L2" may yield performance figures;
anything else (MOCK fixtures included) is executed for testing but its result is
labelled and its status is INSUFFICIENT_EVIDENCE.

Rules
  validity   a snapshot is used only if both books are executable L2, non-empty, not
             crossed, each no older than max_book_age_s at the snapshot time and the two
             within max_leg_skew_s of each other (fail-closed: no decision on it)
  gap        executable: direction LX (long X, short Y) enters at ln(Y.bid / X.ask) and
             exits at ln(Y.ask / X.bid); LY mirrored. Never mids, marks or closes.
  levels     from the valid snapshots of the last `history_s` (7 d) strictly BEFORE the
             decision: quantiles of the entry gap per direction, min / max reported;
             fewer than min_history_points or coverage below min_coverage ->
             INSUFFICIENT_HISTORY (no entry)
  tranches   one per level, each its own id, qty, fills, fees, slippage, PnL and exit
  capital    fixed USDC notional per tranche leg; margin of open tranches <= capital x
             (1 - reserve_frac); max_open_tranches
  execution  decision on snapshot i; leg 1 fills on the first snapshot at or after
             t + latency(leg 1 venue), leg 2 at or after leg-1 fill + latency(venue 2);
             each a depth walk with taker fee. Leg 2 is capped at leg 1's quantity; a
             partial leg 2 unwinds leg 1's excess at once; leg 2 nothing or later than
             max_unhedged_s -> LEG_RECOVERY (leg 1 unwound), never a win
  exits      per tranche only: close both legs when the depth-walked exit value minus
             all four fees >= net_target_usd (STRATEGY_EXIT); STOP when the gap moved
             against the tranche past stop_bp beyond its 7-day extreme; TIME after
             max_hold_s. Exit fills follow the same latency rules.
"""
import bisect
import math
from dataclasses import dataclass, field

RECORDED = "RECORDED_SYNCHRONIZED_L2"
INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"
INSUFFICIENT_HISTORY = "INSUFFICIENT_HISTORY"
EXECUTABLE = ("executable_l2", "executable_bbo")


@dataclass
class GridConfig:
    venue_x: str
    venue_y: str
    tranche_usdc: float = 1000.0
    capital_usdc: float = 10000.0
    reserve_frac: float = 0.30
    leverage: float = 3.0
    quantiles: tuple = (0.80, 0.90, 0.97)
    net_target_usd: float = 0.50
    stop_bp: float = 25.0
    max_hold_s: float = 6 * 3600
    max_open_tranches: int = 3
    fee: dict = field(default_factory=dict)          # venue -> taker fee fraction
    latency_s: dict = field(default_factory=dict)    # venue -> order delay s
    max_book_age_s: float = 5.0
    max_leg_skew_s: float = 2.0
    max_unhedged_s: float = 5.0
    history_s: float = 7 * 86400
    min_history_points: int = 500
    min_coverage: float = 0.9
    sample_every_s: float = 60.0
    level_refresh_s: float = 3600.0      # levels recomputed hourly from data before then

    def margin_cap(self):
        return self.capital_usdc * (1 - self.reserve_frac)

    def tranche_margin(self):
        return 2 * self.tranche_usdc / self.leverage


# ------------------------------------------------------------------------ book helpers
def snapshot_reason(snap, cfg):
    """None when the snapshot can carry a decision, else why not (fail-closed)."""
    books = snap.get("books") or {}
    t = snap.get("ts")
    times = []
    for v in (cfg.venue_x, cfg.venue_y):
        b = books.get(v)
        if not b:
            return "BOOK_MISSING %s" % v
        if b.get("kind") not in EXECUTABLE:
            return "PRICE_SOURCE_NOT_EXECUTABLE %s (%s)" % (v, b.get("kind"))
        if not b.get("bids") or not b.get("asks"):
            return "BOOK_EMPTY %s" % v
        if b["bids"][0][0] >= b["asks"][0][0]:
            return "BOOK_CROSSED %s" % v
        rec = b.get("received")
        if not isinstance(rec, (int, float)) or t is None:
            return "BOOK_TIME_UNKNOWN %s" % v
        if rec > t + 1e-9:
            return "BOOK_FROM_FUTURE %s" % v
        if t - rec > cfg.max_book_age_s:
            return "BOOK_STALE %s" % v
        times.append(rec)
    if abs(times[0] - times[1]) > cfg.max_leg_skew_s:
        return "UNSYNCHRONIZED_BOOKS"
    return None


def walk(levels, qty):
    """(filled qty, average price) of a taker order walking `levels` (best first)."""
    left, cost = qty, 0.0
    for px, q in levels:
        take = min(left, q)
        cost += take * px
        left -= take
        if left <= 1e-12:
            break
    got = qty - max(left, 0.0)
    return (got, cost / got) if got > 1e-12 else (0.0, None)


def entry_gap(snap, long_v, short_v):
    b = snap["books"]
    return math.log(b[short_v]["bids"][0][0] / b[long_v]["asks"][0][0])


def exit_gap(snap, long_v, short_v):
    b = snap["books"]
    return math.log(b[short_v]["asks"][0][0] / b[long_v]["bids"][0][0])


def mid(b):
    return (b["bids"][0][0] + b["asks"][0][0]) / 2


# ------------------------------------------------------------------------ levels
def levels_from_history(history, cfg, long_v, short_v, until):
    """Entry levels for one direction from valid snapshots in [until - history_s, until)
    (strictly before the decision). Returns dict(levels, min, max, n) or
    dict(status=INSUFFICIENT_HISTORY, ...)."""
    lo = until - cfg.history_s
    xs = [entry_gap(s, long_v, short_v) for s in history
          if lo <= s["ts"] < until and snapshot_reason(s, cfg) is None]
    expected = cfg.history_s / cfg.sample_every_s
    if len(xs) < cfg.min_history_points or len(xs) < cfg.min_coverage * expected:
        return dict(status=INSUFFICIENT_HISTORY, n=len(xs), expected=int(expected))
    xs.sort()
    q = [xs[min(len(xs) - 1, int(p * (len(xs) - 1)))] for p in cfg.quantiles]
    # Cost floor: entering at gap g and leaving at the typical exit gap e earns about
    # (g - e) x notional; it must pay four taker fees and the net target. A quantile
    # below that floor is lifted to it (a top-decile gap that cannot pay its costs is
    # not a level); levels stay strictly increasing by at least one MAD (>= 1 bp).
    exits = sorted(exit_gap(s, long_v, short_v) for s in history
                   if lo <= s["ts"] < until and snapshot_reason(s, cfg) is None)
    typical_exit = exits[len(exits) // 2]
    fees = 2 * (cfg.fee.get(long_v, 0.0) + cfg.fee.get(short_v, 0.0))
    floor = typical_exit + fees + cfg.net_target_usd / cfg.tranche_usdc
    med = xs[len(xs) // 2]
    step = max(sorted(abs(x - med) for x in xs)[len(xs) // 2] * 1.4826, 1e-4)
    levels, last = [], None
    for x in q:
        v = max(x, floor if last is None else last + step)
        levels.append(v)
        last = v
    return dict(status="OK", levels=levels, quantile_levels=q, cost_floor=floor,
                typical_exit=typical_exit, min=xs[0], max=xs[-1], n=len(xs))


# ------------------------------------------------------------------------ tranches
@dataclass
class Tranche:
    tranche_id: str
    level_index: int
    level_gap: float
    long_v: str
    short_v: str
    decided_at: float
    qty: float = 0.0
    fills: list = field(default_factory=list)
    unwinds: list = field(default_factory=list)
    fees: float = 0.0
    slippage: float = 0.0
    price_pnl: float = 0.0
    status: str = "OPENING"
    outcome: str = None
    hedge_gap_s: float = None
    closed_at: float = None
    exit_reason: str = None
    entry_gap: float = None
    stop_gap: float = None
    entry: dict = None

    @property
    def net(self):
        return self.price_pnl - self.fees

    @property
    def is_win(self):
        return self.outcome == "STRATEGY_EXIT" and self.net > 0


class Grid:
    """Event-driven simulation over a synchronized snapshot stream (one pair)."""

    def __init__(self, cfg, stream, provenance):
        self.cfg, self.stream, self.provenance = cfg, stream, provenance
        self.times = [s["ts"] for s in stream]
        self.tranches, self.rejections = [], {}
        self.seq = 0
        self._levels, self.level_log = {}, []

    # -- helpers -----------------------------------------------------------------------
    def after(self, t):
        """Index of the first valid snapshot at or after time t, or None."""
        i = bisect.bisect_left(self.times, t)
        while i < len(self.stream):
            if snapshot_reason(self.stream[i], self.cfg) is None:
                return i
            i += 1
        return None

    def fill(self, tr, venue, side, qty, t, role):
        """A taker fill on the first valid snapshot at or after `t`; returns
        (qty, price, time) or (0, None, time or None)."""
        i = self.after(t)
        if i is None:
            return 0.0, None, None
        s = self.stream[i]
        b = s["books"][venue]
        got, px = walk(b["asks"] if side == "buy" else b["bids"], qty)
        if got:
            fee = got * px * self.cfg.fee.get(venue, 0.0)
            slip = got * abs(px - mid(b))
            tr.fees += fee
            tr.slippage += slip
            tr.fills.append(dict(role=role, venue=venue, side=side, qty=got, px=px,
                                 at=s["ts"], fee=fee, slippage=slip))
        return got, px, s["ts"]

    def open_margin(self):
        return sum(self.cfg.tranche_margin() for t in self.tranches if t.status == "OPEN")

    # -- entry ---------------------------------------------------------------------------
    def enter(self, i, idx, level, long_v, short_v, stop_gap):
        cfg, s = self.cfg, self.stream[i]
        self.seq += 1
        tr = Tranche("T%04d" % self.seq, idx, level, long_v, short_v, s["ts"],
                     entry_gap=entry_gap(s, long_v, short_v), stop_gap=stop_gap)
        self.tranches.append(tr)
        price = mid(s["books"][long_v])
        target = cfg.tranche_usdc / price
        q1, p1, t1 = self.fill(tr, long_v, "buy", target, s["ts"] + cfg.latency_s.get(long_v, 0),
                               "entry_long")
        if not q1:
            self.tranches.remove(tr)              # nothing filled: not a trade
            self.reject("ENTRY_NO_FILL")
            return
        q2, p2, t2 = self.fill(tr, short_v, "sell", q1, t1 + cfg.latency_s.get(short_v, 0),
                               "entry_short")
        if q2 and t2 - t1 > cfg.max_unhedged_s:
            # the hedge would come too late: in a real flow it is not sent; undo the
            # booked leg-2 fill and treat it as not filled
            last = tr.fills.pop()
            tr.fees -= last["fee"]
            tr.slippage -= last["slippage"]
            q2 = 0.0
            tr.exit_reason = "HEDGE_TIMEOUT"
        if not q2:
            self.unwind(tr, long_v, "sell", q1, p1, t2 if t2 is not None else t1)
            tr.status, tr.outcome = "CLOSED", "LEG_RECOVERY"
            tr.exit_reason = tr.exit_reason or "SECOND_LEG_NO_FILL"
            tr.closed_at = tr.unwinds[-1]["at"] if tr.unwinds else t1
            return
        if q2 < q1 - 1e-12:
            self.unwind(tr, long_v, "sell", q1 - q2, p1, t2)
        tr.qty = q2
        tr.entry = dict(long=p1, short=p2)
        tr.hedge_gap_s = t2 - t1
        tr.status = "OPEN"

    def unwind(self, tr, venue, side, qty, entry_px, t):
        q, px, at = self.fill(tr, venue, side, qty, t, "unwind")
        if q:
            pnl = q * (px - entry_px) * (1 if side == "sell" else -1)
            tr.price_pnl += pnl
            tr.unwinds.append(dict(venue=venue, qty=q, px=px, pnl=pnl, at=at))
        if q < qty - 1e-12:
            tr.unwinds.append(dict(venue=venue, qty=qty - q, px=None, pnl=None, at=at,
                                   note="UNWIND_INCOMPLETE: residual exposure"))

    # -- exit ----------------------------------------------------------------------------
    def exit_value(self, tr, s):
        b = s["books"]
        ql, pl = walk(b[tr.long_v]["bids"], tr.qty)
        qs, ps = walk(b[tr.short_v]["asks"], tr.qty)
        if ql < tr.qty - 1e-12 or qs < tr.qty - 1e-12:
            return None
        pnl = tr.qty * (pl - tr.entry["long"]) + tr.qty * (tr.entry["short"] - ps)
        fees = tr.qty * (pl * self.cfg.fee.get(tr.long_v, 0) + ps * self.cfg.fee.get(
            tr.short_v, 0))
        return pnl - fees - tr.fees

    def close(self, tr, s, why, outcome):
        cfg = self.cfg
        before = tr.price_pnl
        ql, pl, tl = self.fill(tr, tr.long_v, "sell", tr.qty, s["ts"] + cfg.latency_s.get(
            tr.long_v, 0), "exit_long")
        qs, ps, ts_ = self.fill(tr, tr.short_v, "buy", tr.qty, (tl or s["ts"]) +
                               cfg.latency_s.get(tr.short_v, 0), "exit_short")
        if ql:
            tr.price_pnl += ql * (pl - tr.entry["long"])
        if qs:
            tr.price_pnl += qs * (tr.entry["short"] - ps)
        if ql < tr.qty - 1e-12 or qs < tr.qty - 1e-12:
            tr.status = "EXIT_INCOMPLETE"       # visible, never silently closed
            tr.exit_reason = why + " (exit incomplete)"
            return
        tr.status, tr.outcome, tr.exit_reason = "CLOSED", outcome, why
        tr.closed_at = ts_
        tr.exit_price_pnl = tr.price_pnl - before

    # -- run -----------------------------------------------------------------------------
    def reject(self, why):
        self.rejections[why] = self.rejections.get(why, 0) + 1

    def run(self):
        cfg = self.cfg
        for i, s in enumerate(self.stream):
            why = snapshot_reason(s, cfg)
            if why:
                self.reject(why.split(" ")[0])
                continue
            for tr in [t for t in self.tranches if t.status == "OPEN"]:
                val = self.exit_value(tr, s)
                adverse = entry_gap(s, tr.long_v, tr.short_v)
                if val is not None and val >= cfg.net_target_usd:
                    self.close(tr, s, "NET_TARGET", "STRATEGY_EXIT")
                elif adverse > tr.stop_gap:
                    self.close(tr, s, "STOP", "RISK_EXIT")
                elif s["ts"] - tr.decided_at > cfg.max_hold_s:
                    self.close(tr, s, "TIME", "RISK_EXIT")
            for long_v, short_v in ((cfg.venue_x, cfg.venue_y), (cfg.venue_y, cfg.venue_x)):
                lv = self.levels(i, long_v, short_v)
                if lv.get("status") != "OK":
                    self.reject(INSUFFICIENT_HISTORY)
                    continue
                g = entry_gap(s, long_v, short_v)
                for idx, level in enumerate(lv["levels"]):
                    taken = any(t.level_index == idx and t.long_v == long_v and
                                t.status in ("OPEN", "OPENING", "EXIT_INCOMPLETE")
                                for t in self.tranches)
                    if g < level or taken:
                        continue
                    if sum(t.status == "OPEN" for t in self.tranches) >= cfg.max_open_tranches:
                        self.reject("MAX_OPEN_TRANCHES")
                        continue
                    if self.open_margin() + cfg.tranche_margin() > cfg.margin_cap() + 1e-9:
                        self.reject("RESERVE_CAPITAL")
                        continue
                    self.enter(i, idx, level, long_v, short_v,
                               lv["max"] + cfg.stop_bp / 1e4)
        return self.result()

    def levels(self, i, long_v, short_v):
        """Levels for one direction, recomputed every level_refresh_s from the
        snapshots strictly before the refresh time (never the current or later ones)."""
        t = self.stream[i]["ts"]
        key = (long_v, short_v)
        cached = self._levels.get(key)
        if cached is None or t - cached[0] >= self.cfg.level_refresh_s:
            j = bisect.bisect_left(self.times, t)
            lv = levels_from_history(self.stream[:j], self.cfg, long_v, short_v, t)
            lv["computed_at"] = t
            self._levels[key] = (t, lv)
            self.level_log.append(dict(direction="%s>%s" % key, at=t,
                                       **{k: v for k, v in lv.items()
                                          if k in ("status", "n", "min", "max", "levels",
                                                   "cost_floor", "quantile_levels")}))
        return self._levels[key][1]

    def result(self):
        closed = [t for t in self.tranches if t.status == "CLOSED"]
        two_leg = [t for t in closed if t.outcome != "LEG_RECOVERY"]
        rec = [t for t in closed if t.outcome == "LEG_RECOVERY"]
        attempts = len(self.tranches)
        out = dict(
            provenance=self.provenance,
            status="OK" if self.provenance == RECORDED else INSUFFICIENT_EVIDENCE,
            label=("RECORDED synchronized L2 replay" if self.provenance == RECORDED else
                   "NOT A BACKTEST: %s data; mechanics only" % self.provenance),
            tranches=[dict(id=t.tranche_id, level=t.level_index, long=t.long_v,
                           short=t.short_v, qty=t.qty, status=t.status, outcome=t.outcome,
                           exit_reason=t.exit_reason, fees=t.fees, slippage=t.slippage,
                           price_pnl=t.price_pnl, net=t.net, hedge_gap_s=t.hedge_gap_s,
                           fills=t.fills, unwinds=t.unwinds) for t in self.tranches],
            rejections=dict(self.rejections), level_log=self.level_log[-50:],
            counts=dict(attempts=attempts, two_leg_closed=len(two_leg),
                        leg_recovery=len(rec),
                        open=sum(t.status in ("OPEN", "EXIT_INCOMPLETE")
                                 for t in self.tranches)),
            two_leg_fill_rate=(len(two_leg) + sum(t.status == "OPEN" for t in self.tranches))
            / attempts if attempts else None,
        )
        if self.provenance == RECORDED and two_leg:
            nets = [t.net for t in two_leg]
            gains = sum(n for n in nets if n > 0)
            losses = -sum(n for n in nets if n < 0)
            cum = peak = mdd = 0.0
            for t in sorted(two_leg, key=lambda t: t.closed_at):
                cum += t.net
                peak = max(peak, cum)
                mdd = min(mdd, cum - peak)
            out["metrics"] = dict(
                expectancy=sum(nets) / len(nets), total_net=sum(nets),
                profit_factor=gains / losses if losses else None, max_drawdown=mdd,
                recovery_net=sum(t.net for t in rec),
                fees_to_gross=sum(t.fees for t in two_leg) / max(
                    1e-12, sum(abs(t.price_pnl) for t in two_leg)),
                net_bp_per_notional=sum(nets) / (len(nets) * self.cfg.tranche_usdc) * 1e4)
        else:
            out["metrics"] = INSUFFICIENT_EVIDENCE
        return out


def backtest(stream, cfg, provenance):
    """The only entry point: runs the grid and labels the result by provenance."""
    if not stream:
        return dict(status=INSUFFICIENT_EVIDENCE, provenance=provenance,
                    label="no synchronized L2 history", metrics=INSUFFICIENT_EVIDENCE)
    return Grid(cfg, sorted(stream, key=lambda s: s["ts"]), provenance).run()
