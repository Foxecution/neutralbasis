"""Deterministic L2 book reconstruction from RAW recorded frames (V3 phase C). OFFLINE.

No network code. The recorder (v2.l2_recorder) stores every raw frame verbatim with its
local receive time; this module turns those frames back into books, the same way every
time (pure functions of the recorded bytes, in recorded order).

Frame formats are the ones the read-only WS layer already parses (v2.ws_readonly /
v2.marketdata.SeqBook, docs read 2026-11-12/13); nothing new is assumed:

  txflow       channel "l2BookDepth", data: id | coin, time (ms), seq, prevSeq,
               type "snapshot" | delta, levels [[{px, sz}], [{px, sz}]]; continuity:
               a delta's prevSeq == the last seq          -> model PREV_SEQ
  hyperliquid  channel "l2Book", data: coin, time (ms), levels [[{px, sz}], [{px, sz}]];
  (tradexyz)   every push is a full snapshot, no sequence -> model SNAPSHOT_ONLY
               (tradeXYZ coins "xyz:NAME": subscribe spelling UNVERIFIED until a probe)
  lighter_rh   type "subscribed/order_book" (snapshot) | "update/order_book" (delta),
               channel "order_book:N", order_book: nonce, begin_nonce, bids/asks
               [{price, size}], last_updated_at (time unit NOT STATED -> kept raw,
               source_ts None); continuity begin_nonce == last nonce -> PREV_SEQ

Venues without a verified L2 frame format here (arcus, risex REST books, variational
RFQ quotes) are UNSUPPORTED: they never produce a book (fail-closed). A size of 0 in a
delta removes the level. A checksum is verified only where a venue's checksum format is
documented and implemented; none is today (risex CRC32 string format NOT STATED), so
every book carries checksum="NOT_AVAILABLE".

Book status: NO_SNAPSHOT -> VALID -> RESYNC_NEEDED (gap, crossed, unexpected delta,
reconnect, restart, clock jump) -> VALID again only on a fresh snapshot.
"""
import math

PREV_SEQ, SNAPSHOT_ONLY = "PREV_SEQ", "SNAPSHOT_ONLY"
SEQ_MODEL = dict(txflow=PREV_SEQ, lighter_rh=PREV_SEQ, lighter_core=PREV_SEQ,
                 hyperliquid=SNAPSHOT_ONLY, tradexyz=SNAPSHOT_ONLY)
BOOK_CHANNELS = dict(txflow="l2BookDepth", hyperliquid="l2Book", tradexyz="l2Book",
                     lighter_rh="order_book", lighter_core="order_book")

NO_SNAPSHOT, VALID, RESYNC_NEEDED = "NO_SNAPSHOT", "VALID", "RESYNC_NEEDED"
# No venue checksum is verified (formats not documented / not implemented). A checksum a
# frame carries is kept raw as `checksum_raw` and flagged, never reported as verified.
CHECKSUM_STATE = "NOT_AVAILABLE"


class MalformedFrame(ValueError):
    """A book frame whose fields cannot be read: the caller must invalidate the book."""


def _lv(xs, p="px", s="sz"):
    return [(float(x[p]), float(x[s])) for x in xs or []]


# ------------------------------------------------------------------ normalizers
def normalize(venue, msg):
    """Raw decoded frame -> list of book events (possibly empty). Pure. A frame of a
    book channel whose fields cannot be read raises MalformedFrame."""
    f = NORMALIZERS.get(venue)
    if not f:
        return []
    try:
        return f(msg)
    except (ValueError, TypeError, KeyError, AttributeError, IndexError) as ex:
        raise MalformedFrame("%s: %s: %s" % (venue, type(ex).__name__, ex))


def _txflow(msg):
    if msg.get("channel") != "l2BookDepth":
        return []
    d = msg.get("data") or {}
    market = str(d["id"]) if d.get("id") is not None else str(d.get("coin"))
    lv = d.get("levels") or [[], []]
    return [dict(market=market, kind="snapshot" if d.get("type") == "snapshot" else "delta",
                 seq=d.get("seq"), prev_seq=d.get("prevSeq"),
                 source_ts=d["time"] / 1000.0 if d.get("time") is not None else None,
                 bids=_lv(lv[0]), asks=_lv(lv[1]), checksum_raw=d.get("checksum"))]


def _hyperliquid(msg):
    if msg.get("channel") != "l2Book":
        return []
    d = msg.get("data") or {}
    lv = d.get("levels") or [[], []]
    t = d.get("time")
    return [dict(market=str(d.get("coin")), kind="snapshot", seq=t, prev_seq=None,
                 source_ts=t / 1000.0 if t is not None else None,
                 bids=_lv(lv[0]), asks=_lv(lv[1]))]


def _lighter(msg):
    t = str(msg.get("type") or "")
    if not t.endswith("order_book"):
        return []
    ob = msg.get("order_book") or {}
    return [dict(market=str(msg.get("channel") or "").split(":")[-1],
                 kind="snapshot" if t.startswith("subscribed/") else "delta",
                 seq=ob.get("nonce"), prev_seq=ob.get("begin_nonce"), source_ts=None,
                 source_raw=ob.get("last_updated_at", msg.get("timestamp")),
                 bids=_lv(ob.get("bids"), "price", "size"),
                 asks=_lv(ob.get("asks"), "price", "size"))]


# lighter_core: a SEPARATE venue (own host, market ids, books) parsed with the same
# Lighter frame reader; that its WS frames equal Lighter RH's is UNVERIFIED (same Lighter
# API family per tools/phase1_recorder/clients/lighter.py; no frame ever recorded).
NORMALIZERS = dict(txflow=_txflow, hyperliquid=_hyperliquid, tradexyz=_hyperliquid,
                   lighter_rh=_lighter, lighter_core=_lighter)


