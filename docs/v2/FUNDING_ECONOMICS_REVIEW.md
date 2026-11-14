# Funding and PnL review of the pilot PAPER trades (V3 phase F, 2026-11-14)

PAPER ONLY: every number is a SIMULATED trade result, not trading PnL.

**Source.** The pilot extract `pilot-2026-11-10_12/dataset.sqlite3`.
- Read with `mode=ro&immutable=1`; SHA-256 `5fb3f25a…` unchanged.
- The source pilot DBs were not opened.

**Tool and output.** `python -m tools.paper_pnl_review --dataset <path> --out reports/pricegap_v3/paper_pnl_review.json`.
For every trade:
- net = price PnL + settled funding − fees (reconciles on 15 of 15);
- the trade's funding column = the sum of its ledger funding rows (15 of 15).

## Decomposition (USD)

| | trades | net | market move (before execution cost) | slippage (inside price PnL) | fees | funding SETTLED | funding SETTLED, estimated price | pending at close (NOT counted) |
|---|---|---|---|---|---|---|---|---|
| all | 15 | **−19.13** | +6.03 | 11.63 | 15.11 | +1.53 | +0.05 | 4 payments |
| funding | 12 | **−21.13** | −1.24 | 8.98 | 12.49 | +1.53 | +0.05 | 4 payments |
| convergence | 3 | **+2.00** | +7.27 | 2.65 | 2.62 | 0 | 0 | 0 |

**By outcome:**
- MANUAL_CLOSE: 10 trades, −19.67.
- STRATEGY_EXIT: 3 trades, −0.35. This is WLD +0.34, SUI +0.75 and SOL (funding) −1.45.
- LEG_RECOVERY: 2 trades, +0.89. This is UNI +0.90 and ONDO −0.01. **They are reported apart and are never a strategy win.**
- Two-leg net: −20.02.

**Funding never counted:** the 4 pending payments were not settled when the trade
closed. They are listed, not added, and no unrealized funding is part of any net.

## Expected vs realized (per trade)

The predicted net comes from the engine's OPEN event. Its horizon was 24 h for STRICT and
168 h for LOOSE (horizons from `docs/v2/PILOT_BASELINE.md`; the extract's period config
does not store `wide_horizon`).

| asset | strategy | outcome | predicted | realized | hold |
|---|---|---|---|---|---|
| SOL | funding | MANUAL | +1.40 | −1.84 | 21.0 h |
| DOGE | funding | MANUAL | +0.04 | −2.27 | 20.6 h |
| ONDO | funding | LEG_RECOVERY | — | −0.01 | 10 s |
| ONDO | funding | MANUAL | +0.00 | −0.00 | 15.3 h |
| WLD | convergence | STRATEGY | +0.51 | +0.34 | 54 s |
| XRP | funding | MANUAL | +0.74 | −2.27 | 6.1 h |
| PUMP | funding | MANUAL | +0.08 | −3.17 | 6.1 h |
| ONDO | funding | MANUAL | +0.09 | −3.75 | 5.8 h |
| BTC | funding | MANUAL | +0.14 | −1.72 | 4.7 h |
| AVAX | funding | MANUAL | +0.30 | −0.30 | 4.4 h |
| SUI | convergence | STRATEGY | +1.27 | +0.75 | 2.6 min |
| SOL | funding | STRATEGY | +0.60 | −1.45 | 2.4 h |
| UNI | convergence | LEG_RECOVERY | — | +0.90 | 16 s |
| DOGE | funding | MANUAL | +0.06 | −2.38 | 11 min |
| BTC | funding | MANUAL | +0.14 | −1.97 | 25 min |

## What reduced the result most (two-leg trades, evidence)

1. **Fees: −$14.61**, the largest single reducer (taker on every one of the four fills).
2. **Slippage: −$11.08** against the mid, inside price PnL.
3. Funding added only +$1.58 over all holds. The market move was +$4.08.

**Funding trades are structurally short of their break-even.** At the carry each trade
actually realized, repaying its own fees + slippage would have taken 17, 20, 53, 66, 92,
143, 176 and 4,286 hours. This is an extrapolation of the observed hourly carry, not a
price simulation. The median manual hold was 6.1 h. The predicted nets assumed the full
168 h horizon, and 10 of 12 funding trades were closed manually long before it.
**Manual closes are not the strategy's own exits.** The counterfactual of holding to the
horizon is NOT simulated (the unobserved prices are not invented).

## Strategy improvements the evidence supports (not yet validated)

| issue (evidence) | improvement | status |
|---|---|---|
| fees are the #1 reducer (−$14.61) | maker or lower-fee routes, fee tiers per venue | UNVERIFIED: maker fills are not modelled, and fee tiers depend on the account |
| cost repay time ≫ hold (median ≈ 80 h over the 8 trades with positive carry, vs a 6.1 h median manual hold) | the break-even gate (V2-0 `wide_max_breakeven_hours=24`) refuses such entries; under it none of these 12 would have opened | in place since V2-0 |
| slippage 5–15 bp per $1k | size by visible depth; refuse when the walk exceeds the target | depth walk exists; a size-to-depth rule is not yet a gate |
| leg risk (UNI, ONDO; WLD second leg +6 s) | pre-entry latency gate + real-time hedge cap (V3) | done, tested (`wide_max_leg_latency_s`, `wide_max_unhedged_s`) |
| manual closes hide the strategy | outcome classes keep MANUAL_CLOSE apart | in place (V2-0) |
