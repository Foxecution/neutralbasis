# Price GAP forensic audit — WLD, SUI, UNI (V3 phase A, 2026-11-14)

PAPER ONLY. Every fill, fee and PnL below is SIMULATED by the pilot engine; nothing was
traded.

**Source.** `C:\Users\W10\nb-benchmark\pilot-2026-11-10_12\dataset.sqlite3`, the
extract of the 10–12 Nov pilot DBs.
- Read with `mode=ro&immutable=1`.
- SHA-256 `5fb3f25aa01ad2a3fdf79251be16ebebdcb6f9c76872e6cfb10925b27711510d` before and
  after (unchanged); no `-wal`, `-shm` or `-journal` file created.
- The source pilot DBs and E: were not touched.

**Tool.** `python -m tools.pricegap_forensics --dataset <path> --out reports/pricegap_v3/trade_forensics.json`.
Machine-readable result: `reports/pricegap_v3/trade_forensics.json`.

## Evidence available per trade

| | WLD (STRICT) | SUI (LOOSE) | UNI (LOOSE) |
|---|---|---|---|
| trade row + ledger (fees, price_pnl) | yes | yes | yes |
| entry fill events (venue, side, qty, price, time, fee rate, slippage, audit_id) | both legs | both legs | first leg only |
| decision record (gap, baseline, tiers, planned prices, RFQ flags) | yes (`kv wide_closed`) | **lost** (period reset) | **lost** |
| exit prices and times per leg | yes | **lost** | **lost** |
| raw book request/response (`audit_id`) | **not in the extract** (`audit` table of the source DB) | same | same |
| market_id / instrument_id | not recorded per trade | same | same |
| exchange book timestamp, clock skew, book age | not recorded | same | same |

## Per-trade result

| | WLD | SUI | UNI |
|---|---|---|---|
| legs | long LighterCore / short Extended | long Extended / short LighterCore | long Extended / Hyperliquid **not filled** |
| outcome | STRATEGY_EXIT | STRATEGY_EXIT | **LEG_RECOVERY: never a win, excluded from hit rate** |
| isRfq at entry | RECORDED_FALSE on both legs (engine metadata at decision; the source field is UNVERIFIED) | **RFQ_AT_ENTRY_UNKNOWN** | **RFQ_AT_ENTRY_UNKNOWN** |
| decision → first fill | 1.13 s | 5.33 s | 5.77 s |
| **first leg alone before the second filled** | **6.06 s** | 1.15 s | **10.47 s, then unwound** (unhedged 150.5 UNI) |
| exit leg gap | 0.11 s | UNKNOWN | — |
| planned vs filled | long 6.71 bp worse, short 0 bp | MISSING | MISSING |
| expected hold (decision) | 5 h | 3 h (entry text) | 5 h (entry text) |
| actual hold | 54 s | 2 min 36 s | 16 s |
| gross price PnL (before slippage) | $2.62 | $2.70 | $1.95 |
| slippage (inside price PnL) | $1.22 | $0.89 | $0.55 |
| fees | $1.06 | $1.06 | $0.50 |
| settled funding | $0 | $0 | $0 |
| **net** | **+$0.34** | **+$0.75** | **+$0.90 (directional luck)** |
| predicted net | $0.51 (decision) | $1.27 (OPEN event) | $0.27 (entry text only) |
| reconciliation | net, leg prices and ledger all match | net and ledger match; leg prices MISSING | net and ledger match |
| confidence | PARTIAL: decision, fills and exits recorded; books MISSING | PARTIAL: entry fills only | PARTIAL: entry fill only |

**Totals reproduced from raw rows:**
- 3 trades: price PnL $4.618, fees $2.619, net **$1.999**.
- 2 clean trades: net **$1.096**, fees $2.120, slippage $2.108.
- Clean net is 61.8 % of the predicted $1.774.

These match the reports (`+$1.99`, `+$1.10`, `~$2.12` fee, `~$2.11` slippage). Slippage
is booked once, inside price PnL; net = price PnL − fees.

## Findings

1. **The second leg can lag the first by seconds.**
   - WLD's Extended leg filled 6.06 s after the LighterCore leg; UNI's long stood alone
     for 10.5 s.
   - The engine fills the legs sequentially after each venue's latency (the configured
     floor or the venue's p90 round trip).
   - Nothing bounded that time before this audit.
2. **The reversion horizon was wrong by two orders of magnitude.**
   - The decisions expected 3–5 h, based on 4 hourly-close episodes in WLD's 30-day
     history; the gaps closed in 1–3 minutes.
   - Whether the entry gap was real or partly a book-timing artefact is
     **UNREPLAYABLE_MISSING_EVIDENCE**: the books behind `audit_id` 149226 / 149228 /
     149231 / 149232 / 149274 / 149279 (WLD) are not in the extract.
3. **Costs ate 72–87 % of the gross capture** (fees about 10.6 bp plus slippage 9–12 bp
   per round trip). The decision under-estimated execution drag.
4. **UNI is a leg risk event, not an arbitrage.** The Hyperliquid book could not fill
   the size within the 0.1 % IOC limit, the long was unwound after 10.5 s, and the
   +$0.90 came from price direction.
5. **LOOSE records lost their decision at period resets.** This is known and fixed in
   V2-0 (`entry_economics`). RFQ status at entry for SUI and UNI therefore cannot be
   proven, and today's Extended `isRfq` labels are NOT applied retroactively.

## Fixes made in this phase (fail-closed, tested)

| change | file | test |
|---|---|---|
| Entry refused before any fill when a leg venue's expected order delay exceeds `wide_max_leg_latency_s` (default 3.0 s, bounds 0.5–60): `UNSYNCHRONIZED_EXECUTION` | `wide_paper.py` (`leg_latency_reason`, `open`) | `test_pricegap_v3.LegLatencyGateTests` |
| Every opened position records `hedge_gap_s` (time the first leg stood alone) | `wide_paper.py` (`open`) | (field; covered by the open path) |
| V2 gate refuses legs whose books are more than `MAX_LEG_BOOK_SKEW_S` (5 s) apart on gate time or on the venues' own book time: `UNSYNCHRONIZED_BOOKS` | `v2/gates.py` (`leg_skew_reason`, `Gate.evaluate`) | `test_pricegap_v3.LegSkewTests` |
| Reproducible forensic tool, read-only and SHA-checked | `tools/pricegap_forensics.py` | `test_pricegap_v3.ForensicToolTests` (MOCK fixture) |

## What would complete this audit (owner decision)

The raw book answers behind the `audit_id`s are in the source pilot DBs:
- `C:\Users\W10\nb-pilot\data\paper.sqlite3`, 5.5 GB, STRICT;
- `nb-pilot-loose`, LOOSE.

These DBs were not opened. Reading only rows 149226–149279 (STRICT) and 241752–257557
(LOOSE) of their `audit` table with `mode=ro&immutable=1` would give:
- the bid/ask, depth, and the exchange-vs-receive times;
- the true book skew for WLD, SUI and UNI.
