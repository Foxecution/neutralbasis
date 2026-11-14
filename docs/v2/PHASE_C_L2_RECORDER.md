# Phase C: synchronized L2 recorder (offline preparation, V3)

## C3 adapter preparation

`v2/l2_adapters.py` now provides offline-testable Hyperliquid, Lighter Core and
Lighter RH adapters. Each session uses an injected connection and preserves venue
identity, raw book frames, acknowledgements, errors and connection evidence.
Reconnect tests cover fresh snapshots and sequence gaps. Error-frame tests advance
the replay clock past the error and check that every later sample has no usable
book until recovery. Live transport and venue-format verification remain pending.
The earlier open-item list below records the preceding C2 checkpoint.

**Status: architecture, storage, integrity, replay and provenance implemented and tested
OFFLINE. No connection was opened, no recorder was started, and no live source exists in
the code.**
- Recording needs the owner's approval: network, clock synchronization, the venue list.
- PAPER ONLY. Public market data only. No keys, signing or orders.

**Code.**
- `v2/l2_book.py`: deterministic book reconstruction from raw frames.
- `v2/l2_recorder.py`: L2Store, verify_store, StoreReplay, provenance, capacity.
- `tools/v3_preflight.py`: read-only machine preflight.

**Tests.**
- `test_l2_recorder.py` (20);
- `test_v3_preflight.py` (4).

**Reused.**
- `v2/recorder.py`: gzip segments, sha256 manifest, crash recovery, free-space guard.
- The frame formats already parsed by `v2/ws_readonly.py` and `v2/marketdata.SeqBook`.

## Architecture

```
venue WS / REST (FUTURE, needs approval)
        │ raw frame text, exactly as received
        ▼
L2Store.frame(venue, market, text)        ← only VERIFIED instruments (Registry)
  record = {kind: raw_frame, venue, asset: market, received: wall s,
            mono: monotonic s, session, n: per-session counter, payload: {frame}}
  + session_start {source, clock: {synced, offset_s, source}, quota, wanted}
  + connect / disconnect / subscribe / resubscribe, session_end
        │ v2.recorder: segments/<day>/<n>.part.jsonl.gz → sealed .jsonl.gz
        │ manifest.jsonl (sha256, bytes, lines, first/last), gaps.jsonl
        ▼
verify_store(root)  (read-only)  → OK / DEGRADED / FAILED + problems
        ▼
StoreReplay(root, registry, x, y)  → l2_book.L2Book per market → grid snapshots
        ▼
pricegap_grid.Grid (provenance decided AFTER the whole replay)
```

## Requirements → implementation

