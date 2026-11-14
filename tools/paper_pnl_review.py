r"""PAPER PnL decomposition of every closed pilot trade (V3 phase F). Offline, read-only.

  python -m tools.paper_pnl_review --dataset C:\...\pilot-2026-11-10_12\dataset.sqlite3
         --out reports\pricegap_v3\paper_pnl_review.json

Reads the pilot extract with sqlite mode=ro&immutable=1 and proves it unchanged (SHA-256
before = after). Per trade, from the trade row, its FILL events and its ledger rows:

  price_pnl            booked price result; fills at walked prices, so slippage is INSIDE
  slippage             what the fills paid versus the mid (already inside price_pnl)
  market_move          price_pnl + slippage: the price result before execution cost
  fees                 taker fees, all fills
  funding_settled      SETTLED payments valued at an observed price (cash)
  funding_settled_est  SETTLED payments valued at an ESTIMATED price (cash, flagged)
  funding_pending      payments not yet settled at the close: listed, NEVER added
  net                  price_pnl + funding_settled + funding_settled_est - fees

Outcomes use wide_paper.trade_outcome (LEG_RECOVERY is never a strategy result). The
predicted net is the engine's own at OPEN (its horizon is the period's wide_horizon);
nothing is re-simulated. "hours to repay costs at the realized carry" is an
extrapolation of the observed hourly funding, labelled as such, not a price simulation.
"""
import argparse
import collections
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.pricegap_forensics import connect_ro, sha256, utc  # noqa: E402

TOL = 1e-6


def trade_outcome(reason, legs_filled):
    import wide_paper
    return wide_paper.trade_outcome(reason, legs_filled)


def period_config(con):
    out = {}
    try:
        rows = con.execute("select pilot, id, started, ended, config from periods").fetchall()
    except sqlite3.OperationalError:
        return out                          # an extract without periods: horizon UNKNOWN
    for pilot, pid, started, ended, cfg in rows:
        out[(pilot, pid)] = dict(started=started, ended=ended,
                                 cfg=json.loads(cfg or "{}"))
    return out


def review(con):
    periods = period_config(con)
    rows = []
    for (pilot, tid, pid, strat, asset, lo, sh, op, cl, size, ppnl, fund, fees, net, reason,
         body) in con.execute("select pilot, id, period_id, strategy, asset, long, short, "
                              "opened, closed_at, size, price_pnl, funding, fees, net, reason,"
                              " body from trades order by opened"):
        b = json.loads(body or "{}")
        evs = [(k, json.loads(x or "{}")) for k, x in con.execute(
            "select kind, body from events where pilot=? and ts between ? and ? order by ts",
            (pilot, op - 120, cl + 120))]
        evs = [(k, x) for k, x in evs if x.get("position") == tid]
        legs = sum(k in ("WIDE_FILL", "FILL") for k, _ in evs)
        opened_ev = next((x for k, x in evs if k in ("WIDE_OPEN", "OPEN")), None)
        led = collections.defaultdict(float)
        n_pay = collections.Counter()
        for kind, amt in con.execute("select kind, amount from ledger_events where pilot=? "
                                     "and position=?", (pilot, tid)):
            led[kind] += amt or 0.0
            n_pay[kind] += 1
        slip = b.get("slippage") or 0.0
        pending = b.get("pending_funding") or []
        cfg = (periods.get((pilot, pid)) or {}).get("cfg", {})
        hold_h = (cl - op) / 3600
        outcome = trade_outcome(reason, legs)
        f_set, f_est = led.get("funding", 0.0), led.get("funding_estimated", 0.0)
        recon = ppnl + f_set + f_est - fees
        costs = fees + slip
        carry_h = (f_set + f_est) / hold_h if hold_h > 0 else None
        r = dict(pilot=pilot, id=tid, strategy=strat, asset=asset, long=lo, short=sh,
                 opened_utc=utc(op), closed_utc=utc(cl), hold_h=round(hold_h, 4),
                 legs_filled=legs, outcome=outcome, close_reason=reason,
                 price_pnl=ppnl, slippage=slip, market_move=ppnl + slip, fees=fees,
                 funding_settled=f_set, funding_settled_est=f_est,
                 funding_payments=dict(settled=n_pay.get("funding", 0),
                                       settled_estimated_price=n_pay.get("funding_estimated",
                                                                         0)),
                 funding_pending_not_counted=len(pending) if isinstance(pending, list) else
                 pending, net=net,
                 net_reconciles=abs(recon - net) < TOL,
                 funding_column_reconciles=abs((fund or 0.0) - (f_set + f_est)) < TOL,
                 predicted_net_at_open=(opened_ev or {}).get("net"),
                 predicted_horizon_h=cfg.get("wide_horizon"),
                 execution_cost=costs,
                 realized_carry_per_h=carry_h,
                 hours_to_repay_costs_at_realized_carry=(
                     round(costs / carry_h, 1) if carry_h and carry_h > 0 else None),
                 label="PAPER simulated trade; not trading PnL")
        rows.append(r)
    return rows


