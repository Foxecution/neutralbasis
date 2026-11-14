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
import datetime
import hashlib
import hmac
import json
import math
import ntpath
import os
import shutil
import stat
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


RESERVED_NAMES = ({"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"} |
                  {"%s%s" % (p, i) for p in ("COM", "LPT") for i in
                   list("0123456789") + ["\u00b9", "\u00b2", "\u00b3"]})
REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


def check_root(root, fs=True):
    """The store root, refused unless it is a plain directory path on C:.

    1 on the STRING, before any filesystem call: absolute "C:\\..." (or the long form
      "\\\\?\\C:\\..."); no UNC, device ("\\\\.\\"), volume GUID or GLOBALROOT path; no ':'
      after the drive (an alternate data stream or a second drive); no reserved device
      name (CON, NUL, COM1, ...); no NUL character. ".." is normalized and cannot leave
      C:\\.
    2 with fs=True, on C: only and without following anything (lstat): no component of
      the path and nothing inside an existing root may be a reparse point (junction,
      symlink, mount point): its target is never followed, so another disk is never
      touched, not even for metadata.
    Returns the normalized path string."""
    s = str(root)
    if "\x00" in s:
        raise ValueError("ROOT_NUL_CHARACTER: %r" % s)
    if os.name != "nt":
        if not s.startswith("/"):
            raise ValueError("ROOT_NOT_ABSOLUTE: %r" % s)
        norm = os.path.normpath(s)
    else:
        n = s.replace("/", "\\")
        if n.startswith("\\\\?\\"):
            n = n[4:]
        if len(n) < 3 or n[1:3] != ":\\":
            raise ValueError("ROOT_NOT_ABSOLUTE: %r (UNC, device, volume or relative paths "
                             "are refused; a relative path may land on E:)" % s)
        if n[0].lower() != "c":
            raise ValueError("ROOT_DRIVE_REFUSED: %r (only C:; D:/E: are a failing disk)" % s)
        rest = n[3:]
        if ":" in rest:
            raise ValueError("ROOT_COLON_IN_PATH: %r (alternate stream or drive)" % s)
        for part in rest.split("\\"):
            stem = part.split(".")[0].rstrip(" ").upper()
            if stem in RESERVED_NAMES:
                raise ValueError("ROOT_RESERVED_NAME: %r (%s)" % (s, part))
        norm = ntpath.normpath(n)
        if not norm.lower().startswith("c:\\"):
            raise ValueError("ROOT_DRIVE_REFUSED after normalization: %r" % s)
    if fs:
        _no_reparse(norm)
    return norm


def _is_reparse(st):
    return bool(getattr(st, "st_file_attributes", 0) & REPARSE) or \
        stat.S_ISLNK(st.st_mode)


def _no_reparse(path):
    """lstat every existing component from the drive down, then every entry inside an
    existing root (never following a link). Raises ValueError on a reparse point."""
    p = Path(path)
    chain = list(reversed(p.parents))[1:] + [p]          # skip the drive root itself
    for c in chain:
        try:
            st = os.lstat(str(c))
        except FileNotFoundError:
            return                                       # the rest is created by us
        if _is_reparse(st):
            raise ValueError("REPARSE_POINT: %s (junction / symlink / mount point; its "
                             "target is not followed)" % c)
    _scan(str(p))


def _scan(d):
    with os.scandir(d) as it:
        for e in it:
            st = e.stat(follow_symlinks=False)
            if _is_reparse(st):
                raise ValueError("REPARSE_POINT: %s inside the store" % e.path)
            if stat.S_ISDIR(st.st_mode):
                _scan(e.path)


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


# ------------------------------------------------------------------ attestation
REPO = Path(__file__).resolve().parent.parent
CODE_FILES = ("v2/l2_recorder.py", "v2/l2_book.py", "v2/network_policy.py",
              "v2/ws_readonly.py")
ATTEST_ENV = "NB_V3_L2_ATTEST_KEY"
APPROVED_FILE = REPO / "v2" / "l2_approved_adapters.json"


def genesis(session):
    return hashlib.sha256(("NB-L2-CHAIN|%s" % session).encode()).hexdigest()


def chain_hash(prev, rec):
    body = {k: v for k, v in rec.items() if k != "h"}
    return hashlib.sha256((prev + json.dumps(body, sort_keys=True, separators=(",", ":"),
                                             default=str)).encode()).hexdigest()


