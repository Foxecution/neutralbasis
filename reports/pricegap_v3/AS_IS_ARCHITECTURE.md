# As-is architecture and version map (V3 start, 2026-11-14)

## Repository

| item | value |
|---|---|
| working copy | `C:\Users\W10\nb-verify` (`E:\NeutralBasis` NOT used: failing disk, owner ban) |
| branch | `v3/pricegap`, created from `v2/venue-policy` at 1612109 (= GitHub `v2/venue-policy`) |
| tree at start | clean, no stash |
| GitHub main | e8a0e7b (from the earlier push records; `main` is not fetched locally, no network used) |
| other local branches | `v2/baseline-benchmark` 4576d0e, `local/audit-fixes-2026-11-09` e8a0e7b, `backup/pre-email-rewrite-2026-11-12` |
| suite at start | `python -m unittest discover -p "test_*.py"`: 1266 tests OK, 2 skipped, rc 0 (247 s) |

## Code named in the V3 brief

All FOUND:
- `wide_paper.py` (4.7k lines): the desk, both paper strategies, sequential two-leg IOC
  fills, unwind and recovery;
- `extended_rfq.py`, `rfq_trace.py`: Extended RFQ book stream and trace;
- `risk_scan.py`, `connectors.py`, `capabilities.py`, `wide_markets.py`;
- `marketdata/canonical.py`, `marketdata/venues.py`;
- `pilot/network_guard.py`, `pilot/pair_parity.py`;
- `tools/phase1_recorder/`.

V2 layer: `v2/` (collector, gates, `fill_guard`, `paper_engine`, `marketdata`,
`ratecoord`, `recorder`).

The docs named in the brief are all FOUND: `PILOT_BASELINE.md`, `BENCHMARK.md`,
`V2_0_REPORT.md`, `27_*`, `30_*`, `31_*`, `53_*`.

## Data paths

| path | status |
|---|---|
| `E:\NeutralBasis-Handoff\`, `E:\NeutralBasis\diagnostics\`, `E:\NeutralBasis-Data\phase1-evidence` | **NOT CHECKED**: E: is off-limits (owner) |
| `neutralbasis_venue_probe_results*.json`, `neutralbasis_stage2/3_results.json` | NOT FOUND on C: (only E: candidates exist) |
| `C:\Users\W10\nb-benchmark\pilot-2026-11-10_12\dataset.sqlite3` | FOUND; read-only, SHA-checked |
| `C:\Users\W10\nb-pilot`, `nb-pilot-loose` (5+ GB source DBs) | FOUND; not opened |
| `C:\Users\W10\nb-benchmark\` (snapshots, closes, E0/E1 reports) | FOUND |

## Two-leg execution path (as-is, `wide_paper.WidePaper.open`)

1. Decision: planned prices from the books read at deep-check time.
2. Leg 1 (long): sleep `latency(venue)`, IOC at planned × (1 + 0.1 %) on a fresh book;
   the shared `fill_guard` price check runs.
3. Leg 2 (short): the same, sized to leg 1's fill. A partial leg 2 unwinds the excess of
   leg 1 at once.
4. A leg 2 that fills nothing raises an error → recovery closes leg 1 (`LEG_RECOVERY`).

What was missing:
- no bound on the time leg 1 stands alone;
- no check that the two legs' books are simultaneous.

Both are fixed in V3 phase A.
