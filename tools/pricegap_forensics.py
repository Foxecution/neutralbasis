r"""Price GAP forensic audit of the pilot's convergence trades (V3 phase A). PAPER ONLY.

Reads the extracted pilot dataset READ-ONLY (sqlite URI mode=ro&immutable=1: no write, no
WAL/journal) and proves it unchanged with SHA-256 before and after. No network.

  python -m tools.pricegap_forensics --dataset C:\...\pilot-2026-11-10_12\dataset.sqlite3
         --out reports\pricegap_v3\trade_forensics.json

Per trade it joins what the dataset holds: the trade row, the engine events (FILL /
OPEN / RECOVERY / CLOSE, legacy names WIDE_*), the ledger rows and, when the period was
not reset, the closed-position record with its decision (kv wide_closed). Fields the
dataset does not hold are reported UNKNOWN or UNREPLAYABLE_MISSING_EVIDENCE, never
filled in. The raw request/response (book) records referenced by `audit_id` live in the
source pilot DB's `audit` table, which the extract does not contain.
"""
import argparse
import hashlib
import json
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

UNKNOWN = "UNKNOWN"
MISSING = "UNREPLAYABLE_MISSING_EVIDENCE"
RFQ_UNKNOWN = "RFQ_AT_ENTRY_UNKNOWN"
LEG_RECOVERY_PREFIX = "Bacak kurtarma"          # wide_paper.LEG_RECOVERY_PREFIX
FILL_TOLERANCE = 0.001                          # bot.FILL_TOLERANCE (IOC limit)
EXTRA_SLIPPAGE = 0.0001                         # wide_paper Desk.extra_slippage
TOL = 1e-6


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def connect_ro(path):
    uri = "file:" + Path(path).resolve().as_posix() + "?mode=ro&immutable=1"
    return sqlite3.connect(uri, uri=True)


def utc(t):
    return None if t is None else time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(t)) + \
        (".%03dZ" % int(round((t % 1) * 1000)) if t % 1 else "Z")


def ms(a, b):
    return None if a is None or b is None else round((b - a) * 1000, 1)


def bp(x, ref):
    return None if x is None or not ref else round((x / ref - 1) * 1e4, 2)


def outcome(trade, legs_filled):
    reason = trade.get("reason") or ""
    if legs_filled < 2 or reason.startswith(LEG_RECOVERY_PREFIX):
        return "LEG_RECOVERY"
    return "STRATEGY_EXIT"


def load(con):
    trades = []
    for row in con.execute("select pilot, id, period_id, strategy, asset, long, short, "
                           "opened, closed_at, size, price_pnl, funding, fees, net, reason, "
                           "body from trades where strategy='convergence' order by opened"):
        keys = ("pilot", "id", "period", "strategy", "asset", "long", "short", "opened",
                "closed_at", "size", "price_pnl", "funding", "fees", "net", "reason", "body")
        t = dict(zip(keys, row))
        t["body"] = json.loads(t["body"] or "{}")
        trades.append(t)
    closed = {}
    for pilot, v in con.execute("select pilot, v from kv where k='wide_closed'"):
        for x in json.loads(v or "[]"):
            closed[(pilot, x.get("id"))] = x
    return trades, closed


def events_for(con, pilot, pid, t0, t1):
    out = []
    for i, ts, kind, body in con.execute(
            "select id, ts, kind, body from events where pilot=? and ts between ? and ? "
            "order by ts", (pilot, t0 - 120, t1 + 120)):
        b = json.loads(body or "{}")
        if b.get("position") == pid:
            out.append(dict(id=i, ts=ts, kind=kind, body=b))
    return out


def ledger_for(con, pilot, pid):
    return [dict(key=k, ts=ts, kind=kind, amount=amt) for k, ts, kind, amt in con.execute(
        "select event_key, ts, kind, amount from ledger_events where pilot=? and position=?",
        (pilot, pid))]


