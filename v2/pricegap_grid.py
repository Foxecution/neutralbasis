"""Price GAP adaptive grid (V3 phase D, strategy B). PAPER research library; OFF.

Nothing in the desk or the V2 runtime calls this module: it runs only from tests or an
offline replay tool, and it never places, signs or sends anything.

Data contract: a time-ordered stream of SYNCHRONIZED executable order-book snapshots of
ONE pair (venue X, venue Y, same verified underlying):

    dict(ts=<decision time s>, books={venue: dict(bids=[(px, qty)...] best first,
                                                  asks=[...], received=<s>, ts=<venue s>,
                                                  kind="executable_l2")})

optionally interleaved with SETTLED funding events supplied by the caller

    dict(ts=<s>, kind="funding", venue=<v>, rate=<fraction of notional a LONG pays>,
         px=<price the notional is valued at>)

(the grid does not interpret venue funding conventions; an event without `px` is not
booked: FUNDING_UNVALUED), and a provenance label. Only "RECORDED_SYNCHRONIZED_L2" may
yield performance figures; anything else (MOCK fixtures included) is executed for testing
but labelled and its status is INSUFFICIENT_EVIDENCE.

Replay (strictly chronological, event-driven)
  One clock for every grid in a replay: stream items and order arrivals are merged in a
  single heap by time; at equal time a stream item comes before an order arrival. A grid
  only ever holds the books it has already received, so no decision and no fill can see a
  later snapshot. A stream that goes back in time is refused (STREAM_NOT_CHRONOLOGICAL).

  An order SENT at t ARRIVES at t + latency(venue) and fills there, on the latest book of
  that venue received at or before the arrival, if that book is executable, non-empty,
  not crossed and no older than max_book_age_s; otherwise it fills nothing.
  A book version's depth is consumed once: later orders on the same version walk what is
  left (a new snapshot of the venue restores it; the recorded market did not see us).

States (per tranche, independent)
  PENDING            decided; leg 1 (long) in flight
  PARTIALLY_FILLED   one leg filled, the other in flight, or a partial leg 2 whose
                     excess leg 1 is being unwound
  FILLED             both legs hedged at equal quantity
  EXITING            both closing orders in flight (sent together)
  EXIT_INCOMPLETE    a closing order filled short: the remaining legs, their margin and
                     their exposure are kept and re-sent until flat (exit_recovery)
  RECOVERY           leg 2 failed (nothing, or past max_unhedged_s: HEDGE_TIMEOUT): leg 1
                     is unwound, re-sent on every new book until flat
  CLOSED / CANCELLED terminal (CANCELLED: leg 1 filled nothing, never a trade)
  A recovery older than max_recovery_s is flagged STUCK (still retried, still visible).

Outcomes
  STRATEGY_EXIT (net target reached) and RISK_EXIT (STOP / TIME) are strategy results only
  when the exit completed on its first attempt. EXIT_RECOVERY (an exit that had to be
  recovered) and LEG_RECOVERY (one leg unwound) are never strategy results or wins.

Capital and exposure
  Every live state (PENDING .. RECOVERY) holds the tranche margin until CLOSED or
  CANCELLED: margin <= capital x (1 - reserve_frac); max_open_tranches counts live
  tranches. An optional ExposureBook shared by several grids enforces global limits per
  asset, per venue and per position (leg notional), reserved at the decision and released
  at the end; an unknown asset under an asset limit fails closed.

Costs (kept apart per tranche)
  fees / slippage / realized price PnL of the strategy fills (entry, exit) and of the
  recovery fills (unwind, exit_recovery); settled funding from supplied events.
  net = price_pnl_strategy + price_pnl_recovery + funding - fees_strategy - fees_recovery.
  Slippage is informational (already inside the fill prices).

Levels and exits: executable gaps only (LX enters at ln(Y.bid / X.ask), exits at
ln(Y.ask / X.bid)); quantile levels from the last `history_s` strictly before the refresh,
lifted to a cost floor; exit when the depth-walked exit value minus all costs reaches
net_target_usd, STOP past stop_bp beyond the 7-day extreme, TIME after max_hold_s.
"""
import heapq
import itertools
import math
from collections import deque
from dataclasses import dataclass, field