def seal_of(key, session, head):
    return hmac.new(key.encode(), ("%s|%s" % (session, head)).encode(),
                    hashlib.sha256).hexdigest()


def _sha_file(p):
    try:
        return hashlib.sha256(Path(p).read_bytes()).hexdigest()
    except OSError:
        return None


def git_head():
    """The checked-out commit, read from .git files (no git command)."""
    g = REPO / ".git"
    try:
        head = (g / "HEAD").read_text(encoding="utf-8").strip()
        if not head.startswith("ref: "):
            return dict(ref=None, sha=head)
        ref = head[5:]
        if (g / ref).exists():
            return dict(ref=ref, sha=(g / ref).read_text(encoding="utf-8").strip())
        packed = g / "packed-refs"
        if packed.exists():
            for line in packed.read_text(encoding="utf-8").splitlines():
                if line.endswith(" " + ref):
                    return dict(ref=ref, sha=line.split()[0])
        return dict(ref=ref, sha=None)
    except OSError:
        return None


def code_attestation():
    """Computed by the store itself, never taken from the caller."""
    return dict(files={f: _sha_file(REPO / f) for f in CODE_FILES}, git_head=git_head())


def adapter_attestation(adapter):
    """An adapter is a module (or object) with NAME, VERSION and a source file; its code
    hash is computed here from that file, so a caller cannot simply state it."""
    import sys
    f = getattr(adapter, "__file__", None)
    if f is None:
        mod = sys.modules.get(getattr(type(adapter), "__module__", ""), None)
        f = getattr(mod, "__file__", None)
    return dict(name=getattr(adapter, "NAME", None), version=getattr(adapter, "VERSION", None),
                venue=getattr(adapter, "VENUE", None), file=str(f) if f else None,
                code_sha256=_sha_file(f) if f else None)


def load_approved(path=APPROVED_FILE):
    try:
        return set(json.loads(Path(path).read_text(encoding="utf-8")).get("approved") or [])
    except (OSError, ValueError):
        return set()


