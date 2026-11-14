"""Synchronized L2 recorder: storage, integrity, deterministic replay and provenance
(V3 phase C). PAPER ONLY. OFFLINE PREPARATION: this module opens no connection.

What it is
  L2Store       records RAW venue frames verbatim (one line each: local receive time,
                monotonic time, session id, per-session counter, the frame text) through
                the V2 segment recorder (v2.recorder: gzip segments, sha256 manifest,
                crash recovery, free-space guard), plus session / connect / disconnect
                records. Adds a hard disk QUOTA, fail-closed on any write error, an
                instrument registry (only VERIFIED instruments are recorded) and a
                LIVE lock: a session labelled LIVE_PUBLIC_READONLY can be opened only with
                live_approved=True AND NB_V3_L2_LIVE_APPROVED=1 (owner approval; not
                given in this phase, and no live source exists in the code).
  verify_store  read-only integrity audit after any restart: every sealed segment's
                sha256 against the manifest, missing / unlisted / open (.part) segments,
                torn tails, sessions without a clean end.
  StoreReplay   deterministic replay: verified segments in order -> v2.l2_book books ->
                synchronized grid snapshots at a fixed sample step; the same bytes give the
                same stream every time.

Where (storage rule)
  The root must be an ABSOLUTE path on C: (checked on the string, before any filesystem
  call: D: and E: are one failing disk and are never touched, not even for metadata; a
  relative path could resolve onto the E: working directory). On Linux an absolute path.

Provenance (fail-closed). A replay is RECORDED_SYNCHRONIZED_L2 only when ALL hold:
  1 store verify status OK (sha256 match, nothing missing, no torn / recovered segment,
    every session ended cleanly)
  2 every session source is LIVE_PUBLIC_READONLY (a MOCK session never qualifies)
  3 every session states a verified clock: synced, |offset| <= MAX_CLOCK_OFFSET_S
  4 the pair's instruments are VERIFIED and identical in underlying, quote asset,
    settlement asset, contract type and multiplier (UNKNOWN is not identical)
  5 synchronized coverage >= min_coverage: samples where both books are VALID, each no
    older than max_book_age_s and within max_leg_skew_s of each other
Otherwise the label is RECORDED_DEGRADED with the reasons, and the grid reports
INSUFFICIENT_EVIDENCE. A single snapshot carries a book only when that book is VALID:
built from a book channel (never trades, marks, oracle, candles or RFQ quotes), resting on
a snapshot received in the same session with unbroken continuity since; any gap, crossed
book, unexpected delta, reconnect, restart or clock jump drops it until a new snapshot.

Book currency (as_of): a SNAPSHOT_ONLY feed is current as of its last snapshot; a PREV_SEQ
(snapshot + delta) feed is current as of the last frame received from that venue's
connection (a quiet market sends no deltas, but a live, unbroken stream means the book
has not changed).
"""
import collections
import hashlib
import json
import math
import os
import shutil
import time
import zlib
from dataclasses import dataclass
from pathlib import Path

from v2 import l2_book
from v2 import recorder as v2_recorder

RAW_SCHEMA = 2
LIVE_SOURCE = "LIVE_PUBLIC_READONLY"
MOCK_SOURCE = "MOCK"
LIVE_ENV = "NB_V3_L2_LIVE_APPROVED"
RECORDED = "RECORDED_SYNCHRONIZED_L2"
DEGRADED = "RECORDED_DEGRADED"
MAX_CLOCK_OFFSET_S = 0.25
CLOCK_JUMP_TOL_S = 1.0


class IntegrityError(RuntimeError):
    pass


def check_root(root):
    """Refuse anything but an absolute C: path (Windows) on the STRING alone."""
    s = str(root)
    if os.name == "nt":
        n = s.replace("/", "\\")
        if n.startswith("\\\\?\\"):
            n = n[4:]
        if len(n) < 3 or n[1:3] != ":\\":
            raise ValueError("ROOT_NOT_ABSOLUTE: %r (a relative path may land on E:)" % s)
        if n[0].lower() != "c":
            raise ValueError("ROOT_DRIVE_REFUSED: %r (only C:; D:/E: are a failing disk)" % s)
    elif not s.startswith("/"):
        raise ValueError("ROOT_NOT_ABSOLUTE: %r" % s)
    return s


# ------------------------------------------------------------------ instruments
@dataclass
class Instrument:
    venue: str
    market: str
    underlying: str = None
    quote_asset: str = None
    settlement_asset: str = None
    contract_type: str = None
    multiplier: float = None
    verified: bool = False
    evidence: str = ""


