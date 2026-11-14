"""The V2 paper-entry gate: an independent check every candidate must pass before a
PAPER position may open, on top of the desk's own checks.

Order (first failure wins, all are reported):
  1. identity: both legs come from V2 strategy rows (tier A, verified multi-venue)
  2. execution model: Variational answers with an indicative RFQ quote (bid/ask that
     may be cached up to 600 s; the firm quote can differ; last look), which is not a
     fill price -> EXECUTION_MODEL_UNVERIFIED until an RFQ fill model is proven
  3. fees known (RISEx: per-account only -> FEE_UNKNOWN)
  4. RWA: commodities, FX, indices and mixed headings reference contracts the venues
     do not state alike (futures month, index provider, spot vs future)
     -> RWA_REFERENCE_UNVERIFIED; equities/ETFs need the US regular session open, read
     from Arcus's own `isOutsideRth` (venue-published) -> RWA_SESSION_UNKNOWN / _CLOSED
  5. funding and hybrid: both legs need settled public payments; TxFlow and Variational
     publish a rate only -> SETTLEMENT_EVIDENCE_MISSING (published and settled kept
     apart)
  6. books fresh: older than the venue's limit (v2.marketdata.MAX_AGE) -> BOOK_STALE;
     and simultaneous: the two legs' books more than MAX_LEG_BOOK_SKEW_S apart (gate
     time or the venues' own book time) -> UNSYNCHRONIZED_BOOKS (V3)
  7. the strategy itself (v2.strategies), on the real books at the position size:
     liquidity, fees, spread, funding, basis, reserve, break-even, net.
"""
from v2 import funding_evidence as fe
from v2 import marketdata, observation, references
from v2.strategies import COST, DATA, EXECUTION, convergence, funding, hybrid, reason
from v2.strategies.common import Leg

RFQ_VENUES = ("Variational",)
PUBLISHED_ONLY = ("TxFlow", "Variational")
REFERENCE_UNVERIFIED = ("commodity", "fx", "index", "rwa_mixed", "rwa")
SESSION_CLASSES = ("equity", "etf")
STRATEGIES = dict(funding=funding, convergence=convergence, hybrid=hybrid)
# V3: the two legs' books must describe (nearly) the same moment. A price gap between a
# fresh book and one read seconds earlier is partly the clock, not the market. Seconds
# between the legs' gate times (`received`) and, when both venues publish one, their own
# book times (`ts`). Each book's own age limit (marketdata.MAX_AGE) still applies.
MAX_LEG_BOOK_SKEW_S = 5.0


def leg_skew_reason(long_book, short_book, limit=MAX_LEG_BOOK_SKEW_S):
    """UNSYNCHRONIZED_BOOKS reason when the two books' times differ by more than
    `limit` seconds on the gate basis or on the venues' own times, else None. A missing
    time is left to the staleness check (an unknown time is never fresh there)."""
    out = []
    for key, label in (("received", "gate time"), ("ts", "venue book time")):
        a, b = (long_book or {}).get(key), (short_book or {}).get(key)
        if isinstance(a, (int, float)) and isinstance(b, (int, float)) and abs(a - b) > limit:
            out.append("%s %.1f s apart" % (label, abs(a - b)))
    if out:
        return reason(DATA, "UNSYNCHRONIZED_BOOKS", "legs' books not simultaneous: %s "
                      "(limit %.1f s)" % ("; ".join(out), limit))
    return None