# ------------------------------------------------------------------ store
class L2Store:
    def __init__(self, root, registry, source=MOCK_SOURCE, quota_bytes=8 * 1024 ** 3,
                 min_free_bytes=5 * 1024 ** 3, segment_bytes=64 * 1024 ** 2,
                 segment_seconds=3600.0, retention_days=None, clock=time.time,
                 mono=time.monotonic, disk_usage=shutil.disk_usage, live_approved=False,
                 environ=None, session_id=None, quota_check_every=1000):
        root = check_root(root)                       # string + reparse checks
        env = os.environ if environ is None else environ
        if source != MOCK_SOURCE:
            if source != LIVE_SOURCE:
                raise ValueError("unknown source label %r" % source)
            if not (live_approved and env.get(LIVE_ENV) == "1"):
                raise PermissionError("LIVE L2 recording needs the owner's approval "
                                      "(live_approved=True and %s=1)" % LIVE_ENV)
        self.registry, self.source = registry, source
        self.clock, self.mono = clock, mono
        self.attest_key = env.get(ATTEST_ENV)
        self.quota, self.retention_days = quota_bytes, retention_days
        self.quota_check_every = max(1, int(quota_check_every))
        self.rec = v2_recorder.Recorder(root, registry.wanted, min_free_bytes=min_free_bytes,
                                        segment_bytes=segment_bytes,
                                        segment_seconds=segment_seconds, clock=clock,
                                        disk_usage=disk_usage)
        self.root = self.rec.root
        _no_reparse(str(self.root))                   # again, after the folders exist
        if os.name == "nt" and os.stat(str(self.root)).st_dev != os.stat("C:\\").st_dev:
            raise ValueError("ROOT_NOT_ON_C_VOLUME: %s" % self.root)
        self.session = session_id or "S%d" % int(clock() * 1000)
        self.head = genesis(self.session)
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

    def _fail(self, why, ex, gap=True):
        """Any write error stops this store for good (fail-closed): a restart with a
        new L2Store recovers and verifies the segments."""
        self.failed = "%s: %s" % (why, ex)
        self.stats["write_errors"] += 1
        try:
            self.rec.rotate()
        except OSError:
            pass
        if gap:
            self._safe_gap("%s (recorder stopped): %s" % (why, ex))

    # -- writes ----------------------------------------------------------------------
    def _common(self):
        self.n += 1
        return dict(session=self.session, mono=self.mono(), n=self.n)

    def _guarded(self, write):
        if self.failed:
            self.stats["refused_failed"] += 1
            return False
        if self.rec.fh is None:
            # a new segment is about to be opened: nothing in the store may have become
            # a junction / symlink since the last check (no gap is written: the store
            # itself is no longer trusted)
            try:
                _no_reparse(str(self.root))
            except ValueError as ex:
                self._fail("REPARSE_POINT", ex, gap=False)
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

    def _emit(self, rec):
        """Write one record chained to the previous one of this session."""
        rec["h"] = chain_hash(self.head, rec)

        def write():
            ok = self.rec._write(rec)
            if ok:
                self.head = rec["h"]
            return ok
        return self._guarded(write)

    def _meta(self, kind, venue=None, payload=None):
        return self._emit(dict(schema=RAW_SCHEMA, kind=kind, venue=venue,
                               received=self.clock(), payload=payload or {},
                               **self._common()))

    def start(self, clock_status, adapter=None):
        """Session header. clock_status: dict(synced, offset_s, method), as measured
        before recording. The code hashes, git head, instrument snapshot and adapter code
        hash are computed HERE, never taken from the caller."""
        inst = [dict(i.__dict__) for k, i in sorted(self.registry.items.items())
                if i.verified]
        return self._meta("session_start", payload=dict(
            source=self.source, clock=dict(clock_status or {}), schema=RAW_SCHEMA,
            quota_bytes=self.quota, wanted=sorted("%s|%s" % k for k in
                                                  self.registry.wanted()),
            code=code_attestation(), instruments=inst,
            adapter=adapter_attestation(adapter) if adapter is not None else None))

    def frame(self, venue, market, text):
        """One raw frame exactly as received (text). Unverified instrument -> refused."""
        if (venue, str(market)) not in self.registry.wanted():
            self.stats["refused_unverified"] += 1
            return False
        return self._emit(dict(schema=RAW_SCHEMA, kind="raw_frame", venue=venue,
                               asset=str(market), received=self.clock(), source_ts=None,
                               payload=dict(frame=text), **self._common()))

    def venue_frame(self, venue, text):
        """A raw frame of a recorded venue that belongs to no market (pong, ack, error,
        malformed): kept verbatim for liveness and audit."""
        if venue not in {v for v, _ in self.registry.wanted()}:
            self.stats["refused_unverified"] += 1
            return False
        return self._emit(dict(schema=RAW_SCHEMA, kind="raw_venue_frame", venue=venue,
                               received=self.clock(), payload=dict(frame=text),
                               **self._common()))

    def connection(self, kind, venue, detail=None, endpoint=None, transport=None):
        """connect records carry the endpoint URL and transport evidence (e.g. the TLS
        peer certificate sha256 and the server Date header) for the provenance check."""
        assert kind in ("connect", "disconnect", "subscribe", "resubscribe")
        return self._meta(kind, venue=venue, payload=dict(detail=detail, endpoint=endpoint,
                                                          transport=transport))

    def stop(self):
        pay = dict(stats=dict(self.stats))
        if self.attest_key:
            pay["seal"] = seal_of(self.attest_key, self.session, self.head)
        ok = self._meta("session_end", payload=pay)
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


MAX_APPARENT_LATENCY_S = 2.0


def _venue_frame_problem(venue, text):
    """Why a venue-level frame should drop that venue's books (None = harmless)."""
    try:
        msg = json.loads(text or "")
    except ValueError:
        return "VENUE_FRAME_UNPARSEABLE"
    try:
        l2_book.normalize(venue, msg)
    except l2_book.MalformedFrame:
        return "VENUE_FRAME_MALFORMED"
    if isinstance(msg, dict) and ("error" in msg or msg.get("channel") == "error" or
                                  "error" in str(msg.get("type") or "")):
        return "VENUE_ERROR_FRAME"
    return None