class Registry:
    IDENTITY_FIELDS = ("underlying", "quote_asset", "settlement_asset", "contract_type",
                       "multiplier")

    def __init__(self, instruments=()):
        self.items = {}
        for i in instruments:
            self.add(i)

    def add(self, inst):
        self.items[(inst.venue, str(inst.market))] = inst

    def wanted(self):
        return {k for k, i in self.items.items() if i.verified}

    def pair_reason(self, a_key, b_key):
        a, b = self.items.get(a_key), self.items.get(b_key)
        if a is None or b is None:
            return "INSTRUMENT_UNKNOWN"
        if not (a.verified and b.verified):
            return "IDENTITY_UNVERIFIED"
        if a.venue == b.venue:
            return "SAME_VENUE"
        for f in self.IDENTITY_FIELDS:
            x, y = getattr(a, f), getattr(b, f)
            if x is None or y is None:
                return "IDENTITY_FIELD_UNKNOWN %s" % f
            if str(x).upper() != str(y).upper():
                return "IDENTITY_DIFFERENT %s (%s vs %s)" % (f, x, y)
        return None


# ------------------------------------------------------------------ store
class L2Store:
    def __init__(self, root, registry, source=MOCK_SOURCE, quota_bytes=8 * 1024 ** 3,
                 min_free_bytes=5 * 1024 ** 3, segment_bytes=64 * 1024 ** 2,
                 segment_seconds=3600.0, retention_days=None, clock=time.time,
                 mono=time.monotonic, disk_usage=shutil.disk_usage, live_approved=False,
                 environ=None, session_id=None, quota_check_every=1000):
        check_root(root)
        env = os.environ if environ is None else environ
        if source != MOCK_SOURCE:
            if source != LIVE_SOURCE:
                raise ValueError("unknown source label %r" % source)
            if not (live_approved and env.get(LIVE_ENV) == "1"):
                raise PermissionError("LIVE L2 recording needs the owner's approval "
                                      "(live_approved=True and %s=1)" % LIVE_ENV)
        self.registry, self.source = registry, source
        self.clock, self.mono = clock, mono
        self.quota, self.retention_days = quota_bytes, retention_days
        self.quota_check_every = max(1, int(quota_check_every))
        self.rec = v2_recorder.Recorder(root, registry.wanted, min_free_bytes=min_free_bytes,
                                        segment_bytes=segment_bytes,
                                        segment_seconds=segment_seconds, clock=clock,
                                        disk_usage=disk_usage)
        self.root = self.rec.root
        self.session = session_id or "S%d" % int(clock() * 1000)
        self.n = 0
        self.failed = None
        self.quota_hit = False
        self.usage = self._usage()
        self.stats = collections.Counter()

    # -- guards ----------------------------------------------------------------------
    def _usage(self):
        total = 0
        for p in (self.root / "segments").glob("*/*.jsonl.gz"):
            try:
                total += p.stat().st_size
            except OSError:
                pass
        return total

    def _quota_ok(self):
        if self.n % self.quota_check_every == 0:
            self.usage = self._usage()
        if self.usage >= self.quota:
            if not self.quota_hit:
                self.quota_hit = True
                self._safe_gap("DISK_QUOTA: %d bytes >= quota %d (writing stopped; "
                               "nothing deleted)" % (self.usage, self.quota))
                try:
                    self.rec.rotate()
                except OSError:
                    pass
            return False
        return True

    def _safe_gap(self, reason, venue=None, market=None):
        try:
            self.rec.gap(venue, market, self.clock(), None, reason)
        except OSError:
            self.stats["gap_write_failed"] += 1

    def _fail(self, why, ex):
        """Any write error stops this store for good (fail-closed): a restart with a
        new L2Store recovers and verifies the segments."""
        self.failed = "%s: %s" % (why, ex)
        self.stats["write_errors"] += 1
        try:
            self.rec.rotate()
        except OSError:
            pass
        self._safe_gap("WRITE_ERROR (recorder stopped): %s" % ex)

    # -- writes ----------------------------------------------------------------------
    def _common(self):
        self.n += 1
        return dict(session=self.session, mono=self.mono(), n=self.n)

    def _guarded(self, write):
        if self.failed:
            self.stats["refused_failed"] += 1
            return False
        if not self._quota_ok():
            self.stats["refused_quota"] += 1
            return False
        try:
            ok = write()
        except OSError as ex:
            self._fail("WRITE_ERROR", ex)
            return False
        self.stats["written" if ok else "refused_recorder"] += 1
        return ok

    def _meta(self, kind, venue=None, payload=None):
        rec = dict(schema=RAW_SCHEMA, kind=kind, venue=venue, received=self.clock(),
                   payload=payload or {}, **self._common())
        return self._guarded(lambda: self.rec._write(rec))

    def start(self, clock_status):
        """Session header. clock_status: dict(synced=bool, offset_s=float|None,
        source=str), as measured by the preflight before recording."""
        return self._meta("session_start", payload=dict(
            source=self.source, clock=dict(clock_status or {}), schema=RAW_SCHEMA,
            quota_bytes=self.quota, wanted=sorted("%s|%s" % k for k in
                                                  self.registry.wanted())))

    def frame(self, venue, market, text):
        """One raw frame exactly as received (text). Unverified instrument -> refused."""
        if (venue, str(market)) not in self.registry.wanted():
            self.stats["refused_unverified"] += 1
            return False
        ids = self._common()
        return self._guarded(lambda: self.rec.record("raw_frame", venue, str(market),
                                                     dict(frame=text), **ids))

    def connection(self, kind, venue, detail=None):
        assert kind in ("connect", "disconnect", "subscribe", "resubscribe")
        return self._meta(kind, venue=venue, payload=dict(detail=detail))

    def stop(self):
        ok = self._meta("session_end", payload=dict(stats=dict(self.stats)))
        try:
            self.rec.close()
        except OSError as ex:
            self._fail("CLOSE_ERROR", ex)
            return False
        return ok

    def apply_retention(self):
        """Delete sealed segments whose LAST record is older than retention_days
        (explicit operator action; never automatic on quota). Age comes from the
        manifest (recorded with the store's clock), not from file mtimes, which a copy or
        a backup restore changes. Only manifest-listed sealed segments are deleted; open,
        unlisted or undated ones never. Returns the removed files."""
        if self.retention_days is None:
            return []
        cutoff = self.clock() - self.retention_days * 86400
        entries, _ = _manifest(self.root)
        removed = []
        for f, e in sorted(entries.items()):
            p = self.root / f
            last = e.get("last")
            if ".part." in f or not isinstance(last, (int, float)) or last >= cutoff \
                    or not p.exists():
                continue
            p.unlink()
            removed.append(p)
        self.usage = self._usage()
        if self.usage < self.quota:
            self.quota_hit = False
        return removed

    def health(self):
        return dict(source=self.source, session=self.session, failed=self.failed,
                    quota_bytes=self.quota, usage_bytes=self.usage, quota_hit=self.quota_hit,
                    stats=dict(self.stats), recorder=self.rec.health())