def aggregate(rows):
    out = {}
    for key, pick in (("all", lambda r: True),
                      ("funding", lambda r: r["strategy"] == "funding"),
                      ("convergence", lambda r: r["strategy"] == "convergence")):
        xs = [r for r in rows if pick(r)]
        by_out = collections.defaultdict(lambda: dict(trades=0, net=0.0))
        for r in xs:
            by_out[r["outcome"]]["trades"] += 1
            by_out[r["outcome"]]["net"] += r["net"]

        def s(k):
            return round(sum(r[k] for r in xs), 6)
        two_leg = [r for r in xs if r["outcome"] != "LEG_RECOVERY"]
        out[key] = dict(
            trades=len(xs), net=s("net"), market_move=s("market_move"),
            slippage=s("slippage"), fees=s("fees"), funding_settled=s("funding_settled"),
            funding_settled_est=s("funding_settled_est"),
            execution_cost=s("execution_cost"), by_outcome=dict(by_out),
            two_leg_net=round(sum(r["net"] for r in two_leg), 6),
            two_leg_wins=sum(r["net"] > 0 for r in two_leg),
            leg_recovery_net=round(sum(r["net"] for r in xs if r["outcome"] == "LEG_RECOVERY"),
                                   6),
            predicted_vs_realized=[(r["asset"], r["predicted_net_at_open"],
                                    round(r["net"], 4), r["predicted_horizon_h"], r["hold_h"])
                                   for r in xs])
    return out


def drivers(rows):
    """What reduced the result most, in USD, over the two-leg trades (evidence only)."""
    two = [r for r in rows if r["outcome"] != "LEG_RECOVERY"]
    tot = lambda k: round(sum(r[k] for r in two), 4)  # noqa: E731
    items = dict(fees=-tot("fees"), slippage=-tot("slippage"), market_move=tot("market_move"),
                 funding_settled=tot("funding_settled") + tot("funding_settled_est"))
    manual = [r for r in two if r["outcome"] == "MANUAL_CLOSE"]
    return dict(components_usd=items,
                ranked_reducers=sorted([(k, v) for k, v in items.items() if v < 0],
                                       key=lambda x: x[1]),
                manual_close=dict(trades=len(manual),
                                  net=round(sum(r["net"] for r in manual), 4),
                                  median_hold_h=sorted(r["hold_h"] for r in manual)
                                  [len(manual) // 2] if manual else None,
                                  hours_to_repay_costs_at_realized_carry=sorted(
                                      r["hours_to_repay_costs_at_realized_carry"]
                                      for r in manual
                                      if r["hours_to_repay_costs_at_realized_carry"])))


def run(dataset, out=None):
    dataset = Path(dataset)
    before = sha256(dataset)
    con = connect_ro(dataset)
    try:
        rows = review(con)
    finally:
        con.close()
    after = sha256(dataset)
    rep = dict(label="PAPER PnL decomposition (simulated); pending funding never counted",
               dataset=str(dataset), sha256_before=before, sha256_after=after,
               unchanged=before == after, trades=rows, aggregate=aggregate(rows),
               drivers=drivers(rows))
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
    print(json.dumps(dict(unchanged=rep["unchanged"], aggregate={k: {x: v[x] for x in (
        "trades", "net", "market_move", "slippage", "fees", "funding_settled",
        "funding_settled_est", "two_leg_net", "leg_recovery_net", "by_outcome")}
        for k, v in rep["aggregate"].items()}, drivers=rep["drivers"]), indent=1,
        ensure_ascii=False))
    return 0 if rep["unchanged"] else 1


if __name__ == "__main__":
    sys.exit(main())