| requirement | implementation | test |
|---|---|---|
| real L2 snapshot + incremental records per venue | raw frames stored verbatim; `l2_book.normalize` for txflow (`l2BookDepth`), hyperliquid / tradexyz (`l2Book`), lighter_rh (`order_book`) | BookTests |
| venue timestamp + local receive timestamp | `received` (wall) and `mono` (monotonic) on every record; the venue time stays inside the raw frame (lighter's unit is NOT STATED: kept raw, `source_ts` None) | IntegrityTests |
| sequence continuity, gap detection | PREV_SEQ model: a delta's prev must equal the last seq; a gap, crossed book or delta without a snapshot → RESYNC_NEEDED | test_sequence_gap_needs_a_new_snapshot |
| snapshot recovery, reconnect | a book is VALID again only on a fresh snapshot; connect / disconnect / restart / clock jump invalidate | test_gap_and_reconnect_..., test_clock_jump_... |
| market / instrument identity | Registry: only VERIFIED instruments are recorded; a pair needs identical underlying, quote, settlement, contract type and multiplier (UNKNOWN is not identical); a frame whose market differs from its record → MARKET_MISMATCH | test_unverified_..., test_pair_identity_must_match |
| two-venue synchronization | per sample: both books VALID, each ≤ max_book_age_s old, within max_leg_skew_s; coverage ≥ min_coverage | test_a_silent_venue_breaks_synchronization |
| raw storage, checksum, deterministic replay | sha256 per sealed segment; replay of the same bytes gives the same stream digest | test_clean_store_verifies_and_replays_identically, test_a_tampered_segment_fails_closed |
| compressed format, retention, disk quota | gzip JSON lines (64 MB / 1 h segments); quota stops writing, never deletes; retention is explicit, by the manifest's record times | DiskTests |
| integrity after restart | an open segment is sealed as recovered; a torn tail is read as far as it decodes; sessions without session_end → UNCLEAN_STOP; status DEGRADED | test_restart_after_a_crash_... |
| fail-closed on source reliability | provenance rules below; any write error stops the store | ProvenanceRuleTests, test_a_write_error_... |

## Provenance rules (when a snapshot is real executable L2)

**Per book in a sample.** A book is included only if all of these hold; otherwise it is
left out, so the grid fails closed with BOOK_MISSING:
1. it comes from a book channel of a supported venue. Trades, marks, oracle, candles,
   asset contexts and RFQ quotes (variational) never make a book. arcus / risex REST
   books stay UNSUPPORTED until their frame format is verified;
2. it rests on a snapshot received **in the same session**, with unbroken continuity
   since (PREV_SEQ) or as a full snapshot (SNAPSHOT_ONLY);
3. it is not crossed and not empty;
4. its currency (`received` = as_of) is:
   - the last snapshot for SNAPSHOT_ONLY feeds;
   - the last frame from that venue's live connection for PREV_SEQ feeds;
5. the checksum is `NOT_AVAILABLE`: no venue checksum format is documented and
   implemented. This is stated on every book, never claimed as verified.

**Per replay.** The label is `RECORDED_SYNCHRONIZED_L2` only when **all** of these hold:
1. verify_store is OK: sha256 matches, nothing missing, unlisted or open, no torn or
   recovered segment, every session ended cleanly;
2. every session's source is `LIVE_PUBLIC_READONLY`. **A MOCK session never qualifies.**
   A LIVE session can only be opened with `live_approved=True` AND
   `NB_V3_L2_LIVE_APPROVED=1`;
3. every session states a synchronized clock with |offset| ≤ 0.25 s;
4. the pair identity is identical, as in the identity row of the table above;
5. synchronized coverage is ≥ min_coverage (0.9).

Otherwise the label is `RECORDED_DEGRADED` with the reasons, and the grid result is
INSUFFICIENT_EVIDENCE.

## Storage rules

- The root is an absolute **C:** path, checked on the string before any filesystem call.
  D: and E: are one failing disk and are never named, not even for metadata. A relative
  path is refused because it could resolve onto the E: working directory.
- Defaults:
  - quota: 8 GB of segments;
  - free-space floor: 5 GB;
  - segments: 64 MB or 1 h.
- When the disk fills, the recorder stops and records a gap; nothing is ever deleted
  automatically.

## 7-day capacity (ESTIMATE; no venue rate measured)

| scenario (assumed) | GB/day | GB 7 d | fits C: (16.6 GB free − 5 GB floor) | fits 8 GB quota |
|---|---|---|---|---|
| low: 2 pairs, snapshots 1/s, 20 levels, gzip 8× | 0.07 | **0.49** | yes | yes |
| mid: 2 pairs, deltas 5/s, gzip 6× | 0.58 | **4.03** | yes | yes |
| high: 5 pairs, deltas 20/s, gzip 5× | 10.4 | **72.6** | **no** | no |

The real rate must be measured in an approved one-hour pilot before a 7-day run. On
these numbers, a 7-day run is possible on C: for at most 2 pairs at moderate rates.

## Permissions needed before any live recording

1. **Network.** Read-only public WS / REST to the named venues only, through
   `v2/network_policy` and the frame allowlist in `v2/ws_readonly`. This needs the
   owner's written approval, with the venue and pair list.
2. **Clock.** Starting the Windows Time service and an NTP offset measurement. Both are
   system and network actions; today the service is STOPPED and the offset UNKNOWN.
3. **Storage.** A C: folder for the store, the quota, and a backup target (a second
   medium) for sealed segments.
4. **Live switch.** Setting `NB_V3_L2_LIVE_APPROVED=1` for that run only.
5. **Identity.** Verified identity rows for every recorded instrument. The quote policy
   for USD / USDC / USDG is an owner decision.
6. **Probe.** A one-hour pilot to measure message rates and the actual GB/day.

## Open items

- **Live connectors.** The live source adapters, which wire `ws_readonly.ReadOnlyWS` frames
  into `L2Store.frame`, are deliberately not written; that is the next phase, after
  approval.
- **Unsupported venues.** arcus / risex REST book formats, the tradexyz subscribe spelling
  and the lighter time unit are UNVERIFIED or NOT STATED.
- **Checksums.** No venue checksum is verified.

## Security gates (V3 phase C2)

### Storage path

`check_root` refuses, **on the string, before any filesystem call**:
- anything but `C:\…` or `\\?\C:\…`;
- UNC (`\\server`, `\\?\UNC\…`), device (`\\.\…`), volume GUID and `GLOBALROOT` paths;
- drive-relative paths (`C:x`);
- any `:` after the drive (alternate data stream or a second drive);
- reserved device names (CON, NUL, COM0–9, LPT0–9, CONIN$, …);
- a NUL character.

`..` is normalized and cannot leave `C:\`.

**Reparse points.** With the filesystem, on C: only and with `lstat` (nothing is ever
followed), every existing component of the root and every entry inside it must not be a
reparse point: junction, symlink or mount point. This is checked:
- at construction;
- after the recorder created its folders;
- before **every new segment** is opened.

A junction planted while recording stops the store, fail-closed and without writing into
it. The store must also sit on the C: volume (same `st_dev`).

**Tests.** They run under a guard that fails if any filesystem call names a path outside
C:. Junctions are created C: → C: only. The symlink test is skipped when the user may not
create symlinks; it was skipped here. Residual risk: a race between the check and the
open of a segment (TOCTOU), narrowed by re-checking at every segment open.

### LIVE provenance trust model

A session's declared `source` can only LOWER the label. A session that declares
`LIVE_PUBLIC_READONLY` is RECORDED only if the verifier, rebuilding the evidence from the
records themselves, finds all of the following:

| item | how it is produced | how it is checked |
|---|---|---|
| chain | every record carries `h = sha256(prev_h ‖ canonical record)`, from a per-session genesis | recomputed; a consistent rewrite of a segment *and* its manifest sha, or a deleted record → CHAIN_BROKEN → store FAILED |
| seal | `session_end` carries HMAC-SHA256(owner key `NB_V3_L2_ATTEST_KEY`, session ‖ chain head) | recomputed with the key; absent → EVIDENCE_MISSING seal |
| code | sha256 of l2_recorder / l2_book / network_policy / ws_readonly and the git HEAD, computed **by the store**, not passed by the caller | all present |
| adapter | the adapter's NAME, VERSION and the sha256 of its source file, computed by the store from the module | must be in `v2/l2_approved_adapters.json` (an owner-reviewed commit; **empty today**) |
| endpoints | the connect record's URL | must equal the `v2/ws_readonly.VENUES` URL of that venue (tradexyz → Hyperliquid) |
| transport | the connect record's TLS peer certificate sha256 (and server Date header) | present for every endpoint |
| subscriptions | — | the first book event of every market follows a connect of its venue and is a snapshot |
| clock | the header's measured clock: synced, offset_s, method | \|offset\| ≤ 0.25 s |
| instruments | the registry snapshot, written by the store | every instrument verified, with evidence |
| venue_time | — | per venue, median(receive − venue time) ≤ 2 s and none earlier than −0.3 s; a venue without venue time (lighter) is UNVERIFIABLE, which blocks RECORDED |

**Threat model.** The goal is to stop data being mislabelled (MOCK, replayed fixtures,
edited files or wrong endpoints presented as live). A process holding the owner's key and
an approved adapter could still forge a session; that is outside this model.

### Book reconstruction (defects fixed here, each reproduced first)

| defect | fix |
|---|---|
| a malformed book frame crashed the replay | `MalformedFrame`; the market's book is invalidated (FRAME_MALFORMED) |
| a non-JSON frame was only counted | it also invalidates its market (FRAME_UNPARSEABLE) |
| negative / NaN / inf / zero levels were accepted | BOOK_INVALID_LEVEL → resync |
| a delta without a sequence number was applied | SEQUENCE_MISSING → resync |
| an older PREV_SEQ snapshot replaced a newer book | STALE_SNAPSHOT_IGNORED (by seq) |
| a SNAPSHOT_ONLY snapshot without a time was accepted | SNAPSHOT_TIME_UNKNOWN → resync |
| a checksum in a frame looked like a verified one | kept as `checksum_raw`; the view says `checksum: NOT_AVAILABLE`, `checksum_in_frame_unverified: true` |

### Simulated fills

Every grid fill, tranche, result and RECORDED metric carries
`execution = SIMULATED_PAPER_FILL` and `fill_basis = DEPTH_WALK_ON_OBSERVED_BOOK`.
- The label says "SIMULATED fills (not exchange executions)".
- No order, trade, transaction or confirmation field exists.
- A fill computed from a real recorded book is still only a simulation: queue position,
  hidden liquidity, other traders and venue rejections are not modelled.