# ------------------------------------------------------------------ verification
def _gunzip_tolerant(data):
    """(text, complete): a torn gzip tail yields what was decodable, never raises."""
    d = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        out = d.decompress(data)
        complete = d.eof
    except zlib.error:
        return "", False
    return out.decode("utf-8", "replace"), complete


def _parse_lines(text):
    recs, bad = [], 0
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            recs.append(json.loads(line))
        except ValueError:
            bad += 1
    return recs, bad


def _manifest(root):
    entries, torn = {}, 0
    mf = root / "manifest.jsonl"
    if mf.exists():
        for line in mf.read_text(encoding="utf-8").splitlines():
            try:
                e = json.loads(line)
                entries[e["file"].replace("\\", "/")] = e
            except (ValueError, KeyError):
                torn += 1
    return entries, torn


def verify_store(root):
    """Read-only integrity audit of a store (nothing is written or moved)."""
    check_root(root)
    root = Path(root)
    entries, torn_manifest = _manifest(root)
    segs, problems, sessions = [], [], collections.OrderedDict()
    on_disk = {str(p.relative_to(root)).replace("\\", "/")
               for p in (root / "segments").glob("*/*.jsonl.gz")} \
        if (root / "segments").exists() else set()
    parts = sorted(f for f in on_disk if ".part." in f)
    failed = degraded = False
    for f in sorted(entries):
        e, p = entries[f], root / f
        if not p.exists():
            problems.append("MISSING %s" % f)
            failed = True
            continue
        data = p.read_bytes()
        sha_ok = hashlib.sha256(data).hexdigest() == e.get("sha256")
        text, complete = _gunzip_tolerant(data)
        recs, bad = _parse_lines(text)
        segs.append(dict(file=f, sha_ok=sha_ok, complete=complete, lines=len(recs),
                         bad_lines=bad, recovered=bool(e.get("recovered"))))
        if not sha_ok:
            problems.append("SHA256_MISMATCH %s" % f)
            failed = True
        if not complete or bad or e.get("recovered"):
            problems.append("TORN_OR_RECOVERED %s" % f)
            degraded = True
        for r in recs:
            sid = r.get("session")
            if r.get("kind") == "session_start":
                sessions[sid] = dict(header=r.get("payload"), ended=False)
            elif r.get("kind") == "session_end" and sid in sessions:
                sessions[sid]["ended"] = True
    unlisted = sorted(f for f in on_disk if f not in entries and ".part." not in f)
    for f in unlisted:
        problems.append("UNLISTED %s" % f)
        degraded = True
    for f in parts:
        problems.append("OPEN_SEGMENT %s (recorder running or crashed)" % f)
        degraded = True
    if torn_manifest:
        problems.append("MANIFEST_TORN_LINES %d" % torn_manifest)
        degraded = True
    for sid, s in sessions.items():
        if not s["ended"]:
            problems.append("UNCLEAN_STOP %s" % sid)
            degraded = True
    gaps = []
    gp = root / "gaps.jsonl"
    if gp.exists():
        gaps, _ = _parse_lines(gp.read_text(encoding="utf-8"))
    status = "FAILED" if failed else "DEGRADED" if degraded else "OK"
    return dict(status=status, segments=segs, problems=problems, sessions=sessions,
                gaps=gaps, bytes=sum((root / s["file"]).stat().st_size for s in segs))