# ------------------------------------------------------------------ book
class L2Book:
    """One (venue, market) book rebuilt from events, with continuity tracking."""

    def __init__(self, venue, market):
        self.venue, self.market = venue, market
        self.model = SEQ_MODEL.get(venue)
        self.bids, self.asks = {}, {}
        self.seq = None
        self.source_ts = None
        self.status = NO_SNAPSHOT if self.model else RESYNC_NEEDED
        self.why = None if self.model else "UNSUPPORTED_VENUE"
        self.updated = None               # receive time of the last applied event
        self.since = None                 # receive time of the snapshot it rests on
        self.checksum_in_frame = False
        self.counts = dict(snapshots=0, deltas=0, gaps=0, crossed=0, duplicates=0,
                           stale=0, unexpected_delta=0, ignored_no_snapshot=0, resyncs=0,
                           invalid_levels=0, seq_missing=0, untimed=0)

    def invalidate(self, why):
        if self.status == VALID:
            self.counts["resyncs"] += 1
        self.status, self.why = RESYNC_NEEDED, why

    def apply(self, ev, received):
        """Apply one normalized event received at `received`; returns a status word."""
        if self.model is None:
            return "UNSUPPORTED_VENUE"
        bad = self._bad_levels(ev, ev["kind"] == "snapshot")
        if bad:
            self.counts["invalid_levels"] += 1
            self.invalidate("BOOK_INVALID_LEVEL %s" % (bad,))
            return "BOOK_INVALID_LEVEL"
        if ev.get("checksum_raw") is not None:
            self.checksum_in_frame = True
        if ev["kind"] == "snapshot":
            if self.model == SNAPSHOT_ONLY and ev.get("source_ts") is None:
                # a full snapshot without a time cannot be ordered against the last one
                self.counts["untimed"] += 1
                self.invalidate("SNAPSHOT_TIME_UNKNOWN")
                return "SNAPSHOT_TIME_UNKNOWN"
            if self.status == VALID and self._older(ev):
                self.counts["stale"] += 1
                return "STALE_SNAPSHOT_IGNORED"   # never replace a newer book
            self.bids, self.asks = dict(ev["bids"]), dict(ev["asks"])
            self.seq, self.source_ts = ev.get("seq"), ev.get("source_ts")
            self.status, self.why = VALID, None
            self.updated = self.since = received
            self.counts["snapshots"] += 1
            return self._check()
        # delta
        if self.model == SNAPSHOT_ONLY:
            self.counts["unexpected_delta"] += 1
            self.invalidate("UNEXPECTED_DELTA")
            return "UNEXPECTED_DELTA"
        if self.status != VALID:
            self.counts["ignored_no_snapshot"] += 1
            return "IGNORED_NO_SNAPSHOT"
        seq, prev = ev.get("seq"), ev.get("prev_seq")
        if seq is None:
            self.counts["seq_missing"] += 1
            self.invalidate("SEQUENCE_MISSING")
            return "SEQUENCE_MISSING"
        if self.seq is not None and seq <= self.seq:
            self.counts["duplicates"] += 1
            return "DUPLICATE_IGNORED"
        if prev is None or prev != self.seq:
            self.counts["gaps"] += 1
            self.invalidate("SEQUENCE_GAP %s -> %s" % (self.seq, prev))
            return "SEQUENCE_GAP"
        for side, book in (("bids", self.bids), ("asks", self.asks)):
            for px, sz in ev[side]:
                if sz == 0:
                    book.pop(px, None)
                else:
                    book[px] = sz
        self.seq = seq
        if ev.get("source_ts") is not None:
            self.source_ts = ev["source_ts"]
        self.updated = received
        self.counts["deltas"] += 1
        return self._check()

    def _older(self, ev):
        """True when a snapshot is older than the valid book (by sequence for PREV_SEQ
        feeds, by venue time otherwise)."""
        if self.model == PREV_SEQ and ev.get("seq") is not None and self.seq is not None:
            return ev["seq"] < self.seq
        return (self.source_ts is not None and ev.get("source_ts") is not None and
                ev["source_ts"] < self.source_ts)

    @staticmethod
    def _bad_levels(ev, snapshot):
        """A level must have a finite positive price and a finite size: > 0 in a
        snapshot, >= 0 in a delta (0 removes the level)."""
        for side in ("bids", "asks"):
            for px, sz in ev.get(side) or []:
                if not (math.isfinite(px) and px > 0 and math.isfinite(sz)):
                    return (side, px, sz)
                if sz < 0 or (snapshot and sz == 0):
                    return (side, px, sz)
        return None

    def _check(self):
        if not self.bids or not self.asks:
            self.invalidate("BOOK_EMPTY")
            return "BOOK_EMPTY"
        if max(self.bids) >= min(self.asks):
            self.counts["crossed"] += 1
            self.invalidate("BOOK_CROSSED")
            return "BOOK_CROSSED"
        return "OK"

    def view(self, depth, as_of):
        """The grid's book dict, or None unless VALID. `as_of` is the receive time up to
        which the book is known current (see v2.l2_recorder: last applied event for
        SNAPSHOT_ONLY feeds, last frame of a live continuous stream for PREV_SEQ)."""
        if self.status != VALID:
            return None
        return dict(bids=sorted(self.bids.items(), reverse=True)[:depth],
                    asks=sorted(self.asks.items())[:depth], received=as_of,
                    ts=self.source_ts, kind="executable_l2", seq=self.seq,
                    continuity="CONTINUOUS" if self.model == PREV_SEQ else "SNAPSHOT",
                    checksum=CHECKSUM_STATE,
                    checksum_in_frame_unverified=self.checksum_in_frame)