RECORDED = "RECORDED_SYNCHRONIZED_L2"
INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"
INSUFFICIENT_HISTORY = "INSUFFICIENT_HISTORY"
EXECUTABLE = ("executable_l2", "executable_bbo")
EPS = 1e-12
# Every fill here is a PAPER simulation: a depth walk on an OBSERVED (recorded or MOCK)
# book. It is never an order, an execution or a trade on a venue, and is labelled so in
# every fill, tranche, result and metric.
SIMULATED_EXECUTION = "SIMULATED_PAPER_FILL"
FILL_BASIS = "DEPTH_WALK_ON_OBSERVED_BOOK"
SIMULATION_NOTE = ("simulated fills on observed books; not exchange executions (queue "
                   "position, hidden liquidity, other traders and venue rejections are "
                   "not modelled)")

PENDING, PARTIALLY_FILLED, FILLED = "PENDING", "PARTIALLY_FILLED", "FILLED"
EXITING, EXIT_INCOMPLETE, RECOVERY = "EXITING", "EXIT_INCOMPLETE", "RECOVERY"
CLOSED, CANCELLED = "CLOSED", "CANCELLED"
LIVE_STATES = (PENDING, PARTIALLY_FILLED, FILLED, EXITING, EXIT_INCOMPLETE, RECOVERY)

STRATEGY_EXIT, RISK_EXIT = "STRATEGY_EXIT", "RISK_EXIT"
EXIT_RECOVERY, LEG_RECOVERY = "EXIT_RECOVERY", "LEG_RECOVERY"
STRATEGY_OUTCOMES = (STRATEGY_EXIT, RISK_EXIT)
STRATEGY_ROLES = ("entry_long", "entry_short", "exit_long", "exit_short")
RECOVERY_ROLES = ("unwind", "exit_recovery")


@dataclass
class GridConfig:
    venue_x: str
    venue_y: str
    asset: str = None                    # underlying, for global exposure limits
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
    max_recovery_s: float = 600.0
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
def book_reason(b, now, max_age_s):
    """None when book `b` is executable at time `now`, else why not (fail-closed)."""
    if not b:
        return "BOOK_MISSING"
    if b.get("kind") not in EXECUTABLE:
        return "PRICE_SOURCE_NOT_EXECUTABLE"
    if not b.get("bids") or not b.get("asks"):
        return "BOOK_EMPTY"
    if b["bids"][0][0] >= b["asks"][0][0]:
        return "BOOK_CROSSED"
    rec = b.get("received")
    if not isinstance(rec, (int, float)) or now is None:
        return "BOOK_TIME_UNKNOWN"
    if rec > now + 1e-9:
        return "BOOK_FROM_FUTURE"
    if now - rec > max_age_s:
        return "BOOK_STALE"
    return None


def snapshot_reason(snap, cfg):
    """None when the snapshot can carry a decision, else why not (fail-closed)."""
    books = snap.get("books") or {}
    t = snap.get("ts")
    times = []
    for v in (cfg.venue_x, cfg.venue_y):
        b = books.get(v)
        why = book_reason(b, t, cfg.max_book_age_s)
        if why == "PRICE_SOURCE_NOT_EXECUTABLE":
            return "%s %s (%s)" % (why, v, b.get("kind"))
        if why:
            return "%s %s" % (why, v)
        times.append(b["received"])
    if abs(times[0] - times[1]) > cfg.max_leg_skew_s:
        return "UNSYNCHRONIZED_BOOKS"
    return None