def read_records(root, report=None):
    """Records of every listed segment in write order. Refuses a FAILED store."""
    report = report or verify_store(root)
    if report["status"] == "FAILED":
        raise IntegrityError("store integrity FAILED: %s" % "; ".join(report["problems"]))
    root = Path(root)
    for s in report["segments"]:
        text, _ = _gunzip_tolerant((root / s["file"]).read_bytes())
        recs, _ = _parse_lines(text)
        for r in recs:
            yield r


# ------------------------------------------------------------------ replay
def run_provenance(report, pair_reason, coverage, min_coverage):
    reasons = []
    if report["status"] != "OK":
        reasons.append("STORE_%s" % report["status"])
    if not report["sessions"]:
        reasons.append("NO_SESSION")
    for sid, s in report["sessions"].items():
        h = s.get("header") or {}
        if h.get("source") != LIVE_SOURCE:
            reasons.append("SOURCE_%s" % h.get("source"))
        c = h.get("clock") or {}
        off = c.get("offset_s")
        if not c.get("synced") or not isinstance(off, (int, float)) or \
                abs(off) > MAX_CLOCK_OFFSET_S:
            reasons.append("CLOCK_UNVERIFIED")
    if pair_reason:
        reasons.append(pair_reason)
    if coverage is None or coverage < min_coverage:
        reasons.append("COVERAGE %s < %s" % (None if coverage is None else
                                             round(coverage, 4), min_coverage))
    reasons = sorted(set(reasons))
    return (RECORDED if not reasons else DEGRADED), reasons