class _Audit:
    """Evidence of one session, rebuilt by the verifier from the records themselves."""

    def __init__(self, sid, header):
        self.sid, self.header = sid, header or {}
        self.prev = genesis(sid)
        self.chain_ok, self.broken_at, self.records = True, None, 0
        self.ended, self.seal = False, None
        self.endpoints, self.transport, self.connected = {}, {}, set()
        self.first_book = {}
        self.lat = collections.defaultdict(list)
        self.no_ts = set()

    def add(self, r):
        if r.get("kind") == "session_end":
            self.ended = True
            seal = (r.get("payload") or {}).get("seal")
            key = os.environ.get(ATTEST_ENV)
            if seal is not None:
                self.seal = bool(key) and hmac.compare_digest(
                    str(seal), seal_of(key, self.sid, self.prev))
        h = chain_hash(self.prev, r)
        if r.get("h") != h and self.chain_ok:
            self.chain_ok, self.broken_at = False, r.get("n")
        self.prev = r.get("h") or h
        self.records += 1
        kind, venue = r.get("kind"), r.get("venue")
        p = r.get("payload") or {}
        if kind == "connect":
            self.connected.add(venue)
            if p.get("endpoint"):
                self.endpoints[venue] = p["endpoint"]
            self.transport[venue] = p.get("transport")
        elif kind == "disconnect":
            self.connected.discard(venue)
        elif kind == "raw_frame":
            try:
                evs = l2_book.normalize(venue, json.loads(p.get("frame") or ""))
            except (ValueError, TypeError, KeyError, AttributeError, IndexError):
                return
            for ev in evs:
                key = "%s|%s" % (venue, r.get("asset"))
                if key not in self.first_book:
                    self.first_book[key] = venue in self.connected and \
                        ev["kind"] == "snapshot"
                if ev.get("source_ts") is not None:
                    self.lat[venue].append(r["received"] - ev["source_ts"])
                else:
                    self.no_ts.add(venue)

    def summary(self):
        ev = dict(chain=dict(ok=self.chain_ok, records=self.records, broken_at=self.broken_at))
        if self.seal is not None:
            ev["seal"] = self.seal
        h = self.header
        code = h.get("code") or {}
        if code.get("files") and all(code["files"].values()):
            ev["code"] = code
        if h.get("adapter"):
            ev["adapter"] = h["adapter"]
        if self.endpoints:
            ev["endpoints"] = dict(self.endpoints)
        if self.transport and all(self.transport.values()):
            ev["transport"] = dict(self.transport)
        if self.first_book:
            ev["subscriptions"] = dict(self.first_book)
        c = h.get("clock") or {}
        if c.get("method") and isinstance(c.get("offset_s"), (int, float)):
            ev["clock"] = c
        if h.get("instruments"):
            ev["instruments"] = h["instruments"]
        vt = {}
        for v, xs in self.lat.items():
            xs = sorted(xs)
            vt[v] = "OK" if (xs[len(xs) // 2] <= MAX_APPARENT_LATENCY_S and
                             xs[0] >= -MAX_CLOCK_OFFSET_S - 0.05) else "INCONSISTENT"
        for v in self.no_ts - set(self.lat):
            vt[v] = "UNVERIFIABLE (no venue time)"
        if vt:
            ev["venue_time"] = vt
        return dict(header=h, ended=self.ended, evidence=ev)


def verify_store(root):
    """Read-only integrity audit of a store (nothing is written or moved): manifest
    sha256, segments, the per-session record hash chain, and the evidence each session
    carries (rebuilt from its records, never taken from the header's word)."""
    root = Path(check_root(root))
    entries, torn_manifest = _manifest(root)
    segs, problems, sessions = [], [], collections.OrderedDict()
    audits, orphans = collections.OrderedDict(), collections.Counter()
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
                audits[sid] = _Audit(sid, r.get("payload"))
            a = audits.get(sid)
            if a is None:
                orphans[sid] += 1
                continue
            a.add(r)
    for sid, a in audits.items():
        sessions[sid] = a.summary()
        if not a.chain_ok:
            problems.append("CHAIN_BROKEN %s at record n=%s" % (sid, a.broken_at))
            failed = True
    for sid, k in orphans.items():
        problems.append("ORPHAN_RECORDS %s: %d records without a session_start" % (sid, k))
        failed = True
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
EVIDENCE_ITEMS = ("chain", "seal", "code", "adapter", "endpoints", "transport",
                  "subscriptions", "clock", "instruments", "venue_time")
EXAMPLE_ADAPTER_SHA = "e" * 64


def example_complete_evidence():
    """An IN-MEMORY example of a complete evidence set, for the rule tests only. It is
    not evidence of anything and is never written to a store."""
    from v2 import ws_readonly
    return dict(
        chain=dict(ok=True, records=10, broken_at=None), seal=True,
        code=dict(files={f: "c" * 64 for f in CODE_FILES}, git_head=dict(ref="x", sha="y")),
        adapter=dict(name="EXAMPLE", version="0", code_sha256=EXAMPLE_ADAPTER_SHA),
        endpoints={v: ws_readonly.VENUES[v]["url"] for v in ("txflow", "hyperliquid")},
        transport={v: dict(tls_peer_sha256="EXAMPLE") for v in ("txflow", "hyperliquid")},
        subscriptions={"txflow|7": True, "hyperliquid|BTC": True},
        clock=dict(synced=True, offset_s=0.01, method="EXAMPLE"),
        instruments=[dict(venue="txflow", market="7", verified=True, evidence="EXAMPLE")],
        venue_time={"txflow": "OK", "hyperliquid": "OK"})


def evidence_reasons(ev, approved):
    """Why a session that DECLARES itself live is not proven live (empty = proven)."""
    from v2 import l2_adapters
    out = ["EVIDENCE_MISSING %s" % k for k in EVIDENCE_ITEMS if k not in ev]
    if "chain" in ev and not ev["chain"].get("ok"):
        out.append("EVIDENCE_CHAIN_BROKEN")
    if ev.get("seal") is False:
        out.append("EVIDENCE_SEAL_INVALID")
    if "code" in ev and not all((ev["code"].get("files") or {}).values()):
        out.append("EVIDENCE_CODE_UNHASHED")
    if "adapter" in ev and ev["adapter"].get("code_sha256") not in approved:
        out.append("EVIDENCE_ADAPTER_NOT_APPROVED")
    for v, url in (ev.get("endpoints") or {}).items():
        allowed = l2_adapters.ENDPOINTS.get(v)
        if url != allowed:
            out.append("EVIDENCE_ENDPOINT_NOT_ALLOWED %s" % v)
        if not (ev.get("transport") or {}).get(v):
            out.append("EVIDENCE_TRANSPORT_MISSING %s" % v)
    for k, ok in (ev.get("subscriptions") or {}).items():
        if not ok:
            out.append("EVIDENCE_SUBSCRIPTION_ORDER %s" % k)
    c = ev.get("clock")
    if c is not None and not (c.get("synced") and isinstance(c.get("offset_s"), (int, float))
                              and abs(c["offset_s"]) <= MAX_CLOCK_OFFSET_S):
        out.append("EVIDENCE_CLOCK_UNVERIFIED")
    for i in ev.get("instruments") or []:
        if not (i.get("verified") and i.get("evidence")):
            out.append("EVIDENCE_INSTRUMENT_UNVERIFIED %s|%s" % (i.get("venue"),
                                                                  i.get("market")))
    for v, st in (ev.get("venue_time") or {}).items():
        if st != "OK":
            out.append("EVIDENCE_VENUE_TIME %s %s" % (v, st))
    return out


def run_provenance(report, pair_reason, coverage, min_coverage, approved=None):
    """The replay label. A session's own `source` can only LOWER the label: a session
    that declares LIVE_PUBLIC_READONLY is accepted only with the full evidence chain
    (evidence_reasons), checked against the adapter allowlist in the repository."""
    approved = load_approved() if approved is None else set(approved)
    reasons = []
    if report["status"] != "OK":
        reasons.append("STORE_%s" % report["status"])
    if not report["sessions"]:
        reasons.append("NO_SESSION")
    for sid, s in report["sessions"].items():
        h = s.get("header") or {}
        if h.get("source") != LIVE_SOURCE:
            reasons.append("SOURCE_%s" % h.get("source"))
        else:
            reasons.extend(evidence_reasons(s.get("evidence") or {}, approved))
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
            if kind not in ("raw_frame", "raw_venue_frame"):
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
            if kind == "raw_venue_frame":
                # pong / ack / error / malformed frames: liveness only, but a frame that
                # cannot be read or reports an error may hide a lost book update
                why = _venue_frame_problem(venue, (r.get("payload") or {}).get("frame"))
                if why:
                    self.counts[why] += 1
                    invalidate(why, venue)
                continue
            key = (venue, market)
            if key not in books:
                continue
            try:
                msg = json.loads((r.get("payload") or {}).get("frame") or "")
            except ValueError:
                # not even JSON: it may have been a book update of this market
                self.counts["FRAME_UNPARSEABLE"] += 1
                books[key].invalidate("FRAME_UNPARSEABLE")
                continue
            try:
                evs = l2_book.normalize(venue, msg)
            except l2_book.MalformedFrame:
                # an unreadable book frame on this market: an update may be lost
                self.counts["FRAME_MALFORMED"] += 1
                books[key].invalidate("FRAME_MALFORMED")
                continue
            for ev in evs:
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