class Gate:
    """`provider` gives rows_by() {(venue, asset): row}, book(v, a), settled(v, a, at),
    closes(v, a) and rth_open() (True / False / None)."""

    def __init__(self, provider, cfg, size=None):
        self.provider = provider
        self.cfg = cfg
        self.size = size

    def static(self, c, rows, at=None):
        out = []
        legs = [(side, c[side]) for side in ("long", "short")]
        for side, v in legs:
            if (v, c["asset"]) not in rows:
                out.append(reason(DATA, "NOT_A_V2_ROW", "%s %s is not a verified V2 row"
                                  % (side, v)))
        if out:
            return out
        for side, v in legs:
            # Defence in depth: an observation-only row (v2.observation) mixed into the
            # PAPER rows can never become a leg.
            xid = rows[(v, c["asset"])].get("exchange_id")
            if xid is not None and not observation.is_paper_venue(xid):
                out.append(reason(DATA, "CONFIG_EXCLUDED", "%s %s (%s) is observation "
                                  "only, not a PAPER venue" % (side, v, xid)))
        if out:
            return out
        for side, v in legs:
            if v in RFQ_VENUES:
                out.append(reason(EXECUTION, "EXECUTION_MODEL_UNVERIFIED",
                                  "%s %s: indicative RFQ quote (cached up to 600 s, firm "
                                  "quote may differ) is not a fill price" % (side, v)))
            if rows[(v, c["asset"])].get("fee") is None:
                out.append(reason(DATA, "FEE_UNKNOWN", "%s %s fee UNKNOWN" % (side, v)))
        fine = rows[(c["long"], c["asset"])].get("fine_class")
        if fine in REFERENCE_UNVERIFIED:
            # Open only when both venues' primary docs give the same reference on every
            # field (v2.references); one UNKNOWN or difference keeps it closed.
            xl = rows[(c["long"], c["asset"])].get("exchange_id")
            xs = rows[(c["short"], c["asset"])].get("exchange_id")
            if not references.classify(xl, xs, c["asset"])["hedge_ok"]:
                out.append(reason(DATA, "RWA_REFERENCE_UNVERIFIED",
                                  "reference not proven identical: "
                                  + references.gate_text_class(xl, xs, c["asset"], fine)))
        elif fine in SESSION_CLASSES:
            state = self.provider.rth_open()
            if state is None:
                out.append(reason(DATA, "RWA_SESSION_UNKNOWN",
                                  "US regular session state not published by a venue"))
            elif not state:
                out.append(reason(EXECUTION, "RWA_SESSION_CLOSED",
                                  "outside US regular trading hours (Arcus isOutsideRth)"))
        if c.get("strategy") in ("funding", "hybrid", None):
            for side, v in legs:
                # A rate-only venue passes only with settled evidence for THIS market
                # (e.g. an authorized account-payment feed); a published rate never
                # counts as a payment.
                if v in PUBLISHED_ONLY and not self.market_settled(v, c["asset"], at):
                    out.append(reason(DATA, "SETTLEMENT_EVIDENCE_MISSING",
                                      "%s %s publishes a rate only; no settled payments "
                                      "for this market" % (side, v)))
        return out

    def market_settled(self, v, a, at):
        """True when the provider returns payments for this market whose kind is a
        settlement (market history or account payment), not a sampled rate."""
        if at is None:
            return False
        try:
            pts = self.provider.settled(v, a, at)
        except Exception:
            return False
        # Every point must be a settlement AND carry a verified numeric rate (an
        # account payment whose rate unit is unverified proves a payment, not a yield).
        return bool(pts) and all(fe.kind_status(p.get("kind")) in fe.SETTLED
                                 and fe.is_number(p.get("rate")) for p in pts)

    def legs(self, c, rows, at):
        out = []
        for side in ("long", "short"):
            v, a = c[side], c["asset"]
            # A provider may state what kind of price its history is (V3:
            # price-source separation); without it the strategy's declared map applies.
            kind_of = getattr(self.provider, "closes_kind", None)
            extra = {"closes_kind": kind_of(v, a)} if callable(kind_of) else {}
            out.append(Leg(row=rows[(v, a)], book=self.provider.book(v, a),
                           settled=self.provider.settled(v, a, at),
                           closes=self.provider.closes(v, a), extra=extra))
        return out

    def evaluate(self, c, at, strategy=None):
        strategy = strategy or c.get("strategy") or "funding"
        rows = self.provider.rows_by()
        reasons = self.static(dict(c, strategy=strategy), rows, at)
        if reasons:
            return dict(strategy=strategy, reasons=reasons, eligible=False)
        long, short = self.legs(c, rows, at)
        stale = [reason(DATA, "BOOK_STALE", "%s %s book older than its limit"
                        % (side, leg.row.get("venue")))
                 for side, leg in (("long", long), ("short", short))
                 if leg.book is not None and marketdata.stale(
                     leg.book, leg.row.get("exchange_id"), at)]
        # Phase 15 SHADOW: the same check under every time basis; reported only, the
        # decision above is unchanged (docs/v2/45)
        shadow = [dict(side=side, venue=leg.row.get("exchange_id"),
                       **marketdata.stale_views(leg.book, leg.row.get("exchange_id"), at))
                  for side, leg in (("long", long), ("short", short))
                  if leg.book is not None]
        if stale:
            return dict(strategy=strategy, reasons=stale, eligible=False,
                        time_shadow=shadow)
        skew = leg_skew_reason(long.book, short.book)
        if skew:
            return dict(strategy=strategy, reasons=[skew], eligible=False,
                        time_shadow=shadow)
        size = self.size or self.cfg["wide_size"]
        ev = STRATEGIES[strategy].evaluate(long, short, size, self.cfg, at)
        ev["eligible"] = not ev["reasons"] and not ev.get("research_only")
        ev["time_shadow"] = shadow
        return ev

    def __call__(self, c, out=None, at=None):
        """wide_paper hook: reason texts that block this entry (empty: the gate passes)."""
        import time

        ev = self.evaluate(c, at if at is not None else time.time())
        return ["V2 %s: %s" % (r["code"], r["text"]) for r in ev["reasons"]]


def category_counts(evaluations):
    """{first-reason category: count} plus 'ELIGIBLE' and 'RESEARCH_ONLY'."""
    out = {}
    for ev in evaluations:
        if ev.get("eligible"):
            k = "ELIGIBLE"
        elif not ev["reasons"]:
            k = "RESEARCH_ONLY"
        else:
            k = ev["reasons"][0]["category"]
        out[k] = out.get(k, 0) + 1
    return out