def forensic(t, evs, ledger, rec, dataset, digest):
    fills = [e["body"]["leg"] for e in evs if e["kind"] in ("WIDE_FILL", "FILL")]
    by_side = {f["side"]: f for f in fills}
    first = min(fills, key=lambda f: f["entered"]) if fills else None
    second = max(fills, key=lambda f: f["entered"]) if len(fills) > 1 else None
    rec_legs = {x["side"]: x for x in (rec or {}).get("legs", [])}
    decision = (rec or {}).get("decision")
    close_ev = next((e for e in evs if e["kind"] in ("WIDE_CLOSE", "CLOSE")), None)
    recov_ev = next((e for e in evs if e["kind"] in ("WIDE_RECOVERY", "RECOVERY")), None)
    oc = outcome(t, len(fills))
    q1 = first["qty"] if first else 0.0
    q2 = second["qty"] if second else 0.0
    if oc == "LEG_RECOVERY" and second is None:
        unhedged_qty = q1
        end = close_ev["ts"] if close_ev else t["closed_at"]
        unhedged_ms = ms(first["entered"], end) if first else None
    else:
        unhedged_qty = abs(q1 - q2)
        unhedged_ms = ms(first["entered"], second["entered"]) if second else None

    def rfq(side):
        if decision is None:
            return RFQ_UNKNOWN
        v = decision.get("rfq_" + side)
        if v is None:
            return RFQ_UNKNOWN
        return ("RECORDED_TRUE" if v else "RECORDED_FALSE") + \
            " (engine market metadata at decision; source field UNVERIFIED)"

    body = t["body"]
    slip = body.get("slippage")
    gross = None if slip is None else t["price_pnl"] + slip
    # reconciliation: net = price_pnl (fills already include slippage) - fees + funding
    recon_net = t["price_pnl"] - t["fees"] + (t["funding"] or 0.0)
    recompute = None
    if all(s in rec_legs and rec_legs[s].get("exit") is not None for s in ("long", "short")):
        L, S = rec_legs["long"], rec_legs["short"]
        recompute = L["qty"] * (L["exit"] - L["entry"]) + S["qty"] * (S["entry"] - S["exit"])
    planned = {}
    if decision:
        for side, key in (("long", "entry_long"), ("short", "entry_short")):
            f = by_side.get(side)
            if f and decision.get(key):
                planned[side] = dict(planned=decision[key], filled=f["entry"],
                                     worse_bp=round(((f["entry"] / decision[key]) - 1) * 1e4 *
                                                    (1 if side == "long" else -1), 2))
    ledger_kinds = {x["kind"]: x["amount"] for x in ledger}
    out = dict(
        trade_id=t["id"], pilot=t["pilot"], strategy=t["strategy"], asset=t["asset"],
        venue_long=t["long"], venue_short=t["short"],
        market_id_long=UNKNOWN, market_id_short=UNKNOWN,
        instrument_id_long=UNKNOWN, instrument_id_short=UNKNOWN,
        market_type="perp (engine scope; not recorded per trade)",
        isRfq_at_entry=dict(long=rfq("long"), short=rfq("short")),
        decision_utc=utc(t["opened"]), entry_utc=utc(first["entered"]) if first else None,
        exit_utc=utc(t["closed_at"]),
        clock_skew_ms=UNKNOWN, book_age_ms=UNKNOWN, bid_ask=MISSING, depth_at_size=MISSING,
        book_audit_ids=dict(decision=(decision or {}).get("audit_ids"),
                            entry={f["side"]: f.get("audit_id") for f in fills},
                            exit={s: x.get("exit_audit_id") for s, x in rec_legs.items()}),
        limit_tolerance="IOC at planned price x (1 +/- %.3f) (bot.FILL_TOLERANCE)" % FILL_TOLERANCE,
        slippage_assumption="visible-book walk + %.0f bp extra per fill; leg delay = max(floor, "
                            "venue p90 RTT)" % (EXTRA_SLIPPAGE * 1e4),
        decision_to_first_fill_ms=ms(t["opened"], first["entered"]) if first else None,
        first_leg=dict(venue=first["venue"], side=first["side"], qty=q1, entry=first["entry"],
                       entered_utc=utc(first["entered"])) if first else None,
        second_leg=dict(venue=second["venue"], side=second["side"], qty=q2,
                        entry=second["entry"], entered_utc=utc(second["entered"]))
        if second else dict(venue=t["short"] or "(not filled)", qty=0.0,
                            failure=(recov_ev or {}).get("body", {}).get("message")),
        first_leg_filled_qty=q1, second_leg_filled_qty=q2,
        unhedged_qty=unhedged_qty, unhedged_duration_ms=unhedged_ms,
        exit_legs={s: dict(exit=x.get("exit"), exit_estimate=x.get("exit_estimate"),
                           exited_utc=utc(x.get("exited"))) for s, x in rec_legs.items()}
        or MISSING,
        exit_leg_gap_ms=ms(*sorted(x["exited"] for x in rec_legs.values()))
        if len(rec_legs) == 2 and all(x.get("exited") for x in rec_legs.values()) else MISSING,
        planned_vs_filled=planned or MISSING,
        exit_reason=t["reason"], outcome=oc, counts_as_strategy_win=(oc == "STRATEGY_EXIT"
                                                                     and t["net"] > 0),
        gross_price_pnl=gross, price_pnl_incl_slippage=t["price_pnl"], fees=t["fees"],
        slippage_accounting=dict(slippage_usd=slip, booked="inside price_pnl (fills at walked "
                                 "prices); NOT subtracted again", ledger=ledger_kinds),
        settled_funding=t["funding"] or 0.0, net=t["net"],
        reconciliation=dict(net_from_components=recon_net,
                            net_matches=abs(recon_net - t["net"]) < TOL,
                            price_pnl_from_leg_prices=recompute,
                            price_pnl_matches=None if recompute is None
                            else abs(recompute - t["price_pnl"]) < 1e-6,
                            ledger_matches=abs(ledger_kinds.get("price_pnl", 0) - t["price_pnl"])
                            < TOL and abs(-ledger_kinds.get("fees", 0) - t["fees"]) < TOL),
        predicted_net=None,
        evidence=dict(dataset=str(dataset), sha256=digest,
                      event_ids=[e["id"] for e in evs],
                      ledger_keys=[x["key"] for x in ledger],
                      closed_record="kv wide_closed" if rec else MISSING),
    )
    if decision:
        out["decision_summary"] = {k: decision.get(k) for k in (
            "entry_gap", "baseline", "target_gap", "stop_gap", "expected_hours",
            "max_hold_hours", "net", "fee_roundtrip", "execution_drag", "leverage")}
        out["predicted_net"] = decision.get("net")
    else:
        out["decision_summary"] = MISSING
    missing = [k for k, v in out.items() if v in (UNKNOWN, MISSING)]
    if rec and decision:
        status = "PARTIAL_DECISION_FILLS_EXITS_RECORDED_BOOKS_MISSING"
    elif fills:
        status = "PARTIAL_ENTRY_FILLS_ONLY_DECISION_AND_EXITS_LOST"
    else:
        status = MISSING
    out["confidence_status"] = status
    out["missing_fields"] = missing
    return out


