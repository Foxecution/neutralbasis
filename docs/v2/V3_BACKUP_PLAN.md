# V3 backup and restore plan (prepared 2026-11-14; NOTHING executed)

PAPER ONLY. This is a plan; no file was copied, no bundle was created, and nothing was
pushed. D: and E: were not accessed. Every step below needs the owner's go-ahead.
- Push or merge: separately forbidden until the owner approves.
- Target medium: an owner decision.

## Inventory (read-only, 2026-11-14)

### Code (git, C:\Users\W10\nb-verify)

| item | state |
|---|---|
| remotes | `github` (GitHub repository) and `origin` = `C:\Users\W10\nb-backup\2026-11-10\neutralbasis-all.bundle` (a file on the same C: disk) |
| commits on no remote-tracking ref (last fetched state; GitHub not queried: no network) | 16 |
| **v3/pricegap** | **local only**: 40309b1, 1aecf1a, 5ef4083 and this phase's commit |
| other local-only branches | backup/pre-email-rewrite-2026-11-12 (3bc826f), v2/baseline-benchmark (4576d0e), v2/venue-policy (1612109; the memory notes say it is on GitHub, but the local remote-tracking ref is not up to date) |
| local/audit-fixes-2026-11-09 | ahead 51 / behind 38 of the bundle remote |
| existing bundles | `C:\Users\W10\nb-backup\2026-11-10\` contains a35b115, all and latest (2026-11-12), each about 1.3 MB, **on the same physical disk** |
| repo size | 3.25 MiB loose + 1.26 MiB pack |

### Data on C:

| item | size | backup |
|---|---|---|
| `C:\Users\W10\nb-pilot-loose\data\paper.sqlite3` (SOURCE pilot DB) + `-wal` 6.1 MB (frames not checkpointed) + `-shm` | 5.67 GB | **none** |
| `C:\Users\W10\nb-benchmark` (E0/E1/S0 reports, pilot extract `dataset.sqlite3`, SHA-256 5fb3f25a…) | 141 MB | none |
| `C:\Users\W10\nb-verify-venv` | 109 MB | rebuildable, no backup needed |
| a future L2 store | none yet | — |

### Data on E: (not accessed; from earlier notes)

The engine DB, about 29.6 GB, has **no backup**. E: is a failing disk; reading it is
forbidden in this phase.

### Finding (2026-11-14): source DB opened by tests

The pilot DB's `-shm` mtime changed to 2026-11-14 18:20 during a full test run. Three V2
test classes read the source DB with `mode=ro`, and SQLite updates `-shm` even when a WAL
database is opened read-only. The main file and the WAL kept their 2026-11-12 mtimes.
- Their bytes were not re-hashed: no earlier hash exists to compare with.
- **Fixed:** those classes now run only with `NB_V2_SOURCE_DB_TESTS=1`.
- **Guard:** an audit hook (`test_source_db_guard.py`) refuses, during any test run, a
  sqlite open of the pilot DB or of anything on D:/E:, before the file is opened.
- **Two more found by the guard:** its first full run caught two more tests that reach
  the pilot DB indirectly: `test_v2_phase13.ScannerDataTests` through `load_closes()`,
  and `test_v2_phase15_p6`, the recorded-stream replay, through `closes_db()`. Both are
  gated the same way. ScannerDataTests also runs when `NB_V2_CLOSES_FILE` points to an
  export.
- After that run, the source DB's mtimes were unchanged: the guard refused the open
  before SQLite touched the files.

## Plan

**0. Preconditions.**
- The owner names the target: an external disk or a cloud store. Never D:/E:; a copy on
  the same C: disk is not a backup.
- No writer runs. The pilot has been stopped since 2026-11-12; check its heartbeat before
  copying.

**1. Code.**
```
git -C C:\Users\W10\nb-verify bundle create <target>\nb-<date>-all.bundle --all
git bundle verify <target>\nb-<date>-all.bundle
certutil -hashfile <target>\nb-<date>-all.bundle SHA256    (record the hash)
```
- Restore check: `git clone <bundle> <empty C: folder>`, check out `v3/pricegap`, run the
  test suite; it must give the same count.
- GitHub push stays a separate owner decision.

**2. Source pilot DB (5.7 GB).**
- Copy `paper.sqlite3` **and** `paper.sqlite3-wal` together as files while no process has
  them open. The `-shm` file is not needed.
- Hash both, source and copy, with SHA-256. Hashing reads the files; it does not open
  SQLite.
- Open only the COPY, never the source.
- Never run sqlite `.backup` or `VACUUM INTO` on the source: both open it.

**3. nb-benchmark (141 MB).**
- Make an archive with a SHA-256 manifest of every file.
- The pilot extract's known hash `5fb3f25a…` must match after restore.

**4. L2 store (when recording is approved).**
- Every day, copy the newly SEALED segments, `manifest.jsonl` and `gaps.jsonl`.
- Never copy the open `.part` segment.
- The manifest's SHA-256 and the record hash chain let a restored copy be verified
  without trusting it.
- Retention uses the manifest's record times, not file mtimes (a restore changes mtimes).

**5. E: engine DB (29.6 GB).**
- An owner decision. Reading a failing disk can make it worse.
- If wanted, use a one-time image with a bad-block-tolerant tool to the external target,
  under explicit authorization.
- Not part of V3.

**6. Restore drill (before relying on any copy).**
- Restore to an empty C: folder.
- Check: bundle verify, SHA-256 match, `verify_store` = OK for an L2 store, and two
  `StoreReplay` runs with the same stream digest.
- Run the test suite from the restored clone.

**7. Cadence.**
- Code: after each phase commit.
- L2 segments: daily while recording.
- Source data: once, before any new pilot.