def walk(levels, qty, used=None):
    """(filled qty, average price, takes) of a taker order walking `levels` (best first),
    minus what `used` (level index -> qty) already consumed of this book version."""
    used = used or {}
    left, cost, takes = qty, 0.0, []
    for k, (px, q) in enumerate(levels):
        avail = q - used.get(k, 0.0)
        if avail <= EPS:
            continue
        take = min(left, avail)
        cost += take * px
        left -= take
        takes.append((k, take))
        if left <= EPS:
            break
    got = qty - max(left, 0.0)
    return (got, cost / got, takes) if got > EPS else (0.0, None, [])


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
    valid = [s for s in history if lo <= s["ts"] < until and snapshot_reason(s, cfg) is None]
    xs = [entry_gap(s, long_v, short_v) for s in valid]
    expected = cfg.history_s / cfg.sample_every_s
    if len(xs) < cfg.min_history_points or len(xs) < cfg.min_coverage * expected:
        return dict(status=INSUFFICIENT_HISTORY, n=len(xs), expected=int(expected))
    xs.sort()
    q = [xs[min(len(xs) - 1, int(p * (len(xs) - 1)))] for p in cfg.quantiles]
    # Cost floor: entering at gap g and leaving at the typical exit gap e earns about
    # (g - e) x notional; it must pay four taker fees and the net target. A quantile
    # below that floor is lifted to it (a top-decile gap that cannot pay its costs is
    # not a level); levels stay strictly increasing by at least one MAD (>= 1 bp).
    exits = sorted(exit_gap(s, long_v, short_v) for s in valid)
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


# ------------------------------------------------------------------------ exposure
@dataclass
class ExposureLimits:
    max_asset_usd: float = None          # gross notional per underlying, all pairs
    max_venue_usd: float = None          # gross notional per venue, all assets
    max_position_usd: float = None       # notional of one leg of one tranche


class ExposureBook:
    """Global exposure shared by every grid of a replay. A reservation is the planned
    leg notional (tranche_usdc per leg), taken at the decision and released only when
    the tranche is CLOSED or CANCELLED, so a recovering or partially exited tranche
    keeps its exposure."""

    def __init__(self, limits):
        self.limits = limits
        self.res = {}                    # key -> (asset, {venue: usd})

    def asset_total(self, asset):
        return sum(sum(v.values()) for a, v in self.res.values() if a == asset)

    def venue_total(self, venue):
        return sum(v.get(venue, 0.0) for _, v in self.res.values())

    def check(self, asset, legs):
        L = self.limits
        if L.max_position_usd is not None and max(legs.values()) > L.max_position_usd + 1e-9:
            return "EXPOSURE_POSITION"
        if L.max_venue_usd is not None:
            for v, usd in legs.items():
                if self.venue_total(v) + usd > L.max_venue_usd + 1e-9:
                    return "EXPOSURE_VENUE"
        if L.max_asset_usd is not None:
            if asset is None:
                return "EXPOSURE_ASSET_UNKNOWN"
            if self.asset_total(asset) + sum(legs.values()) > L.max_asset_usd + 1e-9:
                return "EXPOSURE_ASSET"
        return None

    def reserve(self, key, asset, legs):
        self.res[key] = (asset, dict(legs))

    def release(self, key):
        self.res.pop(key, None)


# ------------------------------------------------------------------------ tranches
@dataclass
class Tranche:
    tranche_id: str
    level_index: int
    level_gap: float
    long_v: str
    short_v: str
    decided_at: float
    qty: float = 0.0                     # hedged quantity once FILLED
    fills: list = field(default_factory=list)
    status: str = PENDING
    outcome: str = None
    hedge_gap_s: float = None
    closed_at: float = None
    exit_reason: str = None
    entry_gap: float = None
    stop_gap: float = None
    history: list = field(default_factory=list)
    # leg -> [open qty, average entry price]
    legs: dict = field(default_factory=lambda: dict(long=[0.0, 0.0], short=[0.0, 0.0]))
    target: dict = None                  # leg quantities a recovery must bring them to
    inflight: int = 0
    exit_class: tuple = None             # (outcome, reason) of the exit decision
    recovering_since: float = None
    stuck: bool = False
    funding: float = 0.0
    funding_events: int = 0
    pnl: dict = field(default_factory=lambda: dict(strategy=0.0, recovery=0.0))
    fee_by: dict = field(default_factory=lambda: dict(strategy=0.0, recovery=0.0))
    slip_by: dict = field(default_factory=lambda: dict(strategy=0.0, recovery=0.0))

    @property
    def fees(self):
        return self.fee_by["strategy"] + self.fee_by["recovery"]

    @property
    def slippage(self):
        return self.slip_by["strategy"] + self.slip_by["recovery"]

    @property
    def price_pnl(self):
        return self.pnl["strategy"] + self.pnl["recovery"]

    @property
    def net(self):
        return self.price_pnl + self.funding - self.fees

    @property
    def is_win(self):
        return self.outcome == STRATEGY_EXIT and self.net > 0

    def remaining(self):
        return dict(long=self.legs["long"][0], short=self.legs["short"][0])

    def venue(self, leg):
        return self.long_v if leg == "long" else self.short_v