def summary(rows):
    clean = [r for r in rows if r["outcome"] == "STRATEGY_EXIT"]
    rec = [r for r in rows if r["outcome"] == "LEG_RECOVERY"]

    def tot(xs, k):
        return round(sum((x[k] or 0.0) for x in xs), 6)
    s = dict(trades=len(rows), clean_two_leg=len(clean), leg_recovery=len(rec),
             all_price_pnl=tot(rows, "price_pnl_incl_slippage"), all_fees=tot(rows, "fees"),
             all_net=tot(rows, "net"), clean_net=tot(clean, "net"), clean_fees=tot(clean, "fees"),
             clean_slippage=round(sum(r["slippage_accounting"]["slippage_usd"] or 0
                                      for r in clean), 6),
             leg_recovery_net=tot(rec, "net"),
             strategy_wins=sum(r["counts_as_strategy_win"] for r in rows),
             note="UNI-type LEG_RECOVERY is excluded from any win/hit-rate; n=2 clean trades "
                  "proves nothing statistically.")
    preds = [r["predicted_net"] for r in clean if isinstance(r.get("predicted_net"), (int, float))]
    s["clean_predicted_net_recorded"] = round(sum(preds), 6) if len(preds) == len(clean) else \
        "PARTIAL (%d/%d decisions recorded)" % (len(preds), len(clean))
    return s


def run(dataset, out=None, wide_open_preds=None):
    dataset = Path(dataset)
    before = sha256(dataset)
    con = connect_ro(dataset)
    try:
        trades, closed = load(con)
        rows = []
        for t in trades:
            evs = events_for(con, t["pilot"], t["id"], t["opened"], t["closed_at"])
            # predicted net at open is in the OPEN event when the decision was lost
            rec = closed.get((t["pilot"], t["id"]))
            r = forensic(t, evs, ledger_for(con, t["pilot"], t["id"]), rec, dataset, before)
            if r.get("predicted_net") is None:
                op = next((e for e in evs if e["kind"] in ("WIDE_OPEN", "OPEN")), None)
                if op and isinstance(op["body"].get("net"), (int, float)):
                    r["predicted_net"] = op["body"]["net"]
                    r["predicted_net_source"] = "OPEN event (decision record lost)"
            rows.append(r)
    finally:
        con.close()
    after = sha256(dataset)
    rep = dict(label="PAPER forensic audit (simulated fills); not trading PnL",
               dataset=str(dataset), sha256_before=before, sha256_after=after,
               unchanged=before == after,
               side_files_absent=not any(Path(str(dataset) + s).exists()
                                         for s in ("-wal", "-shm", "-journal")),
               trades=rows, summary=summary(rows))
    if out:
        Path(out).parent.mkdir(parents=True, exist_ok=True)
        Path(out).write_text(json.dumps(rep, indent=1, ensure_ascii=False), encoding="utf-8")
    return rep


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset", required=True)
    ap.add_argument("--out")
    a = ap.parse_args(argv)
    rep = run(a.dataset, a.out)
    print(json.dumps(dict(unchanged=rep["unchanged"], side_files_absent=rep["side_files_absent"],
                          summary=rep["summary"]), indent=1, ensure_ascii=False))
    return 0 if rep["unchanged"] else 1


if __name__ == "__main__":
    sys.exit(main())
