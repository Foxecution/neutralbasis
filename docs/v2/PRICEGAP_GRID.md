# Price GAP adaptive grid (V3 phase D, hardened in V3 phase D2)

**Status: mechanics implemented and tested; performance INSUFFICIENT_EVIDENCE.** No
synchronized executable L2 history exists for any pair, so nothing here says whether the
grid earns money. The module is research-only and OFF: neither the desk nor the V2
runtime calls it. PAPER ONLY.

**Code and tests.**
- Code: `v2/pricegap_grid.py`.
- Tests (MOCK, mechanics only; **not a backtest**):
  - `test_pricegap_grid.py` (11);
  - `test_pricegap_grid_safety.py` (19, phase D2 regressions);
  - `test_pricegap_v3_exec.py` (5, the desk's real-clock hedge cap).
- Recorded input: `v2/l2_recorder.py` (`docs/v2/PHASE_C_L2_RECORDER.md`).

## Data contract

The input is a time-ordered stream of **synchronized executable order books** for one
verified pair:
- each book: `bids` / `asks` with sizes, `received`, the venue `ts`, and
  `kind ∈ {executable_l2, executable_bbo}`;
- optional settled-funding events: `ts`, `kind="funding"`, `venue`, `rate` (the fraction
  of notional a long pays), and `px`. An event without `px` is not booked
  (FUNDING_UNVALUED). Without events, funding is reported as NOT_PROVIDED.
- a provenance label.

Only `RECORDED_SYNCHRONIZED_L2` unlocks metrics. Every other label, including a recorded
store that is RECORDED_DEGRADED, is executed for testing only, labelled
"NOT A BACKTEST" and marked `INSUFFICIENT_EVIDENCE`.

A snapshot carries a decision only if all of the following hold; otherwise it is
fail-closed and the reason is counted:
- both books are executable (not mark, oracle, last or close) → `PRICE_SOURCE_NOT_EXECUTABLE`;
- both books are present and non-empty → `BOOK_MISSING`, `BOOK_EMPTY`;
- neither book is crossed → `BOOK_CROSSED`;
- neither book is time-stamped after the decision → `BOOK_FROM_FUTURE`;
- neither book is older than `max_book_age_s` → `BOOK_STALE`;
- the two books are within `max_leg_skew_s` of each other → `UNSYNCHRONIZED_BOOKS`.

## Replay engine (phase D2)

**One clock for all grids.** `replay(grids)` merges every grid's stream items and order
arrivals in a single heap by time. At equal time, a stream item comes first.
- Streams are read lazily, so a grid never holds a snapshot before its time.
- A stream that goes back in time is refused (STREAM_NOT_CHRONOLOGICAL).

**Orders arrive later.** An order sent at t arrives at t + latency(venue). It fills there,
on the latest book of that venue received at or before the arrival.
- If that book is missing, empty, crossed or older than `max_book_age_s` at the arrival,
  the order fills nothing.
- If the data ends before the arrival, the order stays in flight; it is not invented.

**Liquidity is consumed once.** A book version's depth is used once: a second tranche on
the same snapshot walks only what is left. The next snapshot of that venue restores the
depth, because the recorded market never saw our paper orders.

**Order of legs.**
- Entry: leg 1 (long) is sent at the decision; leg 2 (short) is sent when leg 1 fills.
  If latency(leg 2) is above `max_unhedged_s`, leg 2 is not sent (HEDGE_TIMEOUT) and the
  tranche goes to RECOVERY.
- Exit: both closing orders are sent together.

## Levels

- **Gap.** Gaps are always executable: entering long X / short Y uses ln(Y.bid / X.ask);
  exiting uses ln(Y.ask / X.bid). Never mids, marks or closes.
- **Window.** Levels are computed per direction from the valid snapshots *already
  received* in the last `history_s` (7 d) strictly **before** the refresh time. Refresh
  is hourly.
- **Insufficient history.** Fewer than `min_history_points`, or coverage below
  `min_coverage` → `INSUFFICIENT_HISTORY`, no entry.
- **Levels and cost floor.** Levels are quantiles of the entry gap (default 0.80 / 0.90 /
  0.97). Each is **lifted to a cost floor**: the typical exit gap + four taker fees +
  the net target per tranche. Levels then stay increasing by at least one MAD (≥ 1 bp).
  The 7-day min / max and the raw quantiles are logged with each refresh.

## Independent tranches: states

| state | meaning | margin + exposure held |
|---|---|---|
| PENDING | decided; leg 1 in flight | yes |
| PARTIALLY_FILLED | one leg filled and the other in flight, or a partial leg 2 whose leg-1 excess is being unwound | yes |
| FILLED | both legs hedged at equal quantity | yes |
| EXITING | both closing orders in flight | yes |
| EXIT_INCOMPLETE | a closing order filled short; the remaining legs are kept and re-sent on every new book (`exit_recovery`) | yes |
| RECOVERY | leg 2 failed (nothing filled, no valid book, or HEDGE_TIMEOUT); leg 1 is unwound, re-sent until flat | yes |
| CLOSED / CANCELLED | terminal; CANCELLED means leg 1 filled nothing, so it is not a trade | released |

**Status history.** Each tranche records its status history with times.

**Remaining position.** Each leg keeps its open quantity and average entry price, so a
partial exit leaves the exact remaining quantity, `unhedged_qty`, margin and exposure.

**Stuck recovery.** A recovery older than `max_recovery_s` is flagged **STUCK**. It stays
live, visible and retried, and keeps its capital.

## Outcomes (strategy and recovery kept apart)

- **Strategy results:** STRATEGY_EXIT (net target reached) and RISK_EXIT (STOP / TIME),
  only when the exit completed on its first attempt.
- **Never strategy results or wins:**
  - EXIT_RECOVERY (an exit that had to be recovered);
  - LEG_RECOVERY (one leg unwound).
- **Metrics (RECORDED only)** use strategy outcomes only. The recovery nets are reported
  apart, together with the recovery cost that sits inside strategy trades (a partial
  leg-2 unwind).

## Costs per tranche

The following are kept apart:
- `fees_strategy` / `fees_recovery`;
- `slippage_strategy` / `slippage_recovery` (informational: already inside the fill prices);
- `price_pnl_strategy` / `price_pnl_recovery` (realized per leg against its average entry);
- `funding` with `funding_status` (PROVIDED / PARTIAL / NOT_PROVIDED).

net = price_pnl_strategy + price_pnl_recovery + funding − fees_strategy − fees_recovery.

## Capital and exposure

- **Tranche size.** Fixed USDC notional per leg, `tranche_usdc`.
- **Reserve and open tranches.** Every **live** state (PENDING … RECOVERY) holds the
  tranche margin until CLOSED or CANCELLED. The margin of live tranches stays
  ≤ `capital_usdc × (1 − reserve_frac)` → `RESERVE_CAPITAL`. `max_open_tranches` counts
  live tranches → `MAX_OPEN_TRANCHES`.
- **Global exposure (`ExposureBook`, shared across pairs on one replay clock).** Limits
  can be set per asset (`max_asset_usd`), per venue (`max_venue_usd`) and per position
  (`max_position_usd`, one leg).
  - Reservation is the planned leg notional, taken at the decision and released only at
    CLOSED or CANCELLED.
  - An unknown asset under an asset limit is refused (EXPOSURE_ASSET_UNKNOWN).

## Engineering defects fixed in D2 (each reproduced first)

| # | defect in the first version | now |
|---|---|---|
| 1 | fills looked ahead: `enter()` / `close()` took the first snapshot at or after t + latency at decision time (the +90 s fill used the +120 s book) | event-driven arrival on the latest book at or before the arrival |
| 2 | a tranche was OPEN at decision time; exits were evaluated before its entry filled, using entry prices from the future | PENDING → PARTIALLY_FILLED → FILLED; exits only from FILLED |
| 3 | an incomplete unwind closed the tranche (residual exposure lost; capital freed, so 3 tranches on capital for 1) | RECOVERY until flat; margin and exposure kept |
| 4 | the same book depth was reused by every tranche (2 × 10 lots from 15) | per-version liquidity consumption |
| 5 | a partial exit left `qty` unchanged and EXIT_INCOMPLETE was never retried | per-leg remaining quantity; exit_recovery retries; EXIT_RECOVERY outcome |
| 6 | the reserve counted OPEN only | all live states |
| 7 | no global exposure, no funding field, hedge costs mixed in | ExposureBook, funding events, cost buckets |

## What is needed for a real A/B (baseline vs grid)

1. **Recorded synchronized L2** for the candidate pairs: at least 5 levels per side, venue
   and receive times, ≤ 60 s sampling (preferably streams), and enough weeks for a
   train / validation / test split with embargo. This needs the phase C recorder run
   (owner approval, clock synchronization and storage).
2. **Baseline A as an exact replay on the same stream.** The legacy desk's convergence
   uses hourly candle closes, so it must either be fed the same book-mid history or be
   reported as not comparable.
3. **Cost and latency sensitivity** (fees 1× / 1.5× / 2×, latency) and a one-leg-failure
   stress on the recorded data.