class Grid:
    """One pair. Run alone with run(), or with others on one clock with replay()."""

    def __init__(self, cfg, stream, provenance, exposure=None):
        self.cfg, self.stream, self.provenance = cfg, stream, provenance
        self.exposure = exposure
        self.tranches, self.rejections, self.trace = [], {}, []
        self.seq = 0
        self._levels, self.level_log = {}, []
        self.history = deque()            # valid snapshots already received
        self.books = {}                   # venue -> latest book received
        self.used = {}                    # venue -> {(side, level): qty} of that version
        self.funding_venues = set()
        self.last_ts = None
        self._send = None

    # -- plumbing ----------------------------------------------------------------------------
    def _bind(self, send):
        self._send = send

    def send(self, tr, leg, side, qty, role, t):
        venue = tr.venue(leg)
        tr.inflight += 1
        o = dict(tr=tr, leg=leg, venue=venue, side=side, qty=qty, role=role, sent=t)
        self._send(t + self.cfg.latency_s.get(venue, 0.0), self, o)
        self.log(t, "SEND", tr, role=role, venue=venue, qty=qty)

    def log(self, t, kind, tr=None, **kw):
        self.trace.append(dict(t=t, kind=kind, tranche=tr.tranche_id if tr else None, **kw))

    def set_status(self, tr, st, t):
        tr.status = st
        tr.history.append((t, st))
        self.log(t, "STATUS", tr, status=st)

    def reject(self, why):
        self.rejections[why] = self.rejections.get(why, 0) + 1

    def key(self, tr):
        return (id(self), tr.tranche_id)

    # -- capital -----------------------------------------------------------------------------
    def live(self):
        return [t for t in self.tranches if t.status in LIVE_STATES]

    def reserved_margin(self):
        return len(self.live()) * self.cfg.tranche_margin()

    def finish(self, tr, st, t, outcome=None, reason=None):
        self.set_status(tr, st, t)
        tr.outcome = outcome
        if reason:
            tr.exit_reason = reason
        tr.closed_at = t
        tr.target = None
        if self.exposure is not None:
            self.exposure.release(self.key(tr))

    # -- stream items ------------------------------------------------------------------------
    def on_item(self, s):
        t = s.get("ts")
        if self.last_ts is not None and t < self.last_ts:
            raise ValueError("STREAM_NOT_CHRONOLOGICAL: %s after %s" % (t, self.last_ts))
        self.last_ts = t
        if s.get("kind") == "funding":
            return self.on_funding(s)
        if "books" not in s:
            return self.reject("UNKNOWN_ITEM")
        for v, b in (s.get("books") or {}).items():
            if b is not None:
                self.books[v] = b
                self.used[v] = {}         # a new version of this venue's book
        self.retry_recoveries(t)
        why = snapshot_reason(s, self.cfg)
        if why:
            return self.reject(why.split(" ")[0])
        self.check_exits(s)
        self.check_entries(s)
        self.history.append(s)
        while self.history and self.history[0]["ts"] < t - self.cfg.history_s:
            self.history.popleft()

    def on_funding(self, e):
        v, rate, px = e.get("venue"), e.get("rate"), e.get("px")
        self.funding_venues.add(v)
        if not isinstance(rate, (int, float)) or not isinstance(px, (int, float)):
            return self.reject("FUNDING_UNVALUED")
        for tr in self.live():
            for leg, sign in (("long", -1.0), ("short", 1.0)):
                q = tr.legs[leg][0]
                if tr.venue(leg) == v and q > EPS:
                    amt = sign * rate * q * px
                    tr.funding += amt
                    tr.funding_events += 1
                    self.log(e["ts"], "FUNDING", tr, venue=v, amount=amt)

    # -- execution ---------------------------------------------------------------------------
    def execute(self, o, t):
        """Fill order `o` arriving at t on the latest book of its venue known at t."""
        tr, v, side, role, leg = o["tr"], o["venue"], o["side"], o["role"], o["leg"]
        b = self.books.get(v)
        why = book_reason(b, t, self.cfg.max_book_age_s)
        if why:
            self.log(t, "NO_FILL", tr, role=role, venue=v, why=why)
            return 0.0, why
        levels = "asks" if side == "buy" else "bids"
        used = self.used.setdefault(v, {})
        got, px, takes = walk(b[levels], o["qty"],
                              {k: q for (sd, k), q in used.items() if sd == levels})
        if not got:
            self.log(t, "NO_FILL", tr, role=role, venue=v, why="NO_DEPTH")
            return 0.0, "NO_DEPTH"
        for k, q in takes:
            used[(levels, k)] = used.get((levels, k), 0.0) + q
        bucket = "strategy" if role in STRATEGY_ROLES else "recovery"
        fee = got * px * self.cfg.fee.get(v, 0.0)
        slip = got * abs(px - mid(b))
        tr.fee_by[bucket] += fee
        tr.slip_by[bucket] += slip
        pos = tr.legs[leg]
        if (leg == "long") == (side == "buy"):            # opening
            pos[1] = (pos[0] * pos[1] + got * px) / (pos[0] + got)
            pos[0] += got
        else:                                              # reducing
            tr.pnl[bucket] += got * ((px - pos[1]) if leg == "long" else (pos[1] - px))
            pos[0] = max(0.0, pos[0] - got)
        tr.fills.append(dict(role=role, leg=leg, venue=v, side=side, qty=got, px=px,
                             sent=o["sent"], at=t, book_ts=b.get("received"), fee=fee,
                             slippage=slip, execution=SIMULATED_EXECUTION,
                             fill_basis=FILL_BASIS))
        self.log(t, "FILL", tr, role=role, venue=v, qty=got, px=px)
        return got, None

    def on_order(self, t, o):
        tr, role = o["tr"], o["role"]
        tr.inflight -= 1
        got, why = self.execute(o, t)
        if role == "entry_long":
            if not got:
                self.reject("ENTRY_NO_FILL")
                return self.finish(tr, CANCELLED, t, reason="ENTRY_NO_FILL: %s" % why)
            self.set_status(tr, PARTIALLY_FILLED, t)
            if self.cfg.latency_s.get(tr.short_v, 0.0) > self.cfg.max_unhedged_s:
                tr.exit_reason = "HEDGE_TIMEOUT"   # the hedge cannot arrive within the cap
                return self.start_recovery(tr, t, dict(long=0.0, short=0.0))
            return self.send(tr, "short", "sell", got, "entry_short", t)
        if role == "entry_short":
            if not got:
                tr.exit_reason = "SECOND_LEG_NO_FILL: %s" % why
                return self.start_recovery(tr, t, dict(long=0.0, short=0.0))
            tr.hedge_gap_s = t - next(f["at"] for f in tr.fills if f["role"] == "entry_long")
            if got < tr.legs["long"][0] - EPS:             # partial hedge: unwind excess
                tr.target = dict(long=got, short=got)
                tr.recovering_since = t
                return self.reconcile(tr, t, "unwind")
            return self.hedged(tr, t)
        if tr.inflight == 0:                               # exits and recoveries
            self.settle(tr, t)

    def hedged(self, tr, t):
        tr.qty = tr.legs["short"][0]
        tr.target = None
        tr.recovering_since = None
        self.set_status(tr, FILLED, t)

    def start_recovery(self, tr, t, target):
        tr.target = target
        tr.recovering_since = t
        self.set_status(tr, RECOVERY, t)
        self.reconcile(tr, t, "unwind")

    def reconcile(self, tr, t, role):
        """Send the closing orders that bring each leg down to tr.target."""
        for leg in ("long", "short"):
            excess = tr.legs[leg][0] - tr.target[leg]
            if excess > EPS:
                self.send(tr, leg, "sell" if leg == "long" else "buy", excess, role, t)

    def at_target(self, tr):
        return all(tr.legs[k][0] <= tr.target[k] + EPS for k in ("long", "short"))

    def settle(self, tr, t):
        """Every order of this tranche has arrived: decide its next state."""
        if tr.status == EXITING:
            if all(tr.legs[k][0] <= EPS for k in ("long", "short")):
                return self.finish(tr, CLOSED, t, *tr.exit_class)
            tr.target = dict(long=0.0, short=0.0)
            tr.recovering_since = t
            self.set_status(tr, EXIT_INCOMPLETE, t)
            return self.reconcile(tr, t, "exit_recovery")
        if not self.at_target(tr):
            return                        # re-sent on the next book (retry_recoveries)
        if tr.status == RECOVERY:
            return self.finish(tr, CLOSED, t, LEG_RECOVERY)
        if tr.status == EXIT_INCOMPLETE:
            return self.finish(tr, CLOSED, t, EXIT_RECOVERY,
                               "%s (exit recovered)" % tr.exit_class[1])
        if tr.status == PARTIALLY_FILLED:
            return self.hedged(tr, t)

    def retry_recoveries(self, t):
        for tr in self.live():
            if tr.target is None or tr.inflight or \
                    tr.status not in (RECOVERY, EXIT_INCOMPLETE, PARTIALLY_FILLED):
                continue
            if not tr.stuck and t - tr.recovering_since > self.cfg.max_recovery_s:
                tr.stuck = True
                self.log(t, "RECOVERY_STUCK", tr)
            self.reconcile(tr, t, "exit_recovery" if tr.status == EXIT_INCOMPLETE
                           else "unwind")

    # -- decisions ---------------------------------------------------------------------------
    def exit_value(self, tr, s):
        """Tranche net if both legs were closed now on the depth left in this book."""
        b = s["books"]
        (ql_, al), (qs_, as_) = tr.legs["long"], tr.legs["short"]
        ul = {k: q for (sd, k), q in self.used.get(tr.long_v, {}).items() if sd == "bids"}
        us = {k: q for (sd, k), q in self.used.get(tr.short_v, {}).items() if sd == "asks"}
        ql, pl, _ = walk(b[tr.long_v]["bids"], ql_, ul)
        qs, ps, _ = walk(b[tr.short_v]["asks"], qs_, us)
        if ql < ql_ - EPS or qs < qs_ - EPS:
            return None
        pnl = ql * (pl - al) + qs * (as_ - ps)
        fees = ql * pl * self.cfg.fee.get(tr.long_v, 0) + qs * ps * self.cfg.fee.get(
            tr.short_v, 0)
        return tr.net + pnl - fees

    def check_exits(self, s):
        cfg, t = self.cfg, s["ts"]
        for tr in [x for x in self.tranches if x.status == FILLED and not x.inflight]:
            val = self.exit_value(tr, s)
            if val is not None and val >= cfg.net_target_usd:
                tr.exit_class = (STRATEGY_EXIT, "NET_TARGET")
            elif entry_gap(s, tr.long_v, tr.short_v) > tr.stop_gap:
                tr.exit_class = (RISK_EXIT, "STOP")
            elif t - tr.decided_at > cfg.max_hold_s:
                tr.exit_class = (RISK_EXIT, "TIME")
            else:
                continue
            self.set_status(tr, EXITING, t)
            self.send(tr, "long", "sell", tr.legs["long"][0], "exit_long", t)
            self.send(tr, "short", "buy", tr.legs["short"][0], "exit_short", t)

    def check_entries(self, s):
        cfg, t = self.cfg, s["ts"]
        for long_v, short_v in ((cfg.venue_x, cfg.venue_y), (cfg.venue_y, cfg.venue_x)):
            lv = self.levels(t, long_v, short_v)
            if lv.get("status") != "OK":
                self.reject(INSUFFICIENT_HISTORY)
                continue
            g = entry_gap(s, long_v, short_v)
            for idx, level in enumerate(lv["levels"]):
                taken = any(x.level_index == idx and x.long_v == long_v for x in self.live())
                if g < level or taken:
                    continue
                if len(self.live()) >= cfg.max_open_tranches:
                    self.reject("MAX_OPEN_TRANCHES")
                    continue
                if self.reserved_margin() + cfg.tranche_margin() > cfg.margin_cap() + 1e-9:
                    self.reject("RESERVE_CAPITAL")
                    continue
                legs = {long_v: cfg.tranche_usdc, short_v: cfg.tranche_usdc}
                if self.exposure is not None:
                    why = self.exposure.check(cfg.asset, legs)
                    if why:
                        self.reject(why)
                        continue
                self.enter(s, idx, level, long_v, short_v, lv["max"] + cfg.stop_bp / 1e4,
                           legs)

    def enter(self, s, idx, level, long_v, short_v, stop_gap, legs):
        t = s["ts"]
        self.seq += 1
        tr = Tranche("T%04d" % self.seq, idx, level, long_v, short_v, t,
                     entry_gap=entry_gap(s, long_v, short_v), stop_gap=stop_gap)
        self.tranches.append(tr)
        if self.exposure is not None:
            self.exposure.reserve(self.key(tr), self.cfg.asset, legs)
        self.set_status(tr, PENDING, t)
        qty = self.cfg.tranche_usdc / mid(s["books"][long_v])
        self.send(tr, "long", "buy", qty, "entry_long", t)

    def levels(self, t, long_v, short_v):
        """Levels for one direction, recomputed every level_refresh_s from the
        snapshots received strictly before the refresh time."""
        key = (long_v, short_v)
        cached = self._levels.get(key)
        if cached is None or t - cached[0] >= self.cfg.level_refresh_s:
            lv = levels_from_history(self.history, self.cfg, long_v, short_v, t)
            lv["computed_at"] = t
            self._levels[key] = (t, lv)
            self.level_log.append(dict(direction="%s>%s" % key, at=t,
                                       **{k: v for k, v in lv.items()
                                          if k in ("status", "n", "min", "max", "levels",
                                                   "cost_floor", "quantile_levels")}))
        return self._levels[key][1]

    # -- results -----------------------------------------------------------------------------
    def run(self):
        return replay([self])[0]

    def funding_status(self, tr):
        seen = {tr.long_v, tr.short_v} & self.funding_venues
        return "PROVIDED" if len(seen) == 2 else "PARTIAL" if seen else "NOT_PROVIDED"

    def tranche_dict(self, t):
        rem = t.remaining()
        return dict(
            id=t.tranche_id, execution=SIMULATED_EXECUTION, level=t.level_index,
            long=t.long_v, short=t.short_v,
            qty=t.qty, status=t.status, outcome=t.outcome, exit_reason=t.exit_reason,
            is_win=t.is_win, history=[list(h) for h in t.history], remaining=rem,
            unhedged_qty=rem["long"] - rem["short"],
            margin_reserved=self.cfg.tranche_margin() if t.status in LIVE_STATES else 0.0,
            stuck=t.stuck, fees=t.fees, slippage=t.slippage, price_pnl=t.price_pnl,
            net=t.net, hedge_gap_s=t.hedge_gap_s, fills=t.fills,
            unwinds=[f for f in t.fills if f["role"] == "unwind"],
            costs=dict(fees_strategy=t.fee_by["strategy"], fees_recovery=t.fee_by["recovery"],
                       slippage_strategy=t.slip_by["strategy"],
                       slippage_recovery=t.slip_by["recovery"],
                       price_pnl_strategy=t.pnl["strategy"],
                       price_pnl_recovery=t.pnl["recovery"],
                       funding=t.funding, funding_status=self.funding_status(t)))

    def result(self):
        done = [t for t in self.tranches if t.status == CLOSED]
        strat = [t for t in done if t.outcome in STRATEGY_OUTCOMES]
        leg_rec = [t for t in done if t.outcome == LEG_RECOVERY]
        exit_rec = [t for t in done if t.outcome == EXIT_RECOVERY]
        attempts = len(self.tranches)
        by_status = {}
        for t in self.tranches:
            by_status[t.status] = by_status.get(t.status, 0) + 1
        reached = sum(any(s == FILLED for _, s in t.history) for t in self.tranches)
        out = dict(
            provenance=self.provenance,
            status="OK" if self.provenance == RECORDED else INSUFFICIENT_EVIDENCE,
            execution=SIMULATED_EXECUTION, simulation_note=SIMULATION_NOTE,
            label=("RECORDED synchronized L2 replay; SIMULATED fills (not exchange "
                   "executions)" if self.provenance == RECORDED else
                   "NOT A BACKTEST: %s data; mechanics only; SIMULATED fills"
                   % self.provenance),
            tranches=[self.tranche_dict(t) for t in self.tranches],
            rejections=dict(self.rejections), level_log=self.level_log[-50:],
            counts=dict(attempts=attempts, by_status=by_status,
                        strategy_closed=len(strat), two_leg_closed=len(strat),
                        exit_recovery=len(exit_rec), leg_recovery=len(leg_rec),
                        cancelled=by_status.get(CANCELLED, 0), live=len(self.live()),
                        stuck=sum(t.stuck for t in self.tranches)),
            two_leg_fill_rate=reached / attempts if attempts else None,
            recovery=dict(leg_recovery_net=sum(t.net for t in leg_rec),
                          exit_recovery_net=sum(t.net for t in exit_rec),
                          recovery_cost_inside_strategy=sum(
                              t.fee_by["recovery"] - t.pnl["recovery"] for t in strat)),
            funding_note=("settled funding from supplied events only" if self.funding_venues
                          else "funding NOT_PROVIDED: no funding events in the stream"),
            reserved_margin=self.reserved_margin(),
        )
        if self.provenance == RECORDED and strat:
            nets = [t.net for t in strat]
            gains = sum(n for n in nets if n > 0)
            losses = -sum(n for n in nets if n < 0)
            cum = peak = mdd = 0.0
            for t in sorted(strat, key=lambda t: t.closed_at):
                cum += t.net
                peak = max(peak, cum)
                mdd = min(mdd, cum - peak)
            out["metrics"] = dict(
                execution=SIMULATED_EXECUTION, basis=SIMULATION_NOTE,
                strategy_trades=len(strat), expectancy=sum(nets) / len(nets),
                total_net=sum(nets), profit_factor=gains / losses if losses else None,
                max_drawdown=mdd, wins=sum(t.is_win for t in strat),
                fees_to_gross=sum(t.fees for t in strat) / max(
                    EPS, sum(abs(t.price_pnl) for t in strat)),
                net_bp_per_notional=sum(nets) / (len(nets) * self.cfg.tranche_usdc) * 1e4)
        else:
            out["metrics"] = INSUFFICIENT_EVIDENCE
        return out


