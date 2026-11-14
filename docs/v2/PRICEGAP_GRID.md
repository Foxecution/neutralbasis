# Price GAP adaptive grid (V3 phase D)

**Status: mechanics implemented and tested; performance INSUFFICIENT_EVIDENCE.** No
synchronized executable L2 history exists for any pair, so nothing here says whether the
grid earns money. The module is research-only and OFF: neither the desk nor the V2
runtime calls it. PAPER ONLY.

**Code and tests.**
- Code: `v2/pricegap_grid.py`.
- Tests: `test_pricegap_grid.py` (11 MOCK mechanics tests; **not a backtest**).
- Real-clock hedge tests of the desk: `test_pricegap_v3_exec.py` (5).

## Data contract

The input is a time-ordered stream of **synchronized executable order books** for one
verified pair:
- each book: `bids` / `asks` with sizes, `received`, the venue `ts`, and
  `kind ∈ {executable_l2, executable_bbo}`;
- a provenance label.

Only `RECORDED_SYNCHRONIZED_L2` unlocks metrics. Any other provenance is executed for
testing only, labelled "NOT A BACKTEST" and marked `INSUFFICIENT_EVIDENCE`.

A snapshot carries a decision only if all of the following hold; otherwise it is
fail-closed and counted per reason:
- both books are executable (not mark, oracle, last or close) → `PRICE_SOURCE_NOT_EXECUTABLE`;
- both books are present and non-empty → `BOOK_MISSING`, `BOOK_EMPTY`;
- neither book is crossed → `BOOK_CROSSED`;
- neither book is time-stamped after the decision → `BOOK_FROM_FUTURE`;
- neither book is older than `max_book_age_s` → `BOOK_STALE`;
- the two books are within `max_leg_skew_s` of each other → `UNSYNCHRONIZED_BOOKS`.

## Levels

- **Gap.** Gaps are always executable: entering long X / short Y uses ln(Y.bid / X.ask);
  exiting uses ln(Y.ask / X.bid). Never mids, marks or closes.
- **Window.** Levels are computed per direction from valid snapshots in the last
  `history_s` (7 d) strictly **before** the refresh time. Refresh is hourly.
- **Insufficient history.** Fewer than `min_history_points`, or coverage below
  `min_coverage` → `INSUFFICIENT_HISTORY`, no entry.
- **Levels and cost floor.** Levels are quantiles of the entry gap (default 0.80 / 0.90 /
  0.97). Each is **lifted to a cost floor**: the typical exit gap + four taker fees +
  the net target per tranche. Levels then stay increasing by at least one MAD (≥ 1 bp).
  A top-decile gap that cannot pay its costs is not a level. The 7-day min / max and the
  raw quantiles are logged with each refresh.

## Independent tranches

Each crossed level opens one tranche with its own:
- id, qty;
- four fills plus any unwinds;
- fees, slippage, price PnL, net;
- hedge gap, exit reason and outcome.

A tranche exits only together with its own two legs:
- **STRATEGY_EXIT** when the depth-walked exit value minus all four fees reaches
  `net_target_usd`;
- **RISK_EXIT / STOP** when the gap widens `stop_bp` past its 7-day maximum;
- **RISK_EXIT / TIME** after `max_hold_s`.

An exit leg that cannot fill fully leaves the tranche `EXIT_INCOMPLETE`. It is visible,
never silently closed.

## Capital and risk

- Tranche size: fixed USDC notional per leg, `tranche_usdc`.
- Reserve: the margin of open tranches stays ≤ `capital_usdc × (1 − reserve_frac)`
  (default reserve 30 %, configurable) → `RESERVE_CAPITAL`.
- `max_open_tranches` → `MAX_OPEN_TRANCHES`.

Correlated tranches on the same pair count against one budget. A global asset and venue
exposure limit across pairs is **not yet implemented**; that is next, with the replay
tool.

## Execution

- **Decision and fills.** The decision is taken on snapshot i. Leg 1 fills on the first
  valid snapshot at or after t + latency(venue 1). Leg 2 fills at or after leg 1's fill
  time + latency(venue 2). Both are depth walks with taker fees.
- **Leg 2 size.** Leg 2 is capped at leg 1's quantity. A partial leg 2 unwinds leg 1's
  excess at once.
- **Leg 2 fails.** If leg 2 fills nothing, or later than `max_unhedged_s`
  (HEDGE_TIMEOUT), leg 1 is unwound → **LEG_RECOVERY, never a win**.

## Tests (MOCK, mechanics only)

All in `test_pricegap_grid.py`:
- no history → no entry;
- MOCK is never a backtest;
- two levels → two independent tranches, each with four fills and its own net ≥ target;
- the exit waits for the net target;
- **no lookahead**: replacing every later snapshot with garbage leaves the first decision
  identical, and the decision-time spike is not in its levels;
- bad books fail closed: missing, non-executable, crossed, stale, unsynchronized,
  future-stamped;
- a partial leg 2 unwinds the excess;
- no leg 2 → LEG_RECOVERY;
- a late leg 2 → HEDGE_TIMEOUT recovery;
- the reserve caps open tranches;
- only RECORDED provenance unlocks metrics.

## What is needed for a real A/B (baseline vs grid)

1. **Recorded synchronized L2** for the candidate pairs: at least 5 levels per side, venue
   and receive times, ≤ 60 s sampling (preferably streams), and enough weeks for a
   train / validation / test split with embargo. This needs the Faz C recorder (owner
   approval, clock and storage).
2. **Baseline A as an exact replay on the same stream.** The legacy desk's convergence
   uses hourly candle closes, so it must either be fed the same book-mid history or be
   reported as not comparable.
3. **Cost and latency sensitivity** (fees 1× / 1.5× / 2×, latency) and a one-leg-failure
   stress on the recorded data.