class StoreReplay:
    """Deterministic replay of one pair from a verified store."""

    def __init__(self, root, registry, x, y, sample_every_s=60.0, max_book_age_s=5.0,
                 max_leg_skew_s=2.0, depth=20, min_coverage=0.9,
                 clock_jump_tol_s=CLOCK_JUMP_TOL_S):
        self.root, self.registry = root, registry
        self.x, self.y = (x[0], str(x[1])), (y[0], str(y[1]))
        self.step, self.age, self.skew = sample_every_s, max_book_age_s, max_leg_skew_s
        self.depth, self.min_coverage, self.jump_tol = depth, min_coverage, clock_jump_tol_s
        self.report = verify_store(root)
        self.counts = collections.Counter()
        self.samples = self.synced = 0

    def stream(self):
        """Grid snapshots (generator). Raises IntegrityError on a FAILED store."""
        books = {k: l2_book.L2Book(*k) for k in (self.x, self.y)}
        alive, nxt = {}, None
        last_wall = last_mono = None

        def invalidate(why, venue=None):
            for k, b in books.items():
                if venue is None or k[0] == venue:
                    b.invalidate(why)
            self.counts["INVALIDATED %s" % why.split(" ")[0]] += 1

        for r in read_records(self.root, self.report):
            t = r.get("received")
            if not isinstance(t, (int, float)):
                self.counts["RECORD_WITHOUT_TIME"] += 1
                continue
            if nxt is None:
                nxt = math.ceil(t / self.step) * self.step
            while nxt < t:
                yield self._sample(nxt, books, alive)
                nxt += self.step
            kind = r.get("kind")
            if kind in ("session_start", "session_end"):
                invalidate("RESTART" if kind == "session_start" else "STOPPED")
                alive.clear()
                last_wall = last_mono = None
                continue
            if kind in ("connect", "disconnect", "subscribe", "resubscribe"):
                invalidate("RECONNECT", r.get("venue"))
                alive.pop(r.get("venue"), None)
                continue
            if kind != "raw_frame":
                continue
            mono = r.get("mono")
            if last_wall is not None and isinstance(mono, (int, float)):
                dm, dw = mono - last_mono, t - last_wall
                if dm < 0 or abs(dw - dm) > self.jump_tol:
                    invalidate("CLOCK_JUMP")
                    alive.clear()
            last_wall, last_mono = t, mono
            venue, market = r.get("venue"), str(r.get("asset"))
            alive[venue] = t
            key = (venue, market)
            if key not in books:
                continue
            try:
                msg = json.loads((r.get("payload") or {}).get("frame") or "")
            except ValueError:
                self.counts["FRAME_UNPARSEABLE"] += 1
                continue
            for ev in l2_book.normalize(venue, msg):
                if ev["market"] != market:
                    self.counts["MARKET_MISMATCH"] += 1
                    books[key].invalidate("MARKET_MISMATCH")
                    continue
                st = books[key].apply(ev, t)
                if st != "OK":
                    self.counts[st] += 1
        if nxt is not None and last_wall is not None and nxt <= last_wall:
            yield self._sample(nxt, books, alive)

    def _sample(self, t, books, alive):
        item = dict(ts=t, books={})
        rx = []
        for k, b in books.items():
            as_of = b.updated if b.model == l2_book.SNAPSHOT_ONLY else alive.get(k[0])
            v = b.view(self.depth, as_of) if as_of is not None else None
            if v is None:
                self.counts["SAMPLE_NO_BOOK %s %s" % (k[0], b.status)] += 1
                continue
            item["books"][k[0]] = v
            rx.append(v["received"])
        self.samples += 1
        if len(rx) == 2 and all(t - x <= self.age for x in rx) and \
                abs(rx[0] - rx[1]) <= self.skew:
            self.synced += 1
        return item

    def provenance(self):
        cov = self.synced / self.samples if self.samples else None
        label, reasons = run_provenance(self.report, self.registry.pair_reason(self.x, self.y),
                                        cov, self.min_coverage)
        return dict(label=label, reasons=reasons, coverage=cov, samples=self.samples,
                    synchronized=self.synced, counts=dict(self.counts),
                    store_status=self.report["status"], problems=self.report["problems"])


def backtest_store(root, registry, x, y, grid_cfg, **replay_kw):
    """Replay a store through the PAPER grid. The grid's provenance is the store's
    replay provenance, decided only after the whole stream was read."""
    from v2 import pricegap_grid as pg

    rp = StoreReplay(root, registry, x, y, sample_every_s=grid_cfg.sample_every_s,
                     max_book_age_s=grid_cfg.max_book_age_s,
                     max_leg_skew_s=grid_cfg.max_leg_skew_s, **replay_kw)
    g = pg.Grid(grid_cfg, rp.stream(), "PROVENANCE_PENDING")
    g.run()
    prov = rp.provenance()
    g.provenance = prov["label"]
    res = g.result()
    res["replay_provenance"] = prov
    return res


# ------------------------------------------------------------------ capacity
def estimate_capacity(markets, msgs_per_s, bytes_per_frame, gzip_ratio, days=7.0,
                      record_overhead_bytes=120):
    """Disk need of raw-frame recording: an ESTIMATE from assumed message rates (no venue
    rate has been measured on this machine)."""
    per_s = markets * msgs_per_s * (bytes_per_frame + record_overhead_bytes)
    raw = per_s * 86400 * days
    return dict(markets=markets, msgs_per_s=msgs_per_s, bytes_per_frame=bytes_per_frame,
                gzip_ratio=gzip_ratio, days=days, raw_bytes=raw,
                stored_bytes=raw / gzip_ratio, stored_gb_per_day=raw / gzip_ratio / days / 1e9,
                label="ESTIMATE (assumed rates; measure in an approved 1 h pilot)")