def replay(grids):
    """Run several grids on ONE clock: the stream items and order arrivals of every grid
    are processed strictly by time (stream items first at equal time), so a shared
    ExposureBook sees reservations and releases in true order. Streams are read lazily
    (a grid never holds a snapshot before its time). Returns the grids' results."""
    heap, seq, iters, ended = [], itertools.count(), {}, set()

    def push_next(g):
        try:
            s = next(iters[id(g)])
        except StopIteration:
            ended.add(id(g))
            return
        t = s.get("ts") if isinstance(s, dict) else None
        if not isinstance(t, (int, float)):
            raise ValueError("STREAM_NOT_CHRONOLOGICAL: item without a numeric ts")
        heapq.heappush(heap, (t, 0, next(seq), id(g), g, s))

    def send(t, g, o):
        heapq.heappush(heap, (t, 1, next(seq), id(g), g, o))

    for g in grids:
        g._bind(send)
        iters[id(g)] = iter(g.stream)
        push_next(g)
    while heap:
        t, kind, _, _, g, x = heapq.heappop(heap)
        if kind == 0:
            g.on_item(x)
            push_next(g)
        elif id(g) in ended and (g.last_ts is None or t > g.last_ts):
            # the data ends before this order arrives: the book at its arrival is
            # unknown, so it is neither filled nor failed; it stays in flight
            g.log(t, "IN_FLIGHT_AT_END", x["tr"], role=x["role"], venue=x["venue"])
        else:
            g.on_order(t, x)
    return [g.result() for g in grids]


def backtest(stream, cfg, provenance, exposure=None):
    """The only entry point for one pair: runs the grid and labels the result."""
    if not stream:
        return dict(status=INSUFFICIENT_EVIDENCE, provenance=provenance,
                    label="no synchronized L2 history", metrics=INSUFFICIENT_EVIDENCE)
    return Grid(cfg, sorted(stream, key=lambda s: s["ts"]), provenance, exposure).run()
