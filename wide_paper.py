"""Multi-venue paper desk: two strategies over every scanned perp pair.

1. Funding: carry on pairs whose advantage shows in today's rates and in the payments
   of the last 1, 3 and 7 days, with prices that moved together over the last 7 days.
   The longest window (up to 30 days) is context: a contradiction cuts the size. Profit
   is locked once a gain starts being given back; the trade leaves when carry turns.
2. Convergence: long the cheaper venue, short the dearer, equal size, when the pair's
   prices crossed regularly over both 7 and 30 days; close when they cross again.

Public data only. No order endpoint, no credentials; every fill is simulated against
the venue's real public order book. Capital is one pooled paper wallet.
"""

import collections, csv, datetime as dt, io, itertools, json, math, statistics, time, uuid
from bot import now, hour, number, walk, corr, FILL_TOLERANCE, FUNDING_UNVERIFIED_AFTER
import capabilities
import zero_trade
from ledger import (
    NOT_RECORDED,
    SETTLED,
    SETTLED_ESTIMATED_PRICE,
    UNKNOWN,
    Ledger,
    payment_status,
)
from connectors import (
    FEED_VENUES,
    NATIVE,
    UNIVERSE_MIN_USD,
    Connectors,
    universe_rows,
)

# Native venues whose taker fee is configured; the rest come from the CCXT scanner.
# Default account venues: fifteen perp venues. In per-venue mode each one has its own
# paper collateral, as a real account would: a leg is margined only by its own venue.
ACCOUNT_VENUES = (
    "Lighter",
    "Extended",
    "Hyperliquid",
    "TxFlow",
    "RISEx",
    "Arcus",
    "Binance",
    "Bybit",
    "OKX",
    "Bitget",
    "Gate",
    "Aster",
    "Paradex",
    "dYdX",
    "GRVT",
)
# Venues whose public data comes from the desk's own feed instead of the CCXT scanner.
WIDE_DEFAULTS = dict(
    wide_enabled=True,
    wide_capital=10000.0,
    wide_size=1000.0,
    wide_leverage=3.0,
    wide_reserve=0.30,
    wide_max_positions=10,
    wide_horizon=24,
    wide_min_net=0.50,
    wide_risk=50.0,
    wide_daily_loss=500.0,
    wide_min_corr=0.90,
    wide_max_z=3.0,
    wide_deep_top=5,
    wide_cooldown_seconds=3600,
    wide_max_hold_hours=168,
    wide_funding_enabled=True,
    wide_conv_enabled=True,
    wide_conv_leverage=5.0,
    wide_conv_min_cross_7=6,
    wide_conv_min_cross_30=20,
    # Days of matched candles the desk needs; 30 are used whenever they exist.
    wide_min_history_days=7,
    wide_conv_min_episodes=3,
    wide_conv_max_hold_hours=72,
    # Stop past the widest past move: after it holds this many minutes, or at once past
    # the hard margin. Positions are sized for the hard stop.
    wide_conv_stop_pct=10.0,
    wide_conv_hard_stop_pct=25.0,
    wide_conv_stop_minutes=5,
    wide_conv_exit_bps=2.0,
    wide_max_spread_sd_bps=30.0,
    wide_weak_minutes=30,
    # Owner decision 2026-11-10, PAPER: a pair on a ticker some venue lists as a
    # real-world asset may leave research when both legs' prices agree (current marks,
    # then the last 7 days of hourly closes in the deep check). Off by default.
    wide_rwa_verified=False,
    wide_rwa_max_gap_bps=50.0,
    # Owner decision 2026-11-11, PAPER: TxFlow legs may trade although TxFlow publishes
    # no market-wide realized funding (so its interval, sign and history can never be
    # checked against payments). Only those funding-evidence blocks are lifted; fees,
    # data, price history and every deep-check gate still apply. Off by default.
    wide_txflow_paper=False,
    # V2 2026-11-12, PAPER: a funding entry must pay back entering, leaving and its
    # risk reserve from its own expected funding within this many hours (dynamic
    # break-even). The default equals the default horizon: no entry that the horizon
    # check would refuse is admitted; it only stops funding entries that lean on price
    # capture to clear their costs.
    wide_max_breakeven_hours=24.0,
    # Share of a funding forecast to count as income (<= 1, never raises it). 1.0
    # until the replay benchmark measures what forecasts really delivered and the
    # owner sets it.
    wide_funding_realization=1.0,
    # V3 (Price GAP forensics, WLD 2026-11-10: the second leg filled 6.06 s after the
    # first). The legs fill one after the other; the slower venue's expected order delay
    # (configured floor or measured p90 round trip) is the time one leg stands unhedged.
    # An entry whose expected delay exceeds this is not started (fail-closed).
    wide_max_leg_latency_s=3.0,
    # V3: the expected-delay check above does not bound the REAL time: a stalled
    # scheduler or a slow book read can still leave the first leg alone longer. When the
    # first leg has stood alone longer than this before the second is sent, the second
    # is not sent and the first goes to recovery (HEDGE_TIMEOUT, a LEG_RECOVERY). A
    # second leg whose own fill ran past it is kept (it is the hedge) and flagged.
    wide_max_unhedged_s=5.0,
)
UNSYNCHRONIZED_EXECUTION = "UNSYNCHRONIZED_EXECUTION"
HEDGE_TIMEOUT = "HEDGE_TIMEOUT"
# Reasons a TxFlow leg is held that need realized TxFlow payments, which no public
# endpoint gives; lifted only with wide_txflow_paper.
TXFLOW_PAYMENT_EVIDENCE = (
    "Gerçekleşmiş funding",
    "Funding aralığı",
    "funding aralığı",
    "Funding işareti",
    "funding işareti",
    "gerçekleşmiş ödeme",
    "yayımlanan oran",
    "günlük geçmiş",
    "geçmiş kaydı",
)


def txflow_waived(reasons):
    """`reasons` without the TxFlow blocks that only realized TxFlow payments could
    clear; every other reason, TxFlow's included, stays."""
    return [
        r
        for r in reasons
        if not (
            str(r).startswith("TxFlow:")
            and any(k in str(r) for k in TXFLOW_PAYMENT_EVIDENCE)
        )
    ]
# Earlier defaults: a stored config still holding them is moved to the current ones
# (only before any real trade, since the wallet follows the capital).
OLD_DEFAULTS = dict(
    wide_capital=1000.0,
    wide_size=500.0,
    wide_max_positions=2,
    wide_risk=10.0,
    wide_daily_loss=30.0,
    wide_deep_top=3,
)
BOOLS = (
    "wide_enabled",
    "wide_funding_enabled",
    "wide_conv_enabled",
    "wide_rwa_verified",
    "wide_txflow_paper",
)
LIMITS = dict(
    wide_capital=(10, 1000000),
    wide_size=(10, 100000),
    wide_leverage=(1, 5),
    wide_reserve=(0.1, 0.9),
    wide_max_positions=(1, 10),
    wide_horizon=(1, 168),
    wide_min_net=(0, 1000),
    wide_risk=(0.01, 10000),
    wide_daily_loss=(0.01, 100000),
    wide_min_corr=(0.5, 1),
    wide_max_z=(0.5, 10),
    wide_deep_top=(1, 10),
    wide_cooldown_seconds=(0, 86400),
    wide_max_hold_hours=(1, 2160),
    wide_conv_leverage=(1, 5),
    wide_conv_min_cross_7=(1, 168),
    wide_conv_min_cross_30=(1, 720),
    wide_min_history_days=(7, 30),
    wide_conv_min_episodes=(1, 100),
    wide_conv_max_hold_hours=(1, 720),
    wide_conv_stop_pct=(1, 100),
    wide_conv_hard_stop_pct=(1, 200),
    wide_conv_stop_minutes=(0, 240),
    wide_conv_exit_bps=(0, 50),
    wide_max_spread_sd_bps=(1, 500),
    wide_weak_minutes=(0, 1440),
    wide_rwa_max_gap_bps=(1, 200),
    wide_max_breakeven_hours=(1, 168),
    wide_funding_realization=(0.05, 1),
    wide_max_leg_latency_s=(0.5, 60),
    wide_max_unhedged_s=(1, 120),
)
# A single leg's adverse move over the hold may use at most this share of its own
# liquidation distance; the other venue's profit does not protect it.
LEG_SAFETY = 0.5
HISTORY_TTL = 1800
# Research-only convergence pairs shown with their price statistics, per round.
PRICE_RESEARCH_TOP = 3
PRICE_ONLY_NOTE = (
    "Yalnız fiyat istatistiği: funding taşıma maliyeti dahil değil ve bu piyasa "
    "kanıtıyla sınırlanamıyor; işlem açılmaz"
)
# Rates for ranking may be a scan round old; entry refreshes them (ENTRY_FUNDING_MAX_AGE)
# and prices every leg on a fresh book.
ROW_MAX_AGE = 300
# Assets outside the selected list join the desk from the bulk scan when a leg has at
# least this much open interest (24h volume where OI is unpublished).
FUNDING_TTL = 120
MIN_NOTIONAL = 10
LATE_FUNDING_WINDOW = 7 * 86400
# A cycle later than this after the previous one counts as downtime: the desk was not
# watching, so the period's results exclude that time.
DOWNTIME_GAP = 600
# Thresholds the period report checks before results are trusted.
PERIOD_CHECKS = dict(
    days=30,
    trades=40,
    profit_factor=1.3,
    top3_share=0.5,
    downtime_share=0.05,
    paused_share=0.05,
)
# Funding quotes older than this at entry are refreshed or the entry is skipped.
ENTRY_FUNDING_MAX_AGE = 120
# Days of published funding payments a funding entry checks: the advantage must hold over
# the last 3 and 7 days without leaning on a single day.
PERSIST_DAYS = 7
# A book read right before an entry must be at most this old.
ENTRY_BOOK_MAX_AGE = 30
CAPABILITY_SAVE_SECONDS = 60
# Payments may be up to 8h apart (venues move between 8h, 4h and 1h schedules); a longer
# stretch without one means the published history is incomplete.
FUNDING_GAP = 8 * 3600 + 900
# Share of the payments a leg's current schedule implies that its published history must
# hold over a window. One missing payment in twenty is tolerated (an API drops one now and
# then); fewer means the history is incomplete: a missing payment is never read as a
# smaller cost or income. A venue that moved to a shorter schedule inside the window also
# falls short until the window holds the new schedule.
PAYMENT_COVERAGE = 0.95
# The longest window is context, not a gate: each contradiction with the short-term
# signal halves the entry size.
CONTEXT_DAYS = 30
CONTEXT_CUT = 0.5


def next_payment(row, after):
    """First payment strictly after `after` on the venue's own schedule, or None."""
    iv, nxt = row.get("interval"), row.get("next")
    if not iv or not nxt:
        return None
    if nxt <= after:
        nxt += math.ceil((after - nxt) / iv + 1e-9) * iv
    return nxt


def payments_within(row, start, end):
    """Count of the venue's payments in (start, end]; whole intervals when the phase is unknown."""
    iv = row.get("interval")
    if not iv:
        return None
    first = next_payment(row, start)
    if first is None:
        return int((end - start) // iv)
    return 0 if first > end else int((end - first) // iv) + 1


def joint_net(price_capture, funding, entry_fee, exit_fee, execution_drag, risk_reserve=0.0):
    """Net in USD for a matched two-leg position over one holding horizon."""
    return (
        price_capture
        + funding
        - entry_fee
        - exit_fee
        - execution_drag
        - risk_reserve
    )


# What kind of result a closed trade is. Only a trade whose two legs both filled says
# anything about the strategy. A trade whose second leg never filled is LEG_RECOVERY,
# even with a profit: its result is an unhedged price move, not an arbitrage (pilot
# 2026-11-11, UNI: +$0.90 in 16 seconds on one Extended leg).
OUTCOME_STRATEGY = "STRATEGY_EXIT"
OUTCOME_RISK = "RISK_EXIT"
OUTCOME_MANUAL = "MANUAL_CLOSE"
OUTCOME_LEG_RECOVERY = "LEG_RECOVERY"
OUTCOMES = (OUTCOME_STRATEGY, OUTCOME_RISK, OUTCOME_MANUAL, OUTCOME_LEG_RECOVERY)
MANUAL_CLOSE_REASON = "Kullanıcı paper kapatma talebi"
LEG_RECOVERY_PREFIX = "Bacak kurtarma"
RISK_EXIT_PREFIXES = (
    "Pozisyon kayıp limiti",
    "Günlük kayıp limiti",
    "Spread stres bütçesi",
    "Bacak marjin riski",
    "Borsa teminatı riski",
    "Fiyat uyumu bozuldu",
    "Fark geçmiş en büyük",
)


def trade_outcome(reason, legs_filled):
    """The outcome class of a closed trade from its close reason and how many legs
    ever filled."""
    reason = str(reason or "")
    if legs_filled < 2 or reason.startswith(LEG_RECOVERY_PREFIX):
        return OUTCOME_LEG_RECOVERY
    if reason == MANUAL_CLOSE_REASON:
        return OUTCOME_MANUAL
    if reason.startswith(RISK_EXIT_PREFIXES):
        return OUTCOME_RISK
    return OUTCOME_STRATEGY


def outcome_of(x):
    """A trade-log entry's outcome; entries kept before outcomes existed are classified
    from their close reason and the venues that filled."""
    if x.get("outcome") in OUTCOMES:
        return x["outcome"]
    legs = x.get("venues")
    if legs is None:
        legs = [v for v in (x.get("long"), x.get("short")) if v]
    return trade_outcome(x.get("reason", x.get("close_reason")), len(legs))


def is_win(x):
    """A winning trade: positive net from a trade whose two legs both filled."""
    return x["net"] > 0 and outcome_of(x) != OUTCOME_LEG_RECOVERY


def funding_economics(
    expected_funding,
    horizon_hours,
    entry_fee,
    exit_fee,
    execution_drag,
    risk_reserve,
    realization=1.0,
):
    """Economics of a funding entry over its own expected cash flow (USD, one position).

    expected_funding is the conservative funding the pair should earn over
    `horizon_hours`; `realization` (<= 1) is the share of a forecast that past
    forecasts actually delivered (benchmark), so it only ever lowers the income.
    The break-even hold is dynamic: the hours this pair's own hourly cash flow needs
    to pay for entering, leaving (fees and crossing both books) and the risk reserve.
    None when the expected funding is no income: such an entry never breaks even."""
    income = expected_funding * min(1.0, max(0.0, realization))
    hourly = income / horizon_hours if horizon_hours > 0 else 0.0
    round_trip = entry_fee + exit_fee + execution_drag
    hurdle = round_trip + risk_reserve
    return dict(
        expected_funding=income,
        realization=realization,
        hourly_cashflow=hourly,
        entry_cost=entry_fee + execution_drag / 2,
        exit_cost=exit_fee + execution_drag / 2,
        round_trip_cost=round_trip,
        risk_reserve=risk_reserve,
        expected_net_cashflow=income - hurdle,
        breakeven_hours=hurdle / hourly if hourly > 0 else None,
        horizon_hours=horizon_hours,
    )


def breakeven_refusal(economics, cfg):
    """Why a funding entry does not pay back its costs and reserve in time, or None."""
    hours = economics["breakeven_hours"]
    if hours is None:
        return (
            "Beklenen funding gelir değil; giriş ve çıkış maliyeti hiç karşılanmaz · "
            "%s" % usd(economics["expected_funding"])
        )
    if hours > cfg["wide_max_breakeven_hours"]:
        return (
            "Başa baş tutma süresi sınırı aşıyor · %.1f saat > %.0f saat "
            "(maliyet %s + risk payı %s, saatlik funding %s)"
            % (
                hours,
                cfg["wide_max_breakeven_hours"],
                usd(economics["round_trip_cost"]),
                usd(economics["risk_reserve"]),
                usd(economics["hourly_cashflow"]),
            )
        )
    return None


# Entry-time estimates a closed trade keeps, so its result can be checked against them.
ENTRY_ECONOMICS_FIELDS = (
    "net",
    "size",
    "conservative_funding",
    "funding_day1",
    "funding_day3",
    "entry_fee",
    "exit_fee",
    "execution_drag",
    "risk_reserve",
    "price_capture",
    "stress_loss",
    "expected_hours",
    "max_hold_hours",
)


def entry_economics(c, horizon):
    """The estimates a decision was taken on, kept with the position."""
    out = {k: c.get(k) for k in ENTRY_ECONOMICS_FIELDS if c.get(k) is not None}
    out["horizon_hours"] = c.get("expected_hours") or horizon
    if c.get("economics"):
        out["economics"] = dict(c["economics"])
    if c.get("entry_funding_refresh"):
        out["entry_funding_refresh"] = dict(c["entry_funding_refresh"])
    return out


def expected_price_capture(size, entry_gap, target_gap, baseline, widest, tiers):
    """Price-to-baseline value in USD, credited only when past returns support it.

    Losses toward the baseline are charged in full. Positive capture is probability-
    weighted by the qualified historical tier at the current deviation. The small
    Laplace adjustment avoids treating a handful of successful episodes as certainty.
    """
    gross = size * (entry_gap - target_gap)
    if gross < 0:
        return gross, 1.0
    if gross <= 0 or widest <= 0:
        return 0.0, 0.0
    move = entry_gap - baseline
    if move > widest:
        return 0.0, 0.0
    qualified = [
        t for t in tiers
        if t.get("qualified") and move >= t.get("level", 1.0) * widest
    ]
    if not qualified:
        return 0.0, 0.0
    tier = max(qualified, key=lambda t: t.get("level", 0.0))
    returns = max(0, int(tier.get("returns") or 0))
    missed = max(0, int(tier.get("missed") or 0))
    probability = (returns + 1.0) / (returns + missed + 2.0)
    return gross * probability, probability


def rank(rows, cfg, at):
    """Funding-direction pairs ranked by a rough signed funding + gap screen.

    The score is only a shortlist estimate per $1 notional. Price capture is not
    established until the history-based deep check.
    """
    end = at + cfg["wide_horizon"] * 3600
    out = []
    for a, by_venue in usable_rows(rows, at).items():
        for x, y in itertools.combinations(by_venue.values(), 2):
            l, s = sorted((x, y), key=lambda r: (r["rate"], r["venue"]))
            if s["rate"] - l["rate"] <= 0:
                continue
            nl, ns = payments_within(l, at, end), payments_within(s, at, end)
            funding = s["raw_rate"] * ns - l["raw_rate"] * nl
            fees = 2 * (l["fee"] + s["fee"])
            gap = math.log(s["mark"] / l["mark"])
            # Temporary market comparability guard (also used by rank_spreads).
            # A ticker collision / unit mismatch must not become a paper candidate.
            # Proper instrument identity proof is a separate required next step.
            if not math.isfinite(gap) or abs(gap) > 0.15:
                continue
            screen_score = funding + gap - fees
            out.append(
                dict(
                    pair_fields(a, l, s),
                    strategy="funding",
                    funding_gap=s["rate"] - l["rate"],
                    funding_horizon=funding,
                    fee_roundtrip=fees,
                    spread=gap,
                    screen_price_gap=gap,
                    screen_funding=funding,
                    screen_fees=fees,
                    screen_score=screen_score,
                    score=screen_score,
                    payment_counts={l["venue"]: nl, s["venue"]: ns},
                )
            )
    out.sort(key=lambda c: (-c["score"], c["asset"], c["long"], c["short"]))
    for i, c in enumerate(out):
        c["rank"] = i + 1
    return out


def usable_rows(rows, at, why=None):
    """One fresh perp market per venue and asset with a known taker fee and schedule;
    `why` (a dict) counts the markets left out, by reason."""
    groups = {}
    for r in rows:
        if r.get("kind", "perp") != "perp":
            continue
        if r.get("rate") is None:
            reason = "Funding oranı yok"
        elif not r.get("interval"):
            reason = "Funding aralığı yok"
        elif r.get("raw_rate") is None:
            reason = "Funding oranı yok"
        elif "contract_size" in r and not r["contract_size"]:
            # Book sizes and lots are in contracts; without the multiplier neither the
            # quantity nor the cost is known.
            reason = "Kontrat büyüklüğü bilinmiyor"
        elif r.get("fee") is None:
            reason = "Taker ücreti bilinmiyor"
        elif not (r.get("mark") or 0) > 0:
            reason = "Fiyat yok"
        elif r.get("price_type") == "last_trade":
            reason = "Yalnızca son işlem fiyatı"
        elif at - r["received"] > ROW_MAX_AGE:
            reason = "Veri eski"
        else:
            groups.setdefault(r["asset"], {}).setdefault(r["venue"], r)
            continue
        if why is not None:
            why[reason] = why.get(reason, 0) + 1
    return groups


def pair_fields(a, l, s):
    return dict(
        asset=a,
        long=l["venue"],
        short=s["venue"],
        rate_long=l["rate"],
        rate_short=s["rate"],
        raw_long=l["raw_rate"],
        raw_short=s["raw_rate"],
        interval_long=l["interval"],
        interval_short=s["interval"],
        next_long=l.get("next"),
        next_short=s.get("next"),
        fee_long=l["fee"],
        fee_short=s["fee"],
        leverage_long=l.get("leverage"),
        leverage_short=s.get("leverage"),
        rfq_long=bool(l.get("rfq")),
        rfq_short=bool(s.get("rfq")),
        lot_long=lot_of(l),
        lot_short=lot_of(s),
    )


def venue_choices():
    """Perp venues the desk scans: the only ones an account can be simulated on."""
    from wide_markets import CATALOG

    return [v for v, c in CATALOG.items() if c["scan"] and v != "LighterCore"]


def workspace_venues():
    """Perp DEXs a paper workspace may select: the initial universe, where scanned.
    Centralized exchanges stay read-only reference markets."""
    from wide_markets import CATALOG

    return [
        v
        for v in capabilities.PERP_DEXES
        if (CATALOG.get(v) or {}).get("scan") or v in FEED_VENUES
    ]


# Settings a workspace sets at its start and shows for its whole period.
WORKSPACE_FIELDS = (
    "wide_size",
    "wide_leverage",
    "wide_max_positions",
    "wide_risk",
    "wide_daily_loss",
    "wide_min_net",
    "wide_conv_leverage",
    "wide_conv_stop_pct",
    "wide_conv_hard_stop_pct",
    "wide_conv_stop_minutes",
    "wide_funding_enabled",
    "wide_conv_enabled",
)


def trades_csv(trades):
    """The period's closed trades for a spreadsheet; times are UTC epoch seconds."""
    out = io.StringIO(newline="")
    writer = csv.writer(out)
    writer.writerow(
        [
            "id",
            "asset",
            "strategy",
            "long",
            "short",
            "opened_utc",
            "closed_utc",
            "size_usd",
            "price_pnl_usd",
            "funding_usd",
            "estimated_funding_usd",
            "fees_usd",
            "net_usd",
            "pending_funding",
            "entry_reason",
            "close_reason",
            "funding_unverified_hours",
            "fill_ratio",
            "slippage_usd",
            "unverified_risk_usd",
            "outcome",
        ]
    )
    for x in trades:
        writer.writerow(
            [
                x.get("id"),
                x.get("asset"),
                x.get("strategy"),
                x.get("long"),
                x.get("short"),
                x.get("opened"),
                x.get("closed_at"),
                x.get("size"),
                x.get("price_pnl"),
                x.get("funding"),
                x.get("estimated_funding"),
                x.get("fees"),
                x.get("net"),
                x.get("pending"),
                x.get("entry_reason"),
                x.get("reason"),
                x.get("unverified"),
                x.get("fill_ratio", 1.0),
                x.get("slippage"),
                x.get("unverified_risk"),
                outcome_of(x),
            ]
        )
    return out.getvalue()


def lot_of(row):
    """A venue's order size rules, in base units and quote currency; None if unpublished."""
    return dict(
        step=row.get("step"), minimum=row.get("minimum"), min_quote=row.get("min_quote")
    )


def fit_lots(qty, price, lots):
    """Round an equal base quantity down to every leg's size step and check each venue's
    minimum order. A quantity no venue would accept is refused, never assumed."""
    steps = [x["step"] for x in lots if x and x.get("step")]
    if steps:
        big = max(steps)
        qty = math.floor(qty / big * (1 + 1e-9)) * big
        for step in steps:
            if abs(qty / step - round(qty / step)) > 1e-6:
                raise ValueError("Bacakların emir adımı uyumsuz; eşit miktar kurulamaz")
    for x in lots:
        if not x:
            continue
        if qty <= 0 or qty < (x.get("minimum") or 0) - 1e-12:
            raise ValueError("Borsanın asgari emir miktarının altında")
        if qty * price < (x.get("min_quote") or 0):
            raise ValueError("Borsanın asgari emir tutarının altında")
    return qty


def lot_floor(qty, price, lots):
    """The largest quantity at or below qty that every leg's order rules accept; 0 when
    none does (below a venue's minimum)."""
    try:
        return fit_lots(qty, price, lots) if qty > 0 else 0.0
    except ValueError:
        return 0.0


def ioc(levels, qty, buy, limit, extra=0.0):
    """An immediate-or-cancel order at `limit` against the visible book: the quantity
    filled (up to qty) at prices no worse than the limit, and its average price with
    the extra slippage. Nothing filled returns (0, None); the rest is cancelled."""
    remain, total = qty, 0.0
    for p, q in sorted(levels, reverse=not buy):
        if (p > limit) if buy else (p < limit):
            break
        take = min(remain, q)
        total += take * p
        remain -= take
        if remain < 1e-10:
            break
    filled = qty - max(remain, 0.0) if remain >= 1e-10 else qty
    if filled <= 1e-12:
        return 0.0, None
    return filled, total / filled * (1 + extra if buy else 1 - extra)


def round_counts(outcomes):
    """Pairs a round deep-checked, by final outcome; opened and skipped pairs were
    eligible, a pair rejected at entry (stale funding) was not."""
    final = list(outcomes.values())
    return dict(
        examined=len(final),
        eligible=sum(o in ("eligible", "opened", "skipped") for o in final),
        opened=final.count("opened"),
        skipped=final.count("skipped"),
        rejected=final.count("rejected"),
    )


class FillGuardRefused(ValueError):
    """The shared price guard (v2.fill_guard) refused a desk fill."""


def mid_of(book):
    return (max(p for p, q in book["bids"]) + min(p for p, q in book["asks"])) / 2


# Adverse assumptions the period's closed trades are run again under: a sound result
# survives them, not only the fills and funding the paper happened to get.
STRESS = (
    ("Kayma 2 katı", dict(slippage=1.0)),
    ("Ücret +%50", dict(fees=0.5)),
    ("Funding geliri −%25", dict(funding=0.25)),
    ("Tahmini değerlenen funding sayılmaz", dict(estimated=1.0)),
    ("Doğrulanmamış ödemeler aleyhte", dict(unverified=1.0)),
    (
        "Hepsi birlikte",
        dict(slippage=1.0, fees=0.5, funding=0.25, estimated=1.0, unverified=1.0),
    ),
)


def stressed(
    trades, slippage=0.0, fees=0.0, funding=0.0, estimated=0.0, unverified=0.0
):
    """Net of closed trades with extra slippage and fees (shares of what each trade
    paid), funding income cut by a share, estimated funding valuations removed, and
    every unpublished payment charged as the cost it would have been on a paying leg.
    A trade without a recorded slippage adds none."""
    total = 0.0
    for x in trades:
        est = estimated * max(x.get("estimated_funding") or 0.0, 0.0)
        total += (
            x["net"]
            - slippage * (x.get("slippage") or 0.0)
            - fees * x["fees"]
            - est
            - funding * max(x["funding"] - est, 0.0)
            + unverified * (x.get("unverified_risk") or 0.0)
        )
    return total


def scorecard(trades):
    """Per strategy and per venue pair: trades, net, average, winners, the worst trade
    and price result, fees against gross income (funding + price before fees), average
    hold, the deepest fall of the cumulative net from its high, slippage paid, and data
    reliability (unverified payments, share of funding valued on an estimate)."""
    groups = {}
    for x in sorted(trades, key=lambda x: x.get("closed_at") or 0):
        s = x.get("strategy") or "funding"
        for key in ((s, None, None), (s, x.get("long"), x.get("short"))):
            groups.setdefault(key, []).append(x)
    out = []
    for (s, lv, sv), xs in groups.items():
        nets = [x["net"] for x in xs]
        run = peak = fall = 0.0
        for n in nets:
            run += n
            peak = max(peak, run)
            fall = max(fall, peak - run)
        gross = sum(x["funding"] + x["price_pnl"] for x in xs)
        income = sum(max(x["funding"], 0.0) for x in xs)
        estimated = sum(max(x.get("estimated_funding") or 0.0, 0.0) for x in xs)
        holds = [
            (x["closed_at"] - x["opened"]) / 3600
            for x in xs
            if x.get("closed_at") is not None and x.get("opened") is not None
        ]
        slips = [x["slippage"] for x in xs if x.get("slippage") is not None]
        out.append(
            dict(
                strategy=s,
                long=lv,
                short=sv,
                pair=lv is not None or sv is not None,
                trades=len(xs),
                net=sum(nets),
                average=sum(nets) / len(xs),
                wins=sum(is_win(x) for x in xs),
                leg_recovery=sum(outcome_of(x) == OUTCOME_LEG_RECOVERY for x in xs),
                worst=min(nets),
                worst_price=min(x["price_pnl"] for x in xs),
                fees=sum(x["fees"] for x in xs),
                fee_share=sum(x["fees"] for x in xs) / gross if gross > 0 else None,
                hold_hours=statistics.mean(holds) if holds else None,
                drawdown=fall,
                slippage=sum(slips) if slips else None,
                unverified=sum(x.get("unverified") or 0 for x in xs),
                estimated_share=estimated / income if income > 0 else None,
            )
        )
    whole = [x for x in out if not x["pair"]]
    pairs = sorted(
        (x for x in out if x["pair"]), key=lambda x: (-x["trades"], -abs(x["net"]))
    )
    return whole + pairs[:30]


# Decision amounts that scale with the filled quantity when an entry fills partly.
SIZED_FIELDS = (
    "qty",
    "size",
    "entry_fee",
    "exit_fee",
    "execution_drag",
    "stress_loss",
    "net",
    "conservative_funding",
    "funding_day1",
    "funding_day3",
    "risk_reserve",
    "reversion_cost",
    "entry_capture",
    "exit_drag_proxy",
    "funding_cost_reserve",
)

RFQ_UNSUPPORTED = "RFQ yürütmesi henüz desteklenmiyor"


def split_rfq(ranked):
    """Separate pairs with an RFQ leg before any deep check.

    An RFQ market's public book is indicative, so it cannot be priced like a normal
    order book. Those pairs go to their own review queue, labelled, and never take a
    deep-check slot or block the asset's other venue combinations.
    """
    normal, rfq = [], []
    for c in ranked:
        if c.get("rfq_long") or c.get("rfq_short"):
            rfq.append(dict(c, eligible=False, reasons=[RFQ_UNSUPPORTED], net=None))
        else:
            normal.append(c)
    return normal, rfq


def rank_spreads(rows, at, cfg=None):
    """Cheap-long/rich-short pairs ranked by a rough joint screen score.

    Current gap is a screening signal, not expected profit; only the historical
    deep check may credit convergence to a baseline.
    """
    cfg = cfg or WIDE_DEFAULTS
    end = at + cfg["wide_horizon"] * 3600
    out = []
    for a, by_venue in usable_rows(rows, at).items():
        for x, y in itertools.combinations(by_venue.values(), 2):
            l, s = sorted((x, y), key=lambda r: (r["mark"], r["venue"]))
            gap = math.log(s["mark"] / l["mark"])
            # A same-ticker collision or contract-unit mismatch is not an arb signal.
            # Keep the discovery page's 15% comparability bound in the execution queue
            # too, so these rows cannot crowd real opportunities out of deep checks.
            if abs(gap) > 0.15:
                continue
            nl, ns = payments_within(l, at, end), payments_within(s, at, end)
            funding = s["raw_rate"] * ns - l["raw_rate"] * nl
            fees = 2 * (l["fee"] + s["fee"])
            screen_score = gap + funding - fees
            out.append(
                dict(
                    pair_fields(a, l, s),
                    strategy="convergence",
                    spread=gap,
                    funding_gap=s["rate"] - l["rate"],
                    funding_horizon=funding,
                    fee_roundtrip=fees,
                    screen_price_gap=gap,
                    screen_funding=funding,
                    screen_fees=fees,
                    screen_score=screen_score,
                    score=screen_score,
                    payment_counts={l["venue"]: nl, s["venue"]: ns},
                )
            )
    out.sort(key=lambda c: (-c["score"], c["asset"], c["long"], c["short"]))
    for i, c in enumerate(out):
        c["rank"] = i + 1
    return out


def matched(left, right, at, hours):
    """Matched closed 1h trade closes over the last `hours`; never forward-filled."""
    if left.get("price_type") != "trade" or right.get("price_type") != "trade":
        raise ValueError("Gerçek işlem mumu yok; oracle/eksik seri ile giriş yapılmaz")
    end = hour(at)
    times = [
        t
        for t in range(end - hours * 3600, end, 3600)
        if t in left["prices"] and t in right["prices"]
    ]
    if len(times) < hours * 0.95:
        raise ValueError(
            "%d günlük eşlenmiş 1h mum eksik (%d/%d saat)"
            % (hours // 24, len(times), hours)
        )
    return times


def history_days(left, right, at, minimum=30):
    """Longest whole-day window, from 30 down to `minimum`, with matched candles."""
    matched(left, right, at, minimum * 24)
    for days in range(30, minimum, -1):
        try:
            matched(left, right, at, days * 24)
            return days
        except ValueError:
            continue
    return minimum


def pair_stats(left, right, at, horizon, minimum=30):
    """Hedge quality on matched closed 1h trade candles over 7 days and the longest
    window available up to 30 days (reported as corr30 / history_days)."""
    long = history_days(left, right, at, minimum)
    out = dict(history_days=long)
    for days in (long, 7):
        times = matched(left, right, at, days * 24)
        a = [left["prices"][t] for t in times]
        b = [right["prices"][t] for t in times]
        ra = [math.log(a[i] / a[i - 1]) for i in range(1, len(a))]
        rb = [math.log(b[i] / b[i - 1]) for i in range(1, len(b))]
        c, beta = corr(ra, rb)
        if days == long:
            out["corr30"] = c
        if days != 7:
            continue
        out["corr"] = c
        spread = [math.log(y / x) for x, y in zip(a, b)]
        mean, sd = statistics.mean(spread), statistics.pstdev(spread)
        residual = statistics.pstdev([x - y for x, y in zip(ra, rb)])
        out.update(
            vol=max(statistics.pstdev(ra), statistics.pstdev(rb)),
            beta=beta,
            mean=mean,
            sd=sd,
            z=(spread[-1] - mean) / sd if sd > 1e-10 else 0.0,
            stress_fraction=3 * residual * math.sqrt(horizon),
            points=len(times),
        )
    return out


def crossings(series, deadband):
    """Sign changes of the price gap outside a small deadband, and two-sided days."""
    sign = count = 0
    days = {}
    for t, x in series:
        current = 1 if x > deadband else -1 if x < -deadband else 0
        if current and sign and current != sign:
            count += 1
        if current:
            sign = current
        lo, hi = days.get(t // 86400, (0.0, 0.0))
        days[t // 86400] = (min(lo, x), max(hi, x))
    two_sided = sum(lo < -deadband and hi > deadband for lo, hi in days.values())
    return count, two_sided


# Convergence tiers: (share of the widest past deviation from the normal gap at which
# the tier enters, share of the trade's loss budget it may risk). Each tier is sized so
# its loss at the hard stop fits its share: the widest tiers take the most risk.
CONV_TIERS = ((0.50, 0.20), (0.70, 0.30), (0.85, 0.50))
# A tier needs `wide_conv_min_episodes` past moves to its width that came back, and at
# most this many that did not come back within the maximum hold.
CONV_MAX_MISSES = 1
# Walk-forward check of the stop: how many separate times the first half's widest move
# was exceeded by the stop margin in the second half. A stop taken from history is only
# trusted when history did not keep breaking its own record.
CONV_MAX_BREACHES = 1


def excursions(series, level, target, cap_hours):
    """Past moves of the gap to `level`: the hours each took to come back to `target`
    within `cap_hours`, and how many did not come back in that time. A move still open
    with less than `cap_hours` of data after it is not decided yet and left out."""
    back, missed, start = [], 0, None
    for t, x in series:
        if start is None:
            if x >= level:
                start = t
        elif x <= target:
            hours = (t - start) / 3600
            if hours <= cap_hours:
                back.append(hours)
            else:
                missed += 1
            start = None
    if start is not None and (series[-1][0] - start) / 3600 > cap_hours:
        missed += 1
    return back, missed


def stop_breaches(series, margin):
    """The first half's widest move and how many separate times the second half went
    past it by more than `margin`: how often a stop set from history would have been
    hit on data it had not seen."""
    mid = (series[0][0] + series[-1][0]) / 2
    first = [x for t, x in series if t < mid]
    second = [x for t, x in series if t >= mid]
    if not first or not second:
        return None, 0
    top = max(first)
    limit = top * (1 + margin) if top > 0 else 0.0
    count, above = 0, False
    for x in second:
        if x > limit and not above:
            count, above = count + 1, True
        elif x <= max(top, 0.0):
            above = False
    return top, count


def convergence_stats(left, right, at, cfg):
    """Regular, stable crossings of the pair's normal gap over both 7 and 30 days, the
    widest past move away from it, and for each tier how often a move to its width
    came back and how long that took.

    Gap is log(short venue / long venue): the short venue is the dearer one now. The
    normal gap (baseline) is the median over the window, so two venues that always
    differ a little (0.99 vs 0.98) still revert: crossings, moves and the target are
    measured around the baseline instead of zero.
    """
    days = history_days(left, right, at, cfg.get("wide_min_history_days", 30))
    times = matched(left, right, at, days * 24)
    series = [(t, math.log(right["prices"][t] / left["prices"][t])) for t in times]
    week = [x for x in series if x[0] >= hour(at) - 7 * 86400]
    xs30 = [x for t, x in series]
    xs7 = [x for t, x in week]
    mean30, sd30 = statistics.mean(xs30), statistics.pstdev(xs30)
    mean7, sd7 = statistics.mean(xs7), statistics.pstdev(xs7)
    base30, base7 = statistics.median(xs30), statistics.median(xs7)
    dev = [(t, x - base30) for t, x in series]
    deadband = max(0.00002, sd30 * 0.15)
    cross7, days7 = crossings([x for x in dev if x[0] >= week[0][0]], deadband)
    cross30, days30 = crossings(dev, deadband)
    target = cfg["wide_conv_exit_bps"] / 10000
    widest = max(x for t, x in dev)
    half_max, breaches = stop_breaches(dev, cfg["wide_conv_stop_pct"] / 100)
    tiers = []
    for level, risk in CONV_TIERS:
        back, missed = (
            excursions(dev, level * widest, target, cfg["wide_conv_max_hold_hours"])
            if widest > 0
            else ([], 0)
        )
        tiers.append(
            dict(
                level=level,
                risk=risk,
                gap=base30 + level * widest,
                returns=len(back),
                missed=missed,
                avg_hours=statistics.mean(back) if back else None,
                max_hours=max(back) if back else None,
                qualified=len(back) >= cfg["wide_conv_min_episodes"]
                and missed <= CONV_MAX_MISSES,
            )
        )
    return dict(
        baseline=base30,
        baseline7=base7,
        cross7=cross7,
        cross30=cross30,
        two_sided7=days7,
        two_sided30=days30,
        mean7=mean7,
        sd7=sd7,
        mean30=mean30,
        sd30=sd30,
        history_days=days,
        widest=widest,
        half_max=half_max,
        breaches=breaches,
        tiers=tiers,
        episodes=tiers[0]["returns"],
        avg_close_hours=tiers[0]["avg_hours"],
        max_close_hours=tiers[0]["max_hours"],
    )


def realized_raw(rows, interval, at):
    """Conservative per-payment rate from the last 24h: None if payments are missing."""
    recent = [r["rate"] for r in rows if at - 86400 < r["ts"] <= at]
    if len(recent) < max(1, int(86400 / interval) - 1):
        return None
    return statistics.mean(recent)


def covered_since(rows, start, end, gap):
    """Earliest time from which (t, end] has no stretch longer than `gap` without a
    published payment: `start` when the whole window is covered, `end` when even the
    latest payment is missing."""
    ts = sorted({r["ts"] for r in rows if start < r["ts"] <= end}, reverse=True)
    if not ts or end - ts[0] > gap:
        return end
    since = ts[0]
    for t in ts[1:]:
        if since - t > gap:
            break
        since = t
    return start if since - start <= gap else since


def payment_shortfall(rows, start, end, interval):
    """None when (start, end] holds at least PAYMENT_COVERAGE of the payments the venue's
    interval implies and no stretch longer than the allowed gap without one; otherwise
    (payments held, payments expected)."""
    have = sum(start < r["ts"] <= end for r in rows)
    expected = int((end - start) // interval) if interval else 0
    gap = max(FUNDING_GAP, (interval or 0) + 900)
    if (
        have >= expected * PAYMENT_COVERAGE
        and covered_since(rows, start, end, gap) <= start
    ):
        return None
    return have, expected


def daily_carry(long_rows, short_rows, at, days):
    """Realized funding of long/short per $1 notional for each of the last `days` days
    (index 0 = the last 24h): what the short leg received minus what the long leg paid,
    summed over the payments each venue published."""
    out = [0.0] * days
    for rows, sign in ((short_rows, 1), (long_rows, -1)):
        for r in rows:
            age = at - r["ts"]
            if 0 <= age < days * 86400:
                out[int(age // 86400)] += sign * r["rate"]
    return out


def usd(x):
    return ("-" if x < 0 else "+" if x > 0 else "") + "$%.2f" % abs(x)


class EngineSource:
    """The paper desk's data source: every venue through its connector (connectors.py),
    plus the history keeper's stored record."""

    def __init__(self, engine):
        self.engine = engine
        self.connectors = Connectors(engine)
        self.excluded = {}

    def market_rows(self):
        rows = self.connectors.market_rows()
        self.excluded = dict(self.connectors.excluded)
        return rows

    def book(self, v, a):
        # Extended RFQ's normal REST book is indicative. Paper fills on these markets
        # must use the separate, sequenced real-book stream or fail closed.
        market = getattr(self.engine, "feed", None)
        meta = (getattr(market, "meta", {}) or {}).get(v, {})
        row = meta.get(a) if isinstance(meta, dict) else None
        if v == "Extended" and row and row.get("rfq"):
            return self.engine.rfq.book(a)
        return self.connectors.get(v).book(a)

    def history_states(self):
        """The history keeper's per-market state (coverage, complete), by key."""
        keeper = getattr(self.engine, "history", None)
        if keeper is None:
            return {}
        with keeper.lock:
            return {k: dict(v) for k, v in keeper.state.items() if k[2] == "perp"}

    def prices(self, v, a):
        keeper = getattr(self.engine, "history", None)
        if keeper is not None:
            from desk_analytics import DeskHistorySource
            # The running desk never downloads a 30-day window while holding the
            # decision lock. The keeper owns backfill; partial/stale windows remain
            # partial and are rejected by matched()/history_days(), not fabricated.
            prices = keeper.db.candles(v, a, "perp", hour(now()) - 720 * 3600)
            if not prices:
                raise ValueError("İşlem mumu yok; arka plan geçmiş kuyruğu bekleniyor")
            return dict(prices=prices,
                        price_type=DeskHistorySource(self.engine).price_type(v, a),
                        audit_ids=[], end=hour(now()))
        try:
            live = self.connectors.get(v).candles(a)
        except Exception as ex:
            live, error = None, ex
        # A venue with a short public history still has what the keeper recorded.
        kept = (
            keeper.db.candles(v, a, "perp", hour(now()) - 720 * 3600)
            if keeper is not None
            else {}
        )
        if live is None:
            if not kept:
                raise error
            # Stored closes keep their source's label (Arcus stays "oracle").
            from desk_analytics import DeskHistorySource

            return dict(
                prices=kept,
                price_type=DeskHistorySource(self.engine).price_type(v, a),
                audit_ids=[],
                end=hour(now()),
            )
        if kept and live.get("price_type") == "trade":
            live = dict(live, prices={**kept, **live["prices"]})
        return live

    def current_funding(self, v, a):
        return self.connectors.get(v).current_funding(a)

    def funding(self, v, a, start):
        return self.connectors.get(v).funding(a, start)

    def stored_funding(self, v, a, start):
        """Payments the background history keeper recorded (up to 30 days)."""
        keeper = getattr(self.engine, "history", None)
        return keeper.db.funding(v, a, start) if keeper is not None else []

    def analysis_funding(self, v, a, start):
        """Decision history is read locally; settlement still refreshes the venue."""
        if getattr(self.engine, "history", None) is not None:
            return self.stored_funding(v, a, start)
        return self.funding(v, a, start)


# A rejected pair waits this long before it is deep-checked again, so the next ranked
# pairs get their turn; missing history is retried sooner since the keeper fills it.
REJECT_COOLDOWN = 1800
HISTORY_RETRY = 900
HISTORY_MARKERS = ("mum eksik", "işlem mumu yok", "geçmişi eksik")
# A leg whose data could not be read is set aside this long, so the other pairs that
# use it do not spend deep-check slots on the same failure; a book read is retried
# sooner than a missing price history.
LEG_HISTORY_RETRY = HISTORY_RETRY
LEG_BOOK_RETRY = 120
# Reasons measured over days change slowly: such a pair waits longer, so its deep-check
# slot goes to pairs further down the list. A pair waits for its slowest reason, since
# it cannot qualify before every reason clears.
SLOW_REASONS = {
    "3 günde gerçekleşen funding bu yönde avantaj göstermiyor": 3 * 3600,
    "7 günde gerçekleşen funding bu yönde avantaj göstermiyor": 6 * 3600,
    "Avantaj tek bir güne dayanıyor": 6 * 3600,
    "7g getiri korelasyonu sınır altında": 6 * 3600,
    "7g / 30g getiri korelasyonu sınır altında": 6 * 3600,
    "Hedge beta uyumsuz": 6 * 3600,
    "Normal fiyat farkı kayıyor": 3 * 3600,
    "Geçmiş sınır ileri dönemde aşıldı": 6 * 3600,
    "Kademe için geçmiş dönüş yetersiz": 3 * 3600,
    "Bu yönde geçmiş açılma yok": 3 * 3600,
}


def reason_wait(group):
    """How long a pair rejected for this kind of reason waits (keys match as prefixes,
    since some reasons name their window)."""
    if "RFQ akışı" in group or "RFQ defteri" in group:
        return 60
    return next(
        (t for k, t in SLOW_REASONS.items() if group.startswith(k)), REJECT_COOLDOWN
    )


# Deep checks are counted per pair over this window for the funnel.
CHECKED_WINDOW = 3600


def reason_group(reason):
    """A rejection's kind; measured values follow " · " and stay out of the group."""
    low = reason.replace("İ", "i").replace("I", "ı").lower()
    if any(m in low for m in HISTORY_MARKERS):
        return "Geçmiş eksik"
    return reason.split(" · ")[0]


class WidePaper:
    def __init__(self, store, source, sleep=time.sleep):
        self.store = store
        self.source = source
        self.sleep = sleep
        # A stored setting that is no longer used (e.g. the removed profit lock) is dropped.
        self.cfg = {
            k: v
            for k, v in {**WIDE_DEFAULTS, **store.get("wide_config", {})}.items()
            if k in WIDE_DEFAULTS
        }
        self.positions = store.get("wide_positions", [])
        self.closed = store.get("wide_closed", [])
        self.wallet = store.get("wide_wallet", {"cash": self.cfg["wide_capital"]})
        # Taker fees the user read from their own account, by venue; public otherwise.
        self.fees = store.get("wide_fees", {})
        if not self.traded():
            moved = self.moved_defaults()
            if moved:
                self.cfg.update(moved)
                self.wallet = {"cash": self.cfg["wide_capital"]}
        self.manual_close = set()
        self.candidates = []
        self.assessed = []
        self.conv_candidates = []
        self.rfq_review = []
        self.rejected = {}
        # The latest decision per pair, kept past the cooldown for the pair pages.
        self.decisions = {}
        self.review = dict(
            rounds=0, examined=0, eligible=0, skipped=0, opened=0, reasons={}
        )
        # Last deep check per pair, and each pair's final outcome in the latest round
        # ({strategy: {pair: outcome}}), for the funnel.
        self.checked = {}
        self.round = {}
        self.funnel = None
        self.rows = {}
        self.last_cycle = None
        self.cycle_seconds = None
        self.error = None
        self.cache = {}
        # {(venue, asset): {"until", "reason"}}: legs whose data could not be read.
        self.legs_down = {}
        self.latency_ms = 750
        self.extra_slippage = 0.0001
        # Measured round trips of each venue's public book request, in seconds.
        self.rtt = collections.defaultdict(lambda: collections.deque(maxlen=50))
        # Normalized trades, periods and append-only cash events (migration 1).
        self.ledger = Ledger(store)
        # What each venue's connector is verified to support, from live evidence.
        self.capabilities = capabilities.Registry(store.get("capability_state", {}))
        self.registry = self.capabilities.evaluate(now())
        self.capability_saved = 0
        # Why no paper position was opened: stage counts and coded reasons per cycle.
        self.diag = zero_trade.Diagnostics(store.get("wide_zero_trade", {}))

    def update_registry(self, rows, at):
        """Feed this round's evidence to the capability registry and re-derive it."""
        reg = self.capabilities
        reg.observe_rows(rows, at)
        states = getattr(self.source, "history_states", None)
        if states:
            try:
                reg.observe_history(states(), at, self.cfg["wide_min_history_days"])
            except Exception:
                pass
        stored = getattr(self.source, "stored_funding", None)
        if stored:
            reg.check_intervals(rows, stored, at, at - PERSIST_DAYS * 86400)
        self.registry = reg.evaluate(at)
        # The evidence is kept across restarts; written at most once a minute, so a
        # restart loses at most the last minute of it.
        if at - self.capability_saved >= CAPABILITY_SAVE_SECONDS:
            self.store.put("capability_state", reg.state())
            self.capability_saved = at

    def market_evidence(self, venue, asset):
        """One market's own evidence as the gate sees it now. Read from the API while
        a cycle may be adding evidence: a read that meets a dict being resized is
        simply repeated."""
        for _ in range(3):
            try:
                return self.capabilities.market_evidence(
                    venue, asset, self.rows.get((venue, asset)), now()
                )
            except RuntimeError:
                continue
        raise ValueError("Kanıt şu an güncelleniyor; tekrar deneyin")

    def capability_summary(self):
        """Per venue: which strategies it may trade and what blocks the others."""
        return {
            v: dict(
                perp_dex=x["perp_dex"],
                connector=x["connector"],
                blocked=x["strategies"],
            )
            for v, x in self.registry.items()
        }

    # --- state ---------------------------------------------------------------
    def persist(self):
        with self.store.lock:
            for k, v in (
                ("wide_positions", self.positions),
                ("wide_closed", self.closed[-500:]),
                ("wide_wallet", self.wallet),
                ("wide_config", self.cfg),
                ("wide_zero_trade", self.diag.state()),
            ):
                self.store.db.execute(
                    "insert or replace into kv values(?,?)", (k, json.dumps(v))
                )
            self.store.db.commit()

    def events(self, kind, message, **kwargs):
        self.store.event("WIDE_" + kind, dict(message=message, **kwargs))

    def moved_defaults(self):
        """Settings still at an earlier default; a desk without trades, or a new period,
        takes the current ones. Values the user changed stay."""
        return {
            k: WIDE_DEFAULTS[k]
            for k, old in OLD_DEFAULTS.items()
            if self.cfg.get(k) == old
        }

    def per_venue(self):
        """Each account venue holds its own collateral (set by a reset)."""
        return "venues" in self.wallet

    def credit(self, venue, amount):
        self.wallet["cash"] += amount
        if self.per_venue():
            self.wallet["venues"][venue] = (
                self.wallet["venues"].get(venue, 0.0) + amount
            )

    def balance(self, venue=None):
        legs = [
            leg
            for p in self.positions
            for leg in p["legs"]
            if not leg["closed"] and (venue is None or leg["venue"] == venue)
        ]
        pnl = sum(leg.get("price_pnl", 0) for leg in legs)
        margin = sum(leg["margin"] for leg in legs)
        cash = (
            self.wallet["cash"]
            if venue is None
            else self.wallet.get("venues", {}).get(venue, 0.0)
        )
        equity = cash + pnl
        return dict(cash=cash, equity=equity, margin=margin, free=equity - margin)

    def headroom(self, venue=None):
        """Free collateral after the reserve; per venue in per-venue mode, where a
        venue outside the account list has none."""
        if venue is not None and not self.per_venue():
            venue = None
        if venue is not None and venue not in self.wallet["venues"]:
            return 0.0
        b = self.balance(venue)
        return max(0, b["free"] - max(0, b["equity"]) * self.cfg["wide_reserve"])

    def venue_balances(self):
        if not self.per_venue():
            return []
        fees = {}
        for (v, a), r in self.rows.items():
            fees.setdefault(v, [])
            if r.get("fee") is not None:
                fees[v].append(r["fee"])
        excluded = getattr(self.source, "excluded", {})
        out = []
        for v in self.wallet["venues"]:
            known = fees.get(v, [])
            if known:
                reason = None
            elif v in fees:
                reason = excluded.get(v) or "Taker ücreti bilinmiyor"
            else:
                reason = "Piyasa verisi yok"
            out.append(
                dict(
                    venue=v,
                    **self.balance(v),
                    headroom=self.headroom(v),
                    data=bool(known),
                    reason=reason,
                    fee=max(set(known), key=known.count) if known else None,
                    fee_source=(
                        "user" if v in self.fees else ("public" if known else None)
                    ),
                    latency_ms=round(self.latency(v) * 1000),
                    measured=len(self.rtt[v]),
                )
            )
        return out

    def daily_pnl(self):
        day = (
            dt.datetime.fromtimestamp(now(), dt.timezone(dt.timedelta(hours=3)))
            .date()
            .isoformat()
        )
        equity = self.wallet["cash"] + sum(
            p.get("unrealized", 0) for p in self.positions
        )
        base = self.store.get("wide_daily", {})
        if base.get("day") != day:
            base = {"day": day, "equity": equity}
            self.store.put("wide_daily", base)
        return equity - base["equity"]

    def validated(self, changes):
        """The config with `changes` applied, each value checked against its limits."""
        fresh = dict(self.cfg)
        for k, v in changes.items():
            if k in BOOLS:
                if not isinstance(v, bool):
                    raise ValueError(k + " true/false olmalı")
                fresh[k] = v
                continue
            if k not in LIMITS:
                raise ValueError("Bilinmeyen ayar")
            n = number(v)
            lo, hi = LIMITS[k]
            if not lo <= n <= hi:
                raise ValueError(k + " sınır dışında")
            fresh[k] = int(n) if isinstance(WIDE_DEFAULTS[k], int) else n
        return fresh

    def update_config(self, changes):
        fresh = self.validated(changes)
        if fresh["wide_capital"] != self.cfg["wide_capital"]:
            if self.per_venue():
                raise ValueError(
                    "Borsa başı teminat yalnızca Arşivle ve sıfırla ile değişir"
                )
            if self.traded():
                raise ValueError(
                    "Çoklu borsa sermayesi işlem kayıtlarından sonra değiştirilemez"
                )
            self.wallet = {"cash": fresh["wide_capital"]}
            self.store.put("wide_daily", {})
        changed = fresh != self.cfg
        self.cfg = fresh
        self.persist()
        if changed:
            self.note_change()
        self.events("CONFIG", "Çoklu borsa paper ayarları güncellendi")

    def set_fees(self, changes):
        """Taker fee per venue as a fraction (0.00045 = %0.045), read from the user's own
        account page. None removes an entry and the public tariff applies again."""
        choices = venue_choices()
        fresh = dict(self.fees)
        for v, fee in changes.items():
            if v not in choices:
                raise ValueError("Taranmayan borsa: " + str(v))
            if fee is None:
                fresh.pop(v, None)
                continue
            n = number(fee)
            if not 0 <= n <= 0.01:
                raise ValueError(v + " ücreti %0 ile %1 arasında olmalı")
            fresh[v] = n
        if fresh == self.fees:
            return
        self.fees = fresh
        self.store.put("wide_fees", fresh)
        self.note_change()
        self.events("FEES", "Borsa ücretleri güncellendi", fees=fresh)

    def with_fees(self, rows):
        return [
            (
                dict(r, fee=self.fees[r["venue"]], fee_source="user")
                if r["venue"] in self.fees
                else r
            )
            for r in rows
        ]

    def mark_epoch(self, at):
        """A period without a reset starts at its first recorded cycle or change."""
        if self.store.get("wide_epoch_start", None) is None:
            self.store.put("wide_epoch_start", at)

    def note_change(self):
        """A settings change inside a period: its results mix two configurations."""
        self.mark_epoch(now())
        run = self.store.get("wide_run", {})
        run.setdefault("changes", []).append(now())
        self.store.put("wide_run", run)

    def reset(self, capital=None, venue_capital=None, venues=ACCOUNT_VENUES):
        """Start a new paper period: archive closed trades and their results, then begin
        again from fresh capital. Results of different capitals are never mixed. With
        venue_capital every account venue starts with that much of its own collateral.
        """
        if self.positions:
            raise ValueError("Açık pozisyonlar kapanmadan paper sıfırlanamaz")
        lo, hi = LIMITS["wide_capital"]
        if venue_capital is not None:
            # One amount for every listed venue, or {venue: amount} per venue.
            if isinstance(venue_capital, dict):
                amounts = {v: number(x) for v, x in venue_capital.items()}
            else:
                amounts = {
                    v: number(venue_capital)
                    for v in dict.fromkeys(venues or ACCOUNT_VENUES)
                }
            venues = list(amounts)
            known = set(venue_choices()) | set(workspace_venues())
            unknown = [v for v in venues if v not in known]
            if unknown:
                raise ValueError("Taranmayan borsa: " + ", ".join(map(str, unknown)))
            if len(venues) < 2:
                raise ValueError("En az iki borsa gerekli")
            if any(not lo <= x <= hi for x in amounts.values()):
                raise ValueError("Borsa başı teminat sınır dışında")
            capital = sum(amounts.values())
        else:
            capital = (
                WIDE_DEFAULTS["wide_capital"] if capital is None else number(capital)
            )
        if not lo <= capital <= hi:
            raise ValueError("wide_capital sınır dışında")
        trades = self.period_trades()
        epochs = self.store.get("wide_epochs", [])
        epochs.append(
            dict(
                started=self.store.get("wide_epoch_start", None),
                ended=now(),
                capital=self.cfg["wide_capital"],
                cash=self.wallet["cash"],
                venues=self.wallet.get("venues"),
                trades=len(trades),
                net=sum(p["net"] for p in trades),
                report=self.report(),
                period=self.period_report(),
                closed=self.closed,
                workspace=self.store.get("wide_workspace", None),
                config={k: self.cfg.get(k) for k in WORKSPACE_FIELDS},
            )
        )
        self.store.put("wide_epochs", epochs)
        self.store.put("wide_workspace", None)
        self.store.put("wide_epoch_start", now())
        self.store.put("wide_run", {})
        self.store.put("wide_equity", [])
        self.store.put("wide_ledger", {})
        self.closed = []
        self.cfg.update(self.moved_defaults())
        self.cfg["wide_capital"] = capital
        self.wallet = {"cash": capital}
        if venue_capital is not None:
            self.wallet["venues"] = dict(amounts)
        self.store.put("wide_daily", {})
        self.persist()
        self.ledger.new_period(
            epochs[-1],
            self.store.get("wide_epoch_start", None),
            self.wallet,
            None,
            {k: self.cfg.get(k) for k in WORKSPACE_FIELDS + ("wide_capital",)},
            now(),
        )
        self.events(
            "RESET",
            "Paper yeni dönemle sıfırlandı; önceki dönem arşivlendi",
            capital=capital,
            venue_capital=venue_capital,
            archived=len(trades),
        )

    def start_workspace(self, venues, strategies, config=None):
        """A new paper period on selected perp DEXs only, each with its own collateral,
        with the chosen strategies and settings applied at the start (so they are the
        period's configuration, not a change inside it). The current period is archived
        with its own configuration first; nothing is reset without this explicit call.
        """
        if not isinstance(venues, dict) or not venues:
            raise ValueError("Çalışma alanı için borsa seçilmedi")
        allowed = workspace_venues()
        outside = [v for v in venues if v not in allowed]
        if outside:
            raise ValueError(
                "Çalışma alanında yalnızca taranan perp DEX'ler seçilebilir: "
                + ", ".join(map(str, outside))
            )
        strategies = strategies or {}
        if strategies.get("hybrid"):
            raise ValueError("Hibrit strateji henüz yok (Faz 2)")
        funding = bool(strategies.get("funding"))
        conv = bool(strategies.get("convergence"))
        if not (funding or conv):
            raise ValueError("En az bir strateji seçin")
        config = dict(config or {})
        fixed = [k for k in config if k not in WORKSPACE_FIELDS or k in BOOLS]
        if fixed:
            raise ValueError("Çalışma alanında ayarlanamaz: " + ", ".join(fixed))
        fresh = self.validated(config)
        self.reset(venue_capital=venues)
        self.cfg = {
            **self.cfg,
            **{k: fresh[k] for k in config},
            "wide_funding_enabled": funding,
            "wide_conv_enabled": conv,
            "wide_enabled": True,
        }
        ws = dict(
            started=now(),
            venues=dict(self.wallet["venues"]),
            strategies=dict(funding=funding, convergence=conv, hybrid=False),
            config={k: self.cfg[k] for k in WORKSPACE_FIELDS},
            disabled=[],
        )
        self.store.put("wide_workspace", ws)
        self.persist()
        self.ledger.set_workspace(ws, ws["config"])
        self.events(
            "WORKSPACE",
            "Yeni paper çalışma alanı başlatıldı",
            venues=ws["venues"],
            strategies=ws["strategies"],
        )
        return ws

    def workspace(self):
        return self.store.get("wide_workspace", None)

    def set_venue_enabled(self, venue, enabled):
        """Stop (or resume) new entries on one workspace venue. Its collateral and open
        legs stay; the change is recorded as a settings change of the period."""
        ws = self.workspace()
        if not ws:
            raise ValueError("Önce bir çalışma alanı başlatın")
        if venue not in ws["venues"]:
            raise ValueError("Çalışma alanında olmayan borsa: " + str(venue))
        off = set(ws.get("disabled", []))
        before = set(off)
        if enabled:
            off.discard(venue)
        else:
            off.add(venue)
        if off == before:
            return ws
        ws["disabled"] = sorted(off)
        self.store.put("wide_workspace", ws)
        self.note_change()
        self.events(
            "VENUE",
            ("Yeni girişler açıldı: " if enabled else "Yeni girişler kapatıldı: ")
            + venue,
        )
        return ws

    def close_all(self):
        """Ask every open paper position to close on the next round."""
        ids = [p["id"] for p in self.positions]
        self.manual_close.update(ids)
        self.events(
            "CLOSE_ALL", "Tüm paper pozisyonları için kapanış istendi", count=len(ids)
        )
        return len(ids)

    def workspace_choices(self):
        """Every initial perp DEX, whether a workspace may select it, and what its
        capabilities allow."""
        allowed = set(workspace_venues())
        out = []
        for v in capabilities.PERP_DEXES:
            entry = self.registry.get(v) or {}
            out.append(
                dict(
                    venue=v,
                    selectable=v in allowed,
                    connector=entry.get("connector"),
                    blocked=entry.get("strategies", {}),
                )
            )
        return out

    def epochs(self):
        return [
            {k: v for k, v in e.items() if k != "closed"}
            for e in self.store.get("wide_epochs", [])
        ]

    def traded(self):
        """Any real (filled) position, open or closed."""
        return bool(self.positions) or any(p.get("legs") for p in self.closed)

    # --- cached public reads ---------------------------------------------------
    def cached(self, key, ttl, fn):
        hit = self.cache.get(key)
        if hit and now() - hit[0] < ttl:
            return hit[1]
        value = fn()
        self.cache[key] = (now(), value)
        return value

    def funding_rows(self, v, a, start):
        return self.cached(
            ("funding", v, a, hour(start)),
            FUNDING_TTL,
            lambda: self.source.funding(v, a, start),
        )

    def funding_window(self, v, a, at, days):
        """Published payments in the last `days` days: the venue's own history for the
        last week, completed by the keeper's stored record; one payment counts once."""
        start = at - days * 86400
        analysis = getattr(self.source, "analysis_funding", None)
        if analysis:
            return sorted((r for r in analysis(v, a, start) if start < r["ts"] <= at),
                          key=lambda r: r["ts"])
        merged = {}
        stored = getattr(self.source, "stored_funding", None)
        if stored:
            try:
                for r in stored(v, a, start):
                    merged[round(r["ts"] / 60)] = r
            except Exception:
                pass
        try:
            live = self.funding_rows(v, a, at - min(days, PERSIST_DAYS) * 86400)
        except Exception:
            if not merged:
                raise
            live = []
        for r in live:
            merged[round(r["ts"] / 60)] = r
        return sorted(
            (r for r in merged.values() if start < r["ts"] <= at),
            key=lambda r: r["ts"],
        )

    def price_history(self, v, a):
        try:
            return self.cached(
                ("prices", v, a), HISTORY_TTL, lambda: self.source.prices(v, a)
            )
        except KeyError as ex:
            # The source holds no record for this leg at all.
            reason = "%s %s: fiyat geçmişi okunamadı" % (v, a)
            self.leg_down(v, a, reason, LEG_HISTORY_RETRY)
            raise ValueError(reason) from ex
        except Exception as ex:
            self.leg_down(v, a, "%s %s: %s" % (v, a, ex), LEG_HISTORY_RETRY)
            raise

    def leg_down(self, v, a, reason, wait):
        self.legs_down[(v, a)] = dict(until=now() + wait, reason=str(reason)[:200])

    def leg_unavailable(self, c, at):
        """Why a pair's leg is set aside right now (None when both legs are usable)."""
        for v in (c["long"], c["short"]):
            x = self.legs_down.get((v, c["asset"]))
            if x and x["until"] > at:
                return x["reason"]
        return None

    def price_research(self, at):
        """History-only price statistics for the best research-only convergence pairs,
        shown apart from execution eligibility. They leave funding out: the pair is
        research only because its carry could not be bounded on its own evidence, so
        the figures are never a net result and never open a trade."""

        def stats(c):
            try:
                st = convergence_stats(
                    self.price_history(c["long"], c["asset"]),
                    self.price_history(c["short"], c["asset"]),
                    at,
                    self.cfg,
                )
            except Exception as ex:
                return dict(error=str(ex)[:160])
            return {
                k: st[k]
                for k in (
                    "baseline",
                    "widest",
                    "cross7",
                    "cross30",
                    "episodes",
                    "avg_close_hours",
                    "max_close_hours",
                    "history_days",
                )
            }

        shown = 0
        for c in self.conv_candidates:
            if shown >= PRICE_RESEARCH_TOP:
                break
            if not c.get("research"):
                continue
            shown += 1
            c["price_research"] = dict(
                self.cached(
                    ("price_research",) + self.pair_key(c),
                    HISTORY_TTL,
                    lambda c=c: stats(c),
                ),
                funding=PRICE_ONLY_NOTE,
            )

    # --- entry ---------------------------------------------------------------
    def blocked(self, c):
        cfg = self.cfg
        reasons = []
        if any(p["asset"] == c["asset"] for p in self.positions):
            reasons.append("Bu varlıkta açık çoklu borsa pozisyonu var")
        if any(
            p["asset"] == c["asset"]
            and now() - p.get("closed_at", 0) < cfg["wide_cooldown_seconds"]
            for p in self.closed
        ):
            reasons.append("Kapanış sonrası bekleme süresi")
        return reasons

    def entry_halt(self):
        """Why no new position may open now, or None."""
        busy = [p["status"] for p in self.positions if p["status"] != "OPEN"]
        if busy:
            return "açık pozisyon " + busy[0] + " durumunda"
        if len(self.positions) >= self.cfg["wide_max_positions"]:
            return "pozisyon sınırı dolu"
        if self.daily_pnl() <= -self.cfg["wide_daily_loss"]:
            return "günlük kayıp limiti doldu"
        return None

    def risk_budget(self):
        """Loss one new trade may risk: the per-trade limit or what is left of the day's."""
        return min(
            self.cfg["wide_risk"], self.cfg["wide_daily_loss"] + self.daily_pnl()
        )

    @staticmethod
    def worst_loss(c):
        return c["entry_fee"] + c["exit_fee"] + c["execution_drag"] + c["stress_loss"]

    def priced(
        self, c, leverage_cap, stress, size, vol=0.0, hold=24, budget=None, books=None
    ):
        """Size against margin, reserve and loss budget (or a share of it); VWAP all four
        fills on fresh books (the ones just read when given)."""
        cfg = self.cfg
        a, lv, sv = c["asset"], c["long"], c["short"]
        lb, sb = books or (self.book(lv, a), self.book(sv, a))
        if (
            abs(lb["received"] - sb["received"]) > 5
            or now() - min(lb["received"], sb["received"]) > 30
        ):
            raise ValueError("İki bacak defterleri güncel/senkron değil")
        mid = {
            v: (max(p for p, q in b["bids"]) + min(p for p, q in b["asks"])) / 2
            for v, b in ((lv, lb), (sv, sb))
        }
        # Leverage is a ceiling: each leg stands alone on its venue, so a 4-sigma single
        # leg move over the hold must stay inside half of its liquidation distance.
        move = 4 * vol * math.sqrt(max(1, hold))
        leverage = max(
            1.0,
            min(
                [leverage_cap, LEG_SAFETY / move if move > 0 else leverage_cap]
                + [x for x in (c.get("leverage_long"), c.get("leverage_short")) if x]
            ),
        )
        fee_l, fee_s = c["fee_long"], c["fee_short"]
        extra = self.extra_slippage
        if self.daily_pnl() <= -cfg["wide_daily_loss"]:
            raise ValueError("Günlük kayıp limiti doldu")
        budget = (
            self.risk_budget() if budget is None else min(budget, self.risk_budget())
        )
        # Margin plus entry fee of both legs per $1 notional, at the worst accepted fill.
        # In per-venue mode each leg is funded by its own venue's free collateral.
        if self.per_venue():
            room = min(
                self.headroom(v) / ((1 + FILL_TOLERANCE) * (1 / leverage + f))
                for v, f in ((lv, fee_l), (sv, fee_s))
            )
        else:
            room = self.headroom() / (
                (1 + FILL_TOLERANCE) * (2 / leverage + fee_l + fee_s)
            )
        notional = min(
            size,
            room,
            budget / max(stress + c["fee_roundtrip"] + 4 * extra, 1e-4),
        )
        price = (mid[lv] + mid[sv]) / 2
        if notional < MIN_NOTIONAL:
            raise ValueError("Risk/marjin sınırı sonrası büyüklük minimumun altında")
        # Equal base quantity on both legs, in sizes both venues accept. The loss budget
        # must also hold the books' own bid-ask spread, which the first sizing cannot
        # see: the quantity shrinks until fees, spread and stress all fit inside it.
        for _ in range(4):
            qty = fit_lots(
                notional / price, price, [c.get("lot_long"), c.get("lot_short")]
            )
            if qty * price < MIN_NOTIONAL:
                raise ValueError(
                    "Risk/marjin sınırı sonrası büyüklük minimumun altında"
                )
            la = walk(lb["asks"], qty, True, extra)
            ss = walk(sb["bids"], qty, False, extra)
            lc = walk(lb["bids"], qty, False, extra)
            sc = walk(sb["asks"], qty, True, extra)
            worst = qty * (
                (la + lc) * fee_l
                + (ss + sc) * fee_s
                + (la - lc)
                + (sc - ss)
                + price * stress
            )
            if worst <= budget + 1e-6:
                break
            notional *= budget / worst * (1 - 1e-9)
        return dict(
            qty=qty,
            price=price,
            size=qty * price,
            leverage=leverage,
            budget=budget,
            entry_long=la,
            entry_short=ss,
            entry_fee=qty * (la * fee_l + ss * fee_s),
            exit_fee=qty * (lc * fee_l + sc * fee_s),
            execution_drag=qty * ((la - lc) + (sc - ss)),
            stress_loss=qty * price * stress,
            live_spread=math.log(mid[sv] / mid[lv]),
            audit_ids=[lb.get("audit_id"), sb.get("audit_id")],
        )

    def conservative_raw(self, c, at, required=True):
        """Long pays the higher of current/24h realized, short earns the lower."""
        raw = {}
        for v, side, iv, current in (
            (c["long"], "long", c["interval_long"], c["raw_long"]),
            (c["short"], "short", c["interval_short"], c["raw_short"]),
        ):
            try:
                realized = realized_raw(
                    self.funding_window(v, c["asset"], at, PERSIST_DAYS), iv, at
                )
            except Exception:
                realized = None
            if realized is None:
                if required:
                    raise ValueError(v + ": 24 saat gerçekleşmiş funding geçmişi eksik")
                realized = current
            raw[side] = (
                max(current, realized) if side == "long" else min(current, realized)
            )
        return raw

    def assess(self, c):
        out = (self.assess_convergence(c) if c.get("strategy") == "convergence"
               else self.assess_funding(c))
        gate = getattr(self, "v2_gate", None)
        if gate is not None:
            # V2 (NB_V2=1): the independent V2 gate must pass too (v2/gates.py).
            try:
                extra = gate(c, out)
            except Exception as ex:
                extra = ["V2 GATE_ERROR: %s" % str(ex)[:200]]
            if extra:
                out["reasons"] = list(dict.fromkeys(list(out.get("reasons") or []) + extra))
                out["eligible"] = False
        return out

    def realized_carry(self, c, at):
        """This direction's realized funding per $1 notional for each of the last 7
        days (index 0 = the last 24h). A leg whose payments do not cover the week stops
        the check: persistence is never assumed."""
        start = at - PERSIST_DAYS * 86400
        rows = {}
        for v, iv in (
            (c["long"], c["interval_long"]),
            (c["short"], c["interval_short"]),
        ):
            r = self.funding_window(v, c["asset"], at, PERSIST_DAYS)
            short = payment_shortfall(r, start, at, iv)
            if short:
                raise ValueError(
                    "%s: 7 günlük gerçekleşmiş funding geçmişi eksik · %d/%d ödeme"
                    % ((v,) + short)
                )
            rows[v] = r
        return daily_carry(rows[c["long"]], rows[c["short"]], at, PERSIST_DAYS)

    def long_context(self, c, at, stats):
        """The longest window (up to 30 days) as context, never a rejection: notes, and a
        confidence that halves for each contradiction with the short-term signal."""
        cfg = self.cfg
        notes, confidence = [], 1.0
        days = stats["history_days"]
        out = dict(price_days=days, corr_long=stats["corr30"])
        if days > PERSIST_DAYS:
            if stats["corr30"] < cfg["wide_min_corr"]:
                confidence *= CONTEXT_CUT
                notes.append(
                    "%dg getiri korelasyonu %.3f < %.2f; büyüklük yarıya indi"
                    % (days, stats["corr30"], cfg["wide_min_corr"])
                )
        else:
            notes.append("Uzun dönem fiyat geçmişi yok (%d gün)" % days)
        start = at - CONTEXT_DAYS * 86400
        try:
            legs, since = {}, start
            for v, iv in (
                (c["long"], c["interval_long"]),
                (c["short"], c["interval_short"]),
            ):
                legs[v] = self.funding_window(v, c["asset"], at, CONTEXT_DAYS)
                since = max(
                    since,
                    covered_since(
                        legs[v], start, at, max(FUNDING_GAP, (iv or 0) + 900)
                    ),
                )
            fdays = int((at - since) // 86400)
            out["funding_days"] = fdays
            # The covered span must also hold the payments each schedule implies.
            short = [
                payment_shortfall(legs[v], at - fdays * 86400, at, iv)
                for v, iv in (
                    (c["long"], c["interval_long"]),
                    (c["short"], c["interval_short"]),
                )
            ]
            if fdays > PERSIST_DAYS and any(short):
                have, expected = next(x for x in short if x)
                notes.append(
                    "Uzun dönem funding geçmişi eksik (%dg, %d/%d ödeme)"
                    % (fdays, have, expected)
                )
            elif fdays > PERSIST_DAYS:
                total = sum(daily_carry(legs[c["long"]], legs[c["short"]], at, fdays))
                out["carry"] = total
                if total <= 0:
                    confidence *= CONTEXT_CUT
                    notes.append(
                        "%dg gerçekleşen funding bu yönün tersine; büyüklük yarıya indi"
                        % fdays
                    )
            else:
                notes.append("Uzun dönem funding geçmişi yok (%d gün)" % fdays)
        except Exception:
            notes.append("Uzun dönem funding geçmişi okunamadı")
        out.update(confidence=confidence, notes=notes)
        return out

    def assess_funding(self, c):
        """Carry on a pair whose advantage shows today and held over the last 3 and 7
        days, with prices that moved together over the last 7 days. The longest window
        (up to 30 days) is context: a contradiction cuts the size, it never rejects."""
        cfg = self.cfg
        a, lv, sv = c["asset"], c["long"], c["short"]
        out = dict(c, reasons=list(self.blocked(c)), eligible=False, net=None)
        try:
            at = now()
            left, right = self.price_history(lv, a), self.price_history(sv, a)
            stats = pair_stats(
                left,
                right,
                at,
                cfg["wide_horizon"],
                cfg["wide_min_history_days"],
            )
            gap_history = convergence_stats(left, right, at, cfg)
            out["stats"] = stats
            rwa_note = self.rwa_history_gap(c, left, right, at)
            if rwa_note:
                out["reasons"].append(rwa_note)
            # 1 day: each leg at the worse of its current quote and its last 24h payments.
            raw = self.conservative_raw(c, at)
            # 3 and 7 days: what this direction was really paid, day by day.
            days = self.realized_carry(c, at)
            context = self.long_context(c, at, stats)
            out.update(realized_days=days, context=context)
            q = self.priced(
                c,
                cfg["wide_leverage"],
                stats["stress_fraction"],
                cfg["wide_size"] * context["confidence"],
                stats["vol"],
                cfg["wide_horizon"],
            )
            counts = c["payment_counts"]
            day1 = q["size"] * (raw["short"] * counts[sv] - raw["long"] * counts[lv])
            # The last 3 days' average over the horizon: an advantage that only appeared
            # today is not projected at today's level.
            day3 = q["size"] * sum(days[:3]) / 3 * cfg["wide_horizon"] / 24
            funding = min(day1, day3)
            # Price-to-baseline is signed. Adverse movement is charged in full; favorable
            # capture is credited only at the observed success rate of a qualified tier.
            target_gap = max(gap_history["baseline7"], gap_history["baseline"])
            gross_price_capture = q["size"] * (q["live_spread"] - target_gap)
            price_capture, price_probability = expected_price_capture(
                q["size"],
                q["live_spread"],
                target_gap,
                gap_history["baseline"],
                gap_history["widest"],
                gap_history["tiers"],
            )
            reversion = min(0.0, gross_price_capture)
            # Risk reserve: one 7d standard deviation of the price gap widening.
            risk_reserve = q["size"] * stats["sd"]
            net = joint_net(
                price_capture,
                funding,
                q["entry_fee"],
                q["exit_fee"],
                q["execution_drag"],
                risk_reserve,
            )
            economics = funding_economics(
                funding,
                cfg["wide_horizon"],
                q["entry_fee"],
                q["exit_fee"],
                q["execution_drag"],
                risk_reserve,
                cfg["wide_funding_realization"],
            )
            week, three = sum(days), sum(days[:3])
            out.update(
                q,
                economics=economics,
                conservative_funding=funding,
                funding_day1=day1,
                funding_day3=day3,
                conservative_raw=raw,
                price_capture=price_capture,
                gross_price_capture=gross_price_capture,
                price_capture_probability=price_probability,
                entry_gap=q["live_spread"],
                target_gap=target_gap,
                convergence_history=gap_history,
                reversion_cost=reversion,
                risk_reserve=risk_reserve,
                net=net,
                entry_reason=(
                    "Funding: short %s, long %s; beklenen %s saatlik funding %s "
                    "(1g %s, 3g ort. %s), gerçekleşen 3g %s / 7g %s (%d/7 gün pozitif), "
                    "korelasyon 7g %.3f / %dg %.3f, fark sd %.1f bp, büyüklük $%.0f, net %s%s"
                    % (
                        sv,
                        lv,
                        cfg["wide_horizon"],
                        usd(funding),
                        usd(day1),
                        usd(day3),
                        usd(q["size"] * three),
                        usd(q["size"] * week),
                        sum(x > 0 for x in days),
                        stats["corr"],
                        stats["history_days"],
                        stats["corr30"],
                        stats["sd"] * 10000,
                        q["size"],
                        usd(net),
                        "".join("; " + n for n in context["notes"]),
                    )
                ),
            )
            if stats["corr"] < cfg["wide_min_corr"]:
                out["reasons"].append(
                    "7g getiri korelasyonu sınır altında · %.3f < %.2f"
                    % (stats["corr"], cfg["wide_min_corr"])
                )
            if not 0.8 <= stats["beta"] <= 1.25:
                out["reasons"].append(
                    "Hedge beta uyumsuz · %.2f (0,80–1,25 dışında)" % stats["beta"]
                )
            if abs(stats["z"]) > cfg["wide_max_z"]:
                out["reasons"].append(
                    "Spread z-score sınırı aşıldı · |z| %.1f > %.1f"
                    % (abs(stats["z"]), cfg["wide_max_z"])
                )
            if stats["sd"] > cfg["wide_max_spread_sd_bps"] / 10000:
                out["reasons"].append(
                    "Fiyat farkı istikrarlı değil (7g sd sınır üstünde) · %.1f bp > %.0f bp"
                    % (stats["sd"] * 10000, cfg["wide_max_spread_sd_bps"])
                )
            if day1 <= 0:
                out["reasons"].append(
                    "Gerçekleşmiş funding ile kalıcı avantaj yok · güncel ve son 24 saatin "
                    "kötüsüyle %s" % usd(day1)
                )
            if three <= 0:
                out["reasons"].append(
                    "3 günde gerçekleşen funding bu yönde avantaj göstermiyor · %s"
                    % usd(q["size"] * three)
                )
            if week <= 0:
                out["reasons"].append(
                    "7 günde gerçekleşen funding bu yönde avantaj göstermiyor · %s"
                    % usd(q["size"] * week)
                )
            elif week - max(days) <= 0:
                out["reasons"].append(
                    "Avantaj tek bir güne dayanıyor · 7g %s, en iyi gün hariç %s"
                    % (usd(q["size"] * week), usd(q["size"] * (week - max(days))))
                )
            if net < cfg["wide_min_net"]:
                out["reasons"].append(
                    "Birleşik getiri ücret, kayma ve risk payını karşılamıyor · "
                    "net %s < $%.2f" % (usd(net), cfg["wide_min_net"])
                )
            breakeven_reason = breakeven_refusal(economics, cfg)
            if breakeven_reason:
                out["reasons"].append(breakeven_reason)
            worst = self.worst_loss(q)
            if worst > q["budget"] + 1e-6:
                out["reasons"].append(
                    "İşlem kayıp bütçesi aşılıyor · en kötü $%.2f > $%.2f"
                    % (worst, q["budget"])
                )
        except Exception as ex:
            out["reasons"].append(str(ex))
        out["reasons"] = list(dict.fromkeys(out["reasons"]))
        out["eligible"] = not out["reasons"]
        return out

    def assess_convergence(self, c):
        """Long cheap, short dear when the gap closed regularly over 7 and 30 days and
        today's move sits in the band history proved: from half of the widest past move
        away from the normal gap up to that widest move. The stop sits past the widest
        move; the trade risks more the closer it enters to it (tiers)."""
        cfg = self.cfg
        a, lv, sv = c["asset"], c["long"], c["short"]
        out = dict(c, reasons=list(self.blocked(c)), eligible=False, net=None)
        try:
            at = now()
            left, right = self.price_history(lv, a), self.price_history(sv, a)
            stats = pair_stats(left, right, at, 1, cfg["wide_min_history_days"])
            hist = convergence_stats(left, right, at, cfg)
            out["stats"] = stats
            out["convergence_history"] = hist
            rwa_note = self.rwa_history_gap(c, left, right, at)
            if rwa_note:
                out["reasons"].append(rwa_note)
            if hist["cross7"] < cfg["wide_conv_min_cross_7"] or hist["two_sided7"] < 4:
                out["reasons"].append(
                    "7 günde istikrarlı kesişim yok (%d kesişim, %d çift yönlü gün)"
                    % (hist["cross7"], hist["two_sided7"])
                )
            # The 30-day thresholds scale down when only a shorter window exists.
            days = hist["history_days"]
            if hist["cross30"] < math.ceil(
                cfg["wide_conv_min_cross_30"] * days / 30
            ) or hist["two_sided30"] < math.ceil(15 * days / 30):
                out["reasons"].append(
                    "%d günde istikrarlı kesişim yok (%d kesişim, %d çift yönlü gün)"
                    % (days, hist["cross30"], hist["two_sided30"])
                )
            # A constant basis is fine (it is the target); a drifting one is not.
            if abs(hist["baseline7"] - hist["baseline"]) > max(
                0.0002, hist["sd30"] * 0.5
            ):
                out["reasons"].append(
                    "Normal fiyat farkı kayıyor: 7g ve %dg medyanı uyuşmuyor" % days
                )
            if hist["breaches"] > CONV_MAX_BREACHES:
                out["reasons"].append(
                    "Geçmiş sınır ileri dönemde aşıldı · %d kez (ilk yarının en büyük "
                    "sapması %.1f bp)"
                    % (hist["breaches"], (hist["half_max"] or 0) * 1e4)
                )
            widest, base = hist["widest"], hist["baseline"]
            if widest <= 0:
                raise ValueError("Bu yönde geçmiş açılma yok")
            first = hist["tiers"][0]
            if not first["qualified"]:
                raise ValueError(
                    "Kademe için geçmiş dönüş yetersiz · %d dönüş, %d dönmeyen (en az %d, "
                    "en çok %d)"
                    % (
                        first["returns"],
                        first["missed"],
                        cfg["wide_conv_min_episodes"],
                        CONV_MAX_MISSES,
                    )
                )
            lb, sb = self.book(lv, a), self.book(sv, a)
            live = math.log(mid_of(sb) / mid_of(lb))
            move = live - base
            if move > widest:
                raise ValueError(
                    "Fark geçmiş en büyük açılmanın üstünde · sapma %.1f bp > %.1f bp"
                    % (move * 1e4, widest * 1e4)
                )
            reached = [t for t in hist["tiers"] if move >= t["level"] * widest]
            if not reached:
                raise ValueError(
                    "Fark kademe 1 seviyesinin altında · sapma %.1f bp < %.1f bp (en büyük "
                    "%.1f bp'nin %%%d'i)"
                    % (
                        move * 1e4,
                        first["level"] * widest * 1e4,
                        widest * 1e4,
                        round(first["level"] * 100),
                    )
                )
            # A wider tier counts only when moves to its own width came back in the past.
            taken = [t for t in reached if t["qualified"]]
            expected = max(1, math.ceil(first["avg_hours"]))
            max_hold = min(
                cfg["wide_conv_max_hold_hours"],
                max(2 * expected, math.ceil(first["max_hours"])),
            )
            stop = base + widest * (1 + cfg["wide_conv_stop_pct"] / 100)
            hard = base + widest * (
                1 + max(cfg["wide_conv_hard_stop_pct"], cfg["wide_conv_stop_pct"]) / 100
            )
            # Sized for the hard stop: the loss there (gap widening from here) plus fees
            # and both books' spread fits the entered tiers' share of the loss budget.
            budget = self.risk_budget()
            q = self.priced(
                c,
                cfg["wide_conv_leverage"],
                hard - live,
                cfg["wide_size"],
                stats["vol"],
                max_hold,
                budget=budget * sum(t["risk"] for t in taken),
                books=(lb, sb),
            )
            raw = self.conservative_raw(c, at, required=False)
            # The gap may take until the maximum hold to close, and the funding is paid
            # all that time: a cost is charged over the longest hold the exits allow.
            window = at + max_hold * 3600
            rl = dict(interval=c["interval_long"], next=c["next_long"])
            rs = dict(interval=c["interval_short"], next=c["next_short"])
            funding_max = q["size"] * (
                raw["short"] * payments_within(rs, at, window)
                - raw["long"] * payments_within(rl, at, window)
            )
            funding_expected = q["size"] * (
                raw["short"] * payments_within(rs, at, at + expected * 3600)
                - raw["long"] * payments_within(rl, at, at + expected * 3600)
            )
            # Do not book income for hours after the expected close; reserve costs
            # through the longest allowed hold. Both use actual payment schedules.
            funding = min(funding_expected, funding_max)
            # Target: the pair's normal gap, the less favourable of the 7d and long-window
            # medians. It may be below zero when the short venue is usually the cheaper one.
            target = max(hist["baseline7"], base)
            # Expected capture: the gap narrowing back to its normal level, not beyond.
            capture = (
                q["qty"] * (q["entry_short"] - q["entry_long"]) - q["size"] * target
            )
            # The exit crosses half of today's round-trip book spread.
            exit_drag = q["execution_drag"] / 2
            # Both income and cost from signed funding belong in the same hold-period net.
            funding_cost = min(0.0, funding)
            # The hard-stop loss is already sized into the budget above.
            net = joint_net(
                capture,
                funding,
                q["entry_fee"],
                q["exit_fee"],
                exit_drag,
            )
            gap = math.log(q["entry_short"] / q["entry_long"])
            tiers = [dict(t, filled=t in taken) for t in hist["tiers"]]
            out.update(
                q,
                entry_capture=capture,
                price_capture=capture,
                gross_price_capture=capture,
                exit_drag_proxy=exit_drag,
                conservative_funding=funding,
                funding_expected_hold=funding_expected,
                funding_max_hold=funding_max,
                funding_cost_reserve=funding_cost,
                conservative_raw=raw,
                expected_hours=expected,
                max_hold_hours=max_hold,
                entry_gap=gap,
                target_gap=target,
                baseline=base,
                widest=widest,
                stop_gap=stop,
                hard_stop_gap=hard,
                risk_budget=budget,
                tiers=tiers,
                net=net,
                entry_reason=(
                    "Yakınsama: long %s, short %s; sapma %.1f bp (normal %.1f, geçmiş en "
                    "büyük %.1f), kademe %d/%d, durdurma %.1f / %.1f bp, kesişim 7g %d / "
                    "%dg %d, ortalama dönüş %d saat, net $%.2f"
                    % (
                        lv,
                        sv,
                        move * 1e4,
                        base * 1e4,
                        widest * 1e4,
                        len(taken),
                        len(tiers),
                        stop * 1e4,
                        hard * 1e4,
                        hist["cross7"],
                        hist["history_days"],
                        hist["cross30"],
                        expected,
                        net,
                    )
                ),
            )
            if min(stats["corr"], stats["corr30"]) < cfg["wide_min_corr"]:
                out["reasons"].append("7g / 30g getiri korelasyonu sınır altında")
            if net < cfg["wide_min_net"]:
                out["reasons"].append(
                    "Yakınsama fiyat getirisi + funding 4 emir ücreti ve kayma sonrası "
                    "yetersiz"
                )
            if (
                q["entry_fee"] + q["exit_fee"] + q["execution_drag"] + q["stress_loss"]
                > q["budget"] + 1e-6
            ):
                out["reasons"].append("İşlem kayıp bütçesi aşılıyor")
        except Exception as ex:
            out["reasons"].append(str(ex))
        out["reasons"] = list(dict.fromkeys(out["reasons"]))
        out["eligible"] = not out["reasons"]
        return out

    def entry_rows(self):
        """One fresh read of the market list for the checks right before an entry:
        ({(venue, asset): row}, None), or (None, why) when it cannot be read."""
        try:
            rows = self.with_fees(self.source.market_rows())
        except Exception as ex:
            return None, str(ex)[:120]
        return {
            (r["venue"], r["asset"]): r for r in rows if r.get("kind", "perp") == "perp"
        }, None

    def entry_evidence(self, c, fresh):
        """Re-check both legs right before the fills; [] when the entry may go on.

        The market must still be listed as ranked (same schedule, contract and order
        rules, a fee no higher), its row fresh, its own evidence still valid (expired
        or contradicted evidence blocks), and its book fresh, uncrossed and deep
        enough inside the order's price limit for the planned quantity."""
        at = now()
        a = c["asset"]
        why = []
        for v, side in ((c["long"], "long"), (c["short"], "short")):
            r = fresh.get((v, a))
            if r is None:
                why.append("%s: girişte piyasa listede yok" % v)
                continue
            ranked = self.rows.get((v, a)) or {}
            if any(
                r.get(k) != ranked.get(k) for k in ("symbol", "contract_size")
            ) or lot_of(r) != lot_of(ranked):
                why.append("%s: girişte piyasa kimliği / kontrat bilgisi değişti" % v)
            if at - (r.get("received") or 0) > ROW_MAX_AGE:
                why.append("%s: girişte piyasa verisi eski" % v)
            if r.get("interval") != c["interval_" + side]:
                why.append("%s: girişte funding aralığı değişti" % v)
            if r.get("fee") is None:
                why.append("%s: girişte ücret bilinmiyor" % v)
            elif r["fee"] > c["fee_" + side] + 1e-12:
                why.append("%s: girişte ücret yükseldi" % v)
        if why:
            return why
        why = capabilities.pair_blockers(
            self.capabilities, self.registry, c.get("strategy", "funding"), c, fresh, at
        )
        if why:
            return ["Girişte kanıt geçersiz: " + w for w in why]
        for v, buy in ((c["long"], True), (c["short"], False)):
            try:
                b = self.book(v, a)
            except Exception as ex:
                why.append("%s: girişte defter okunamadı: %s" % (v, str(ex)[:80]))
                continue
            bids, asks = b.get("bids") or [], b.get("asks") or []
            if not bids or not asks:
                why.append("%s: girişte defter boş" % v)
            elif max(p for p, q in bids) >= min(p for p, q in asks):
                why.append("%s: girişte defter kesişik" % v)
            elif at - (b.get("received") or 0) > ENTRY_BOOK_MAX_AGE:
                why.append("%s: girişte defter eski" % v)
            else:
                planned = c["entry_long"] if buy else c["entry_short"]
                limit = planned * (1 + FILL_TOLERANCE if buy else 1 - FILL_TOLERANCE)
                depth = sum(
                    q
                    for p, q in (asks if buy else bids)
                    if (p <= limit if buy else p >= limit)
                )
                if depth < c["qty"] * (1 - 1e-9):
                    why.append(
                        "%s: girişte defter derinliği yetersiz · %.4g / %.4g"
                        % (v, depth, c["qty"])
                    )
        return why

    def entry_funding_check(self, c, fresh=None):
        """Re-read funding right before the fills (or use the rows just re-read);
        None when the entry still holds."""
        if fresh is None:
            fresh, error = self.entry_rows()
            if fresh is None:
                return "Girişte funding yenilenemedi: " + error
        at = now()
        l, s = fresh.get((c["long"], c["asset"])), fresh.get((c["short"], c["asset"]))
        if not l or not s or l.get("raw_rate") is None or s.get("raw_rate") is None:
            return "Girişte güncel funding oranı yok"
        # A leg known only from the last bulk scan is re-read on its own.
        refresh = getattr(self.source, "current_funding", None)
        legs = []
        for r in (l, s):
            if refresh and at - r.get("funding_received", r["received"]) > (
                ENTRY_FUNDING_MAX_AGE
            ):
                try:
                    r = dict(r, **refresh(r["venue"], c["asset"]))
                except Exception:
                    pass
            legs.append(r)
        l, s = legs
        if any(
            at - r.get("funding_received", r["received"]) > ENTRY_FUNDING_MAX_AGE
            for r in (l, s)
        ):
            return "Girişte funding verisi eski"
        hours = (
            c["expected_hours"]
            if c.get("strategy") == "convergence"
            else self.cfg["wide_horizon"]
        )
        end = at + hours * 3600
        cash = c["size"] * (
            s["raw_rate"] * payments_within(s, at, end)
            - l["raw_rate"] * payments_within(l, at, end)
        )
        if c.get("strategy") == "convergence":
            max_end = at + c.get("max_hold_hours", hours) * 3600
            max_cash = c["size"] * (
                s["raw_rate"] * payments_within(s, at, max_end)
                - l["raw_rate"] * payments_within(l, at, max_end)
            )
            cash = min(cash, max_cash)
            planned = c.get("conservative_funding", c["funding_cost_reserve"])
            net = c["net"] - planned + min(planned, cash)
        else:
            if cash <= 0:
                return "Girişte funding yenilendi: avantaj kalmadı"
            net = (
                c["net"]
                - c["conservative_funding"]
                + min(c["conservative_funding"], cash)
            )
        c["entry_funding_refresh"] = dict(cash=cash, net=net, at=at)
        if net < self.cfg["wide_min_net"]:
            return "Girişte funding yenilendi: net hedefin altına düştü"
        e = c.get("economics")
        if c.get("strategy") != "convergence" and e:
            fresh = funding_economics(
                min(c["conservative_funding"], cash),
                e["horizon_hours"],
                c["entry_fee"],
                c["exit_fee"],
                c["execution_drag"],
                e["risk_reserve"],
                e["realization"],
            )
            c["entry_funding_refresh"]["economics"] = fresh
            why = breakeven_refusal(fresh, self.cfg)
            if why:
                return "Girişte funding yenilendi: " + why
        return None

    def book(self, v, a):
        started = time.monotonic()
        try:
            b = self.source.book(v, a)
        except Exception as ex:
            self.capabilities.observe_book(v, False, now(), ex)
            text = "%s %s: defter okunamadı · %s" % (v, a, ex)
            self.leg_down(v, a, text, min(LEG_BOOK_RETRY, reason_wait(str(ex))))
            raise
        self.rtt[v].append(time.monotonic() - started)
        self.capabilities.observe_book(v, True, now())
        return b

    def latency(self, v):
        """Delay before a leg fills: the configured floor or the venue's measured p90
        round trip, whichever is longer. A real order travels the same network path."""
        seen = sorted(self.rtt[v])
        p90 = seen[int(0.9 * (len(seen) - 1))] if seen else 0.0
        return max(self.latency_ms / 1000, p90)

    def unhedged_cap(self):
        return float(self.cfg.get("wide_max_unhedged_s", WIDE_DEFAULTS["wide_max_unhedged_s"]))

    def leg_latency_reason(self, c):
        """UNSYNCHRONIZED_EXECUTION text when a leg venue's expected order delay exceeds
        wide_max_leg_latency_s, else None. The legs fill one after the other, so that
        delay is how long the first leg stands unhedged."""
        limit = float(self.cfg.get("wide_max_leg_latency_s",
                                   WIDE_DEFAULTS["wide_max_leg_latency_s"]))
        slow = [(v, self.latency(v)) for v in (c.get("long"), c.get("short")) if v]
        worst = max(slow, key=lambda x: x[1]) if slow else None
        if worst and worst[1] > limit:
            return ("%s: %s beklenen emir gecikmesi %.1f sn > %.1f sn (ilk bacak bu süre "
                    "hedgesiz kalır)" % (UNSYNCHRONIZED_EXECUTION, worst[0], worst[1], limit))
        return None

    def quote(self, v, a, qty, buy):
        b = self.book(v, a)
        return walk(b["asks" if buy else "bids"], qty, buy, self.extra_slippage), b

    def price_guard(self, v, a, b, px, other=None, own_ref=None, walk=False, relaxed=False):
        """The shared price-quality layer (v2.fill_guard) for a desk fill: None, or the
        reason this price must not be booked. `other`: the other leg's venue (its fresh
        current mid is the cross-leg reference)."""
        from v2 import fill_guard as fg

        at = now()
        rs = fg.book_reasons(b, fg.xid_of(v), at, relaxed=relaxed)
        if rs:
            return rs[0]
        cross = None
        if other is not None:
            try:
                cross = fg.reference_mid(self.book(other, a), fg.xid_of(other), at)
            except Exception:
                cross = None
        return fg.price_reason(px, book_mid=mid_of(b), cross_ref=cross, own_ref=own_ref,
                               walk=walk, relaxed=relaxed)

    def fill(self, v, a, qty, buy, limit, lots, other=None):
        """An entry order: immediate-or-cancel at `limit` on the venue's book now. A
        partial fill keeps what both legs' order sizes allow (the rest is cancelled);
        returns the quantity, its average price and the book. A fill the shared price
        guard refuses is NOT filled (0, None)."""
        b = self.book(v, a)
        side = b["asks" if buy else "bids"]
        got, px = ioc(side, qty, buy, limit, self.extra_slippage)
        if 0 < got < qty * (1 - 1e-9):
            got = lot_floor(got, px, lots)
            px = ioc(side, got, buy, limit, self.extra_slippage)[1] if got else None
        if got:
            why = self.price_guard(v, a, b, px, other=other,
                                   own_ref=limit / (1 + FILL_TOLERANCE) if buy else
                                   limit / (1 - FILL_TOLERANCE))
            if why:
                self.events("FILL_GUARD", "Dolum reddedildi: " + why, venue=v, asset=a)
                return 0.0, None, b
        return got, px, b

    def unwind(self, p, leg, qty):
        """Close at once the part of a filled leg the other leg could not match: a real
        account would otherwise hold that much open directional exposure. A price the
        shared guard refuses is not booked: FillGuardRefused (the position goes to
        recovery, the excess stays open and visible)."""
        self.sleep(self.latency(leg["venue"]))
        px, b = self.quote(leg["venue"], p["asset"], qty, leg["side"] == "short")
        other = next((x["venue"] for x in p["legs"] if x is not leg and not x.get("closed")),
                     None)
        from v2 import fill_guard as fg
        why = self.price_guard(leg["venue"], p["asset"], b, px, other=other,
                               own_ref=leg["entry"], walk=True,
                               relaxed=fg.relaxed_after(p.get("guard_stuck_since"), now()))
        if why:
            p.setdefault("guard_stuck_since", now())
            self.events("FILL_GUARD", "Bacak boşaltma reddedildi: " + why,
                        position=p["id"], venue=leg["venue"])
            raise FillGuardRefused("unwind refused: " + why)
        pnl = qty * (px - leg["entry"]) * (1 if leg["side"] == "long" else -1)
        fee = qty * px * leg["fee_rate"]
        self.credit(leg["venue"], pnl - fee)
        p["price_pnl"] += pnl
        p["fees"] += fee
        p["slippage"] = p.get("slippage", 0.0) + qty * abs(px - mid_of(b))
        leg["margin"] *= (leg["qty"] - qty) / leg["qty"]
        leg["qty"] -= qty
        p.setdefault("unwound", []).append(
            dict(venue=leg["venue"], qty=qty, price=px, pnl=pnl, fee=fee, at=now())
        )
        self.persist()
        self.events(
            "UNWIND",
            "Eşleşmeyen bacak kısmı hemen kapatıldı",
            position=p["id"],
            venue=leg["venue"],
            qty=qty,
            pnl=pnl,
            fee=fee,
        )

    def open(self, c):
        """Fill both legs; returns why nothing was entered when no leg filled, else None
        (a filled leg is a trade, even when it has to be recovered)."""
        why = self.leg_latency_reason(c)
        if why:
            # Fail-closed before any fill: nothing was ordered, so this is not a trade.
            self.reject(c, [why], now())
            self.events("ENTRY_SKIP", why, asset=c["asset"],
                        strategy=c.get("strategy", "funding"))
            return why
        p = dict(
            id="w" + uuid.uuid4().hex,
            asset=c["asset"],
            opened=now(),
            legs=[],
            funding=0.0,
            estimated_funding=0.0,
            fees=0.0,
            unrealized=0.0,
            price_pnl=0.0,
            status="OPENING",
            decision={k: v for k, v in c.items() if k != "stats"},
            close_reason=None,
            strategy=c.get("strategy", "funding"),
            entry_reason=c.get("entry_reason"),
            entry_economics=entry_economics(c, self.cfg["wide_horizon"]),
        )
        self.positions.append(p)
        self.persist()
        lots = [c.get("lot_long"), c.get("lot_short")]
        try:
            # Legs fill one after the other, each after its venue's latency, as
            # immediate-or-cancel orders at the planned price plus the tolerance. A
            # partial first leg sizes the second; a partial second leg leaves part of
            # the first unmatched, which is closed at once.
            qty = c["qty"]
            for venue, side in ((c["long"], "long"), (c["short"], "short")):
                buy = side == "long"
                self.sleep(self.latency(venue))
                if p["legs"]:
                    alone = now() - p["legs"][0]["entered"]
                    if alone > self.unhedged_cap():
                        # Fail-closed on the REAL clock: the decision's prices are this
                        # old; the filled leg is closed by recovery, nothing more is sent.
                        raise ValueError(
                            "%s: ilk bacak %.1f sn hedgesiz kaldı > %.1f sn; ikinci bacak "
                            "gönderilmedi" % (HEDGE_TIMEOUT, alone, self.unhedged_cap()))
                planned = c["entry_long"] if buy else c["entry_short"]
                limit = planned * (1 + FILL_TOLERANCE if buy else 1 - FILL_TOLERANCE)
                got, px, b = self.fill(venue, c["asset"], qty, buy, limit, lots,
                                       other=c["short"] if buy else c["long"])
                if not got:
                    raise ValueError(
                        "Dolum olmadı: defter %0,1 fiyat sınırı içinde emir boyutunu "
                        "karşılamadı"
                    )
                if got < qty * (1 - 1e-9):
                    self.events(
                        "FILL_PARTIAL",
                        "Kısmi dolum",
                        position=p["id"],
                        venue=venue,
                        asked=qty,
                        filled=got,
                    )
                fee_rate = c["fee_long"] if buy else c["fee_short"]
                fee = got * px * fee_rate
                slip = got * abs(px - mid_of(b))
                p["slippage"] = p.get("slippage", 0.0) + slip
                margin = got * px / c["leverage"]
                if margin + fee > self.headroom(venue):
                    raise ValueError("Dolum öncesi marjin rezervi yetersiz")
                interval = c["interval_long"] if buy else c["interval_short"]
                nxt = c["next_long"] if buy else c["next_short"]
                entered = now()
                leg = dict(
                    venue=venue,
                    side=side,
                    qty=got,
                    entry=px,
                    entered=entered,
                    fee_rate=fee_rate,
                    entry_fee=fee,
                    margin=margin,
                    interval=interval,
                    first_payment=next_payment(
                        dict(interval=interval, next=nxt), entered
                    ),
                    closed=False,
                    price_pnl=0.0,
                    entry_slippage=slip,
                    audit_id=b.get("audit_id"),
                )
                p["legs"].append(leg)
                p["fees"] += fee
                self.credit(venue, -fee)
                self.persist()
                self.events("FILL", "Sanal bacak doldu", position=p["id"], leg=leg)
                if len(p["legs"]) == 2 and got < qty * (1 - 1e-9):
                    self.unwind(p, p["legs"][0], qty - got)
                qty = got
            ratio = qty / c["qty"]
            if ratio < 1 - 1e-9:
                d = p["decision"]
                d["planned_qty"] = c["qty"]
                for k in SIZED_FIELDS:
                    if isinstance(d.get(k), (int, float)):
                        d[k] *= ratio
            p["fill_ratio"] = ratio
            # Hedge exposure: how long the first leg stood alone before the second filled
            # (reported per trade; the pre-entry latency gate bounds its expectation).
            p["hedge_gap_s"] = p["legs"][1]["entered"] - p["legs"][0]["entered"]
            if p["hedge_gap_s"] > self.unhedged_cap():
                # The second leg's own fill ran past the cap: it IS the hedge, so it is
                # kept, but the exposure is flagged and reported.
                p["hedge_gap_breach"] = True
                self.events("HEDGE_GAP_BREACH",
                            "İkinci bacak %.1f sn sonra doldu (sınır %.1f sn)"
                            % (p["hedge_gap_s"], self.unhedged_cap()), position=p["id"])
            p["status"] = "OPEN"
            self.persist()
            self.events(
                "OPEN",
                "En iyi çoklu borsa fırsatı paper olarak açıldı",
                position=p["id"],
                strategy=p["strategy"],
                asset=c["asset"],
                long=c["long"],
                short=c["short"],
                net=c["net"],
            )
        except Exception as ex:
            if not p["legs"]:
                # Nothing was filled: an entry that did not happen is not a trade.
                why = "Giriş yapılmadı: " + str(ex)
                self.positions.remove(p)
                self.reject(c, [why], now())
                self.persist()
                self.events("ENTRY_SKIP", why, asset=c["asset"], strategy=p["strategy"])
                return why
            p["status"] = "RECOVERY"
            p["close_reason"] = "Bacak kurtarma: " + str(ex)
            self.persist()
            self.events("RECOVERY", p["close_reason"], position=p["id"])
            self.close(p, p["close_reason"])

    def add_tiers(self, p):
        """A convergence position whose gap widened to its next tier (still inside the
        widest past move) takes that tier's share of the loss budget, sized for the
        same hard stop, on today's books. Nothing is added while any position is not
        plainly open or the day's loss limit is used up; a failed add is not retried
        the same round and never leaves the legs unequal."""
        d = p["decision"]
        tiers = d.get("tiers")
        if (
            not tiers
            or p.get("strategy") != "convergence"
            or not self.cfg["wide_conv_enabled"]
            or any(x["status"] != "OPEN" for x in self.positions)
            or self.daily_pnl() <= -self.cfg["wide_daily_loss"]
            or p.get("live_gap") is None
            or now() < p.get("tier_retry_at", 0)
        ):
            return
        move = p["live_gap"] - d["baseline"]
        due = [
            t
            for t in tiers
            if t["qualified"] and not t["filled"] and move >= t["level"] * d["widest"]
        ]
        if not due or move > d["widest"]:
            return
        try:
            lb, sb = self.book(d["long"], p["asset"]), self.book(d["short"], p["asset"])
            live = math.log(mid_of(sb) / mid_of(lb))
            q = self.priced(
                d,
                d["leverage"],
                d["hard_stop_gap"] - live,
                self.cfg["wide_size"] - d["size"],
                hold=d["max_hold_hours"],
                budget=d["risk_budget"] * sum(t["risk"] for t in due),
                books=(lb, sb),
            )
            capture = (
                q["qty"] * (q["entry_short"] - q["entry_long"])
                - q["size"] * d["target_gap"]
            )
            net = capture - q["execution_drag"] / 2 - q["entry_fee"] - q["exit_fee"]
            if net <= 0:
                raise ValueError("ek kademe ücret ve kayma sonrası kazanç getirmiyor")
            got = self.add_fill(p, q)
            if not got:
                raise ValueError(
                    "iki bacakta eşleşen dolum olmadı (defter ya da borsa teminatı)"
                )
        except Exception as ex:
            # Waits like a rejected pair, so an add that keeps failing does not pay the
            # spread every round.
            p["tier_retry_at"] = now() + REJECT_COOLDOWN
            note = "Kademe eklenmedi: " + str(ex)[:160]
            if p.get("tier_note") != note:
                p["tier_note"] = note
                self.events("TIER_SKIP", note, position=p["id"], asset=p["asset"])
            self.persist()
            return
        ratio = got / q["qty"]
        for k in (
            "qty",
            "size",
            "entry_fee",
            "exit_fee",
            "execution_drag",
            "stress_loss",
        ):
            d[k] += q[k] * ratio
        d["net"] += net * ratio
        for t in due:
            t["filled"] = True
        p.pop("tier_note", None)
        self.persist()
        self.events(
            "TIER_ADD",
            "Fark açıldı: yakınsama kademesi eklendi",
            position=p["id"],
            asset=p["asset"],
            tiers=[t["level"] for t in due],
            qty=got,
            gap=live,
        )

    def add_fill(self, p, q):
        """Both legs of an add, as at entry: IOC at the planned price plus the tolerance,
        long first; a short leg that fills less unwinds the long excess at once. Each
        fill joins its leg at the average price; the leg keeps when each part came in,
        so funding is settled on what was held at every payment. Returns the matched
        quantity."""
        d = p["decision"]
        legs = {leg["side"]: leg for leg in p["legs"] if not leg["closed"]}
        lots = [d.get("lot_long"), d.get("lot_short")]
        qty, matched = q["qty"], 0.0
        for side, planned in (("long", q["entry_long"]), ("short", q["entry_short"])):
            leg, buy = legs[side], side == "long"
            self.sleep(self.latency(leg["venue"]))
            limit = planned * (1 + FILL_TOLERANCE if buy else 1 - FILL_TOLERANCE)
            got, px, b = self.fill(leg["venue"], p["asset"], qty, buy, limit, lots,
                                   other=legs["short" if buy else "long"]["venue"])
            fee = got * px * leg["fee_rate"] if got else 0.0
            margin = got * px / q["leverage"] if got else 0.0
            if not got or margin + fee > self.headroom(leg["venue"]):
                got = 0.0
            else:
                slip = got * abs(px - mid_of(b))
                total = leg["qty"] + got
                leg["entry"] = (leg["entry"] * leg["qty"] + px * got) / total
                leg["qty"] = total
                leg["entry_fee"] += fee
                leg["margin"] += margin
                leg["entry_slippage"] = leg.get("entry_slippage", 0.0) + slip
                leg.setdefault("adds", []).append(
                    dict(
                        qty=got, price=px, fee=fee, at=now(), audit_id=b.get("audit_id")
                    )
                )
                p["fees"] += fee
                p["slippage"] = p.get("slippage", 0.0) + slip
                self.credit(leg["venue"], -fee)
                self.persist()
            if side == "long":
                if not got:
                    return 0.0
                qty = got
            else:
                matched = got
                if got < qty * (1 - 1e-9):
                    try:
                        self.unwind(p, legs["long"], qty - got)
                    except FillGuardRefused as ex:
                        # legs are unequal now: never hide it, hand it to recovery
                        p["status"] = "RECOVERY"
                        p["close_reason"] = "Bacak kurtarma: " + str(ex)
                        self.persist()
        return matched

    @staticmethod
    def held_at(p, leg, t):
        """The leg's quantity at time t: later additions taken off, later partial
        closes and unwinds added back."""
        q = leg["qty"]
        q -= sum(x["qty"] for x in leg.get("adds", []) if x["at"] >= t)
        q += sum(x["qty"] for x in leg.get("partial_exits", []) if x["at"] >= t)
        q += sum(
            x["qty"]
            for x in p.get("unwound", [])
            if x["venue"] == leg["venue"] and x["at"] >= t
        )
        return max(0.0, q)

    # --- monitoring ------------------------------------------------------------
    def settle(self, p):
        pending = []
        for leg in p["legs"]:
            v, a = leg["venue"], p["asset"]
            end = min(now(), leg.get("exited", now()))
            try:
                rows = self.funding_rows(v, a, leg["entered"])
            except Exception as ex:
                pending.append(v + ": funding geçmişi alınamadı (" + str(ex)[:80] + ")")
                # The schedule is still recorded: each payment due is UNKNOWN, with its
                # possible cost, until the history can be read.
                rows = None
            seen = set()
            for r in rows or []:
                if not leg["entered"] < r["ts"] <= end:
                    continue
                t = int(round(r["ts"] / 60)) * 60
                seen.add(t)
                key = p["id"] + ":" + v + ":" + str(t)
                with self.store.lock:
                    exists = self.store.db.execute(
                        "select body from payments where key=?", (key,)
                    ).fetchone()
                late = bool(exists) and json.loads(exists[0]).get("unverified", False)
                if exists and not late:
                    continue
                estimated = False
                if r.get("value") is not None:
                    unit, price = r["value"], None
                else:
                    observed = self.store.before(v, a, r["ts"])
                    if observed:
                        price = observed[1]
                    elif now() - r["ts"] >= 3600:
                        # Reproducible estimate: the recorded entry fill, flagged in the record.
                        price, estimated = leg["entry"], True
                    else:
                        pending.append(key)
                        continue
                    unit = price * r["rate"]
                cash = (
                    self.held_at(p, leg, r["ts"])
                    * unit
                    * (-1 if leg["side"] == "long" else 1)
                )
                body = dict(
                    position=p["id"],
                    venue=v,
                    asset=a,
                    rate=r["rate"],
                    cash=cash,
                    price=price,
                    valuation_estimated=estimated,
                    status=SETTLED_ESTIMATED_PRICE if estimated else SETTLED,
                    audit_id=r.get("audit_id"),
                )
                with self.store.lock:
                    self.credit(v, cash)
                    p["funding"] += cash
                    if estimated:
                        p["estimated_funding"] += cash
                    if late:
                        for name in ("funding_unverified", "funding_unknown"):
                            if name in p:
                                p[name] = [
                                    x
                                    for x in p[name]
                                    if (x["venue"], x["payment_time"]) != (v, t)
                                ]
                    self.store.db.execute(
                        "insert or replace into payments values(?,?,?)",
                        (key, r["ts"], json.dumps(body)),
                    )
                    self.ledger.record_payment(key, r["ts"], body, late=late)
                    self.persist()
                self.events(
                    "FUNDING_LATE" if late else "FUNDING",
                    "Funding ödemesi uzlaştırıldı",
                    position=p["id"],
                    venue=v,
                    payment_time=r["ts"],
                    cash=cash,
                )
            # Venue schedule known: a payment never published after the wait is
            # NOT_RECORDED; one due while the history cannot be read is UNKNOWN. Both
            # are kept with their possible cost and no amount, never invented.
            first, iv = leg.get("first_payment"), leg.get("interval")
            if first and iv:
                t = first
                while t <= end:
                    tm = int(round(t / 60)) * 60
                    if tm not in seen and now() - t >= FUNDING_UNVERIFIED_AFTER:
                        self.unsettled(p, leg, rows, tm, known=rows is not None)
                    elif tm not in seen:
                        pending.append(v + ": " + str(tm))
                    t += iv
        p["pending_funding"] = pending

    def unsettled(self, p, leg, rows, tm, known):
        """Record a payment due at `tm` that has no published rate: NOT_RECORDED when
        the history was read and lacks it, UNKNOWN when it could not be read. An
        UNKNOWN one becomes NOT_RECORDED once the history is read; a published rate
        later replaces either (the late path in settle). No cash moves."""
        v, a = leg["venue"], p["asset"]
        key = p["id"] + ":" + v + ":" + str(tm)
        status = NOT_RECORDED if known else UNKNOWN
        with self.store.lock:
            row = self.store.db.execute(
                "select body from payments where key=?", (key,)
            ).fetchone()
            if row is not None:
                old = json.loads(row[0])
                if not (known and payment_status(old) == UNKNOWN):
                    return
                # The history is readable again and still lacks this payment.
                body = dict(old, status=NOT_RECORDED, unverified=True)
                entry = next(
                    (
                        x
                        for x in p.get("funding_unknown", [])
                        if (x["venue"], x["payment_time"]) == (v, tm)
                    ),
                    None,
                )
                p["funding_unknown"] = [
                    x for x in p.get("funding_unknown", []) if x is not entry
                ]
                p.setdefault("funding_unverified", []).append(
                    entry
                    or dict(
                        payment_time=tm,
                        venue=v,
                        recorded=now(),
                        risk=self.unverified_risk(p, leg, rows or [], tm),
                    )
                )
                self.store.db.execute(
                    "update payments set body=? where key=?", (json.dumps(body), key)
                )
                self.ledger.record_payment(key, tm, body, suffix=":not_recorded")
                self.persist()
                kind = "FUNDING_UNVERIFIED"
            else:
                p.setdefault(
                    "funding_unverified" if known else "funding_unknown", []
                ).append(
                    dict(
                        payment_time=tm,
                        venue=v,
                        recorded=now(),
                        risk=self.unverified_risk(p, leg, rows or [], tm),
                    )
                )
                zero = dict(
                    position=p["id"],
                    venue=v,
                    asset=a,
                    rate=None,
                    cash=0.0,
                    unverified=True,
                    status=status,
                )
                self.ledger.record_payment(key, tm, zero)
                self.store.db.execute(
                    "insert into payments values(?,?,?)", (key, tm, json.dumps(zero))
                )
                self.persist()
                kind = "FUNDING_UNVERIFIED" if known else "FUNDING_UNKNOWN"
        self.events(
            kind,
            (
                "Funding oranı yayımlanmadı; ödeme doğrulanmadı (tutar yok)"
                if known
                else "Funding geçmişi okunamadı; ödeme bilinmiyor (tutar yok)"
            ),
            position=p["id"],
            venue=v,
            payment_time=tm,
        )

    def unverified_risk(self, p, leg, rows, t):
        """What an unpublished payment would have cost this leg at its last known rate
        (the latest payment it published, else the rate the entry was decided on); zero
        when it would have been income. The paper books the payment as 0, so on a paying
        leg its net looks better than it was; this is how much better at most."""
        known = [r for r in rows if r["ts"] < t and r.get("rate") is not None]
        if known:
            rate = max(known, key=lambda r: r["ts"])["rate"]
        else:
            d = p.get("decision") or {}
            rate = d.get("raw_long" if leg["side"] == "long" else "raw_short")
            if rate is None:
                rate = (self.rows.get((leg["venue"], p["asset"])) or {}).get("raw_rate")
        if rate is None:
            return 0.0
        seen = self.store.before(leg["venue"], p["asset"], t)
        price = seen[1] if seen else leg["entry"]
        cash = (
            self.held_at(p, leg, t)
            * price
            * rate
            * (-1 if leg["side"] == "long" else 1)
        )
        return min(0.0, cash)

    def mark_position(self, p, books):
        # The shared price guard first: an unrealized PnL marked from a crossed, stale or
        # mis-scaled book would be a fake PAPER profit. A refused mark keeps the last
        # one and says why (never invented).
        from v2 import fill_guard as fg

        open_legs = [leg for leg in p["legs"] if not leg["closed"]]
        for leg in open_legs:
            b = books.get(leg["venue"])
            buy = leg["side"] == "short"
            rlx = fg.relaxed_after(p.get("guard_stuck_since"), now())
            why = (fg.book_reasons(b, fg.xid_of(leg["venue"]), now(), relaxed=rlx)
                   or [None])[0]
            if why is None:
                px = walk(b["asks" if buy else "bids"], leg["qty"], buy, self.extra_slippage)
                cross = next((fg.reference_mid(books.get(o["venue"]), fg.xid_of(o["venue"]),
                                               now()) for o in open_legs if o is not leg),
                             None)
                why = fg.price_reason(px, cross_ref=cross, own_ref=leg["entry"], relaxed=rlx)
            if why:
                p["mark_status"] = "UNRELIABLE: %s %s" % (leg["venue"], why)
                p["mark_refused_at"] = now()
                return
        p["mark_status"] = "OK"
        unrealized = exit_fee = slippage = 0.0
        for leg in p["legs"]:
            if leg["closed"]:
                continue
            b = books[leg["venue"]]
            buy = leg["side"] == "short"
            px = walk(
                b["asks" if buy else "bids"], leg["qty"], buy, self.extra_slippage
            )
            mid = (max(x for x, q in b["bids"]) + min(x for x, q in b["asks"])) / 2
            slippage += leg["qty"] * abs(px - mid)
            leg["price_pnl"] = (
                leg["qty"] * (px - leg["entry"]) * (1 if leg["side"] == "long" else -1)
            )
            leg["exit_estimate"] = px
            unrealized += leg["price_pnl"]
            exit_fee += leg["qty"] * px * leg["fee_rate"]
        p["unrealized"] = unrealized - exit_fee
        p["price_pnl_open"] = unrealized
        # What closing now costs: exit fees plus crossing both books from mid.
        p["exit_cost"] = exit_fee + slippage
        p["net_if_closed"] = p["price_pnl"] + p["funding"] - p["fees"] + p["unrealized"]
        p["exposure"] = self.exposure(p, books)
        p["last_mark"] = now()

    def close(self, p, reason):
        """Close the open legs as far as each venue's book takes them now, keeping the
        hedge. The part of one leg the other cannot match is closed first, then the
        matched part on both legs together; a leg is never closed alone while the
        other could not be. Whatever a book cannot take now stays open (RECOVERY) and
        is retried next round, so a failure never leaves a fresh unhedged position."""
        p["status"] = "CLOSING"
        p["close_reason"] = reason
        self.persist()
        legs = [leg for leg in p["legs"] if not leg["closed"]]
        books, room, errors = {}, {}, []
        for i, leg in enumerate(legs):
            room[i] = 0.0
            try:
                self.sleep(self.latency(leg["venue"]))
                b = self.book(leg["venue"], p["asset"])
                side = b["asks" if leg["side"] == "short" else "bids"]
                books[i] = b
                room[i] = min(leg["qty"], sum(q for _, q in side))
            except Exception as ex:
                errors.append(leg["venue"] + ": " + str(ex)[:120])
        amount = {i: 0.0 for i in range(len(legs))}
        longs = [i for i, leg in enumerate(legs) if leg["side"] == "long"]
        shorts = [i for i, leg in enumerate(legs) if leg["side"] == "short"]
        if longs and shorts:
            lo, sh = longs[0], shorts[0]
            excess = legs[lo]["qty"] - legs[sh]["qty"]
            big = lo if excess > 0 else sh
            first = min(abs(excess), room[big])
            amount[big] += first
            room[big] -= first
            matched = min(legs[lo]["qty"], legs[sh]["qty"], room[lo], room[sh])
            amount[lo] += matched
            amount[sh] += matched
        else:
            for i in range(len(legs)):
                amount[i] = room[i]
        # The shared price guard on EVERY leg first: if one leg's exit price is refused,
        # nothing is closed this round (closing the other leg alone would unhedge). A
        # position stuck for fill_guard.STUCK_RELAX_S gets the relaxed divergence /
        # spread limits (stale / crossed / scale errors are never relaxed).
        from v2 import fill_guard as fg
        relaxed = fg.relaxed_after(p.get("guard_stuck_since"), now())
        for i, leg in enumerate(legs):
            if amount[i] <= 1e-12:
                continue
            b = books[i]
            px = walk(b["asks" if leg["side"] == "short" else "bids"], amount[i],
                      leg["side"] == "short", self.extra_slippage)
            others = [j for j in books if j != i]
            cross = None
            if others:
                from v2 import fill_guard as fg
                cross = fg.reference_mid(books[others[0]], fg.xid_of(legs[others[0]]["venue"]),
                                         now())
            why = (fg.book_reasons(b, fg.xid_of(leg["venue"]), now(), relaxed=relaxed)
                   or [None])[0] or \
                fg.price_reason(px, book_mid=mid_of(b), cross_ref=cross,
                                own_ref=leg["entry"], walk=True, relaxed=relaxed)
            if why:
                errors.append("FILL_GUARD %s: %s" % (leg["venue"], why))
                if p.get("guard_stuck_since") is None:
                    p["guard_stuck_since"] = now()
                amount = {k: 0.0 for k in amount}
                break
        if relaxed and any(v > 1e-12 for v in amount.values()):
            p["closed_under_relaxed_guard"] = True
            self.events("FILL_GUARD", "Takılı pozisyon gevşetilmiş koruma ile kapatılıyor "
                        "(ayrışma / spread sınırı genişletildi)", position=p["id"],
                        stuck_s=now() - p["guard_stuck_since"])
        for i, leg in enumerate(legs):
            qty = amount[i]
            if qty <= 1e-12:
                continue
            b = books[i]
            px = walk(
                b["asks" if leg["side"] == "short" else "bids"],
                qty,
                leg["side"] == "short",
                self.extra_slippage,
            )
            pnl = qty * (px - leg["entry"]) * (1 if leg["side"] == "long" else -1)
            fee = qty * px * leg["fee_rate"]
            self.credit(leg["venue"], pnl - fee)
            p["price_pnl"] += pnl
            p["fees"] += fee
            if "slippage" in p:
                p["slippage"] += qty * abs(px - mid_of(b))
            if qty >= leg["qty"] - 1e-12:
                leg.update(
                    closed=True,
                    exit=px,
                    exited=now(),
                    price_pnl=0.0,
                    exit_audit_id=b.get("audit_id"),
                )
            else:
                leg["margin"] *= (leg["qty"] - qty) / leg["qty"]
                leg["qty"] -= qty
                leg.setdefault("partial_exits", []).append(
                    dict(qty=qty, price=px, pnl=pnl, fee=fee, at=now())
                )
            self.persist()
        if not all(leg["closed"] for leg in p["legs"]):
            p["status"] = "RECOVERY"
            p["exposure"] = self.exposure(
                p, {legs[i]["venue"]: b for i, b in books.items()}
            )
            self.events(
                "RECOVERY",
                "Bacak tam kapatılamadı; defterin aldığı kısım kapatıldı, kalan "
                "sonraki taramada",
                position=p["id"],
                error="; ".join(errors) or "Defter tüm miktarı almadı",
                open=[
                    dict(venue=leg["venue"], side=leg["side"], qty=leg["qty"])
                    for leg in p["legs"]
                    if not leg["closed"]
                ],
            )
            self.persist()
            return
        p["exposure"] = None
        p["unrealized"] = 0.0
        self.settle(p)
        p["status"] = "CLOSED"
        p["closed_at"] = now()
        p["net"] = p["price_pnl"] + p["funding"] - p["fees"]
        p["outcome"] = trade_outcome(p.get("close_reason"), len(p["legs"]))
        self.positions.remove(p)
        self.closed.append(p)
        self.manual_close.discard(p["id"])
        self.persist()
        self.record_close(p)
        self.events("CLOSE", reason, position=p["id"], net=p["net"])

    @staticmethod
    def exposure(p, books):
        """Open directional risk when the legs no longer match: the side and quantity
        one leg holds beyond the other, valued at that leg's book mid; None when they
        match."""
        net = sum(
            leg["qty"] * (1 if leg["side"] == "long" else -1)
            for leg in p["legs"]
            if not leg["closed"]
        )
        if abs(net) <= 1e-12:
            return None
        side = "long" if net > 0 else "short"
        leg = max(
            (l for l in p["legs"] if not l["closed"] and l["side"] == side),
            key=lambda l: l["qty"],
        )
        b = books.get(leg["venue"])
        price = mid_of(b) if b else leg["entry"]
        return dict(venue=leg["venue"], side=side, qty=abs(net), usd=abs(net) * price)

    def exit_reason(self, p, books):
        cfg, d = self.cfg, p["decision"]
        if p["id"] in self.manual_close:
            return "Kullanıcı paper kapatma talebi"
        if p["status"] in ("RECOVERY", "CLOSING", "OPENING") or any(
            l["closed"] for l in p["legs"]
        ):
            return p.get("close_reason") or "Bacak kurtarma"
        if p["net_if_closed"] <= -cfg["wide_risk"]:
            return "Pozisyon kayıp limiti"
        if self.daily_pnl() <= -cfg["wide_daily_loss"]:
            return "Günlük kayıp limiti"
        if p["price_pnl_open"] + d["execution_drag"] < -d["stress_loss"]:
            return "Spread stres bütçesi aşıldı"
        # Each venue holds its own collateral: one leg's loss is not covered by the other.
        for leg in p["legs"]:
            if (
                not leg["closed"]
                and -leg.get("price_pnl", 0) >= LEG_SAFETY * leg["margin"]
            ):
                return "Bacak marjin riski: " + leg["venue"]
        # A venue's account is liquidated on its own equity, whatever the other venue holds.
        if self.per_venue():
            for leg in p["legs"]:
                b = self.balance(leg["venue"])
                if not leg["closed"] and b["equity"] <= LEG_SAFETY * b["margin"]:
                    return "Borsa teminatı riski: " + leg["venue"]
        held = now() - p["opened"]
        if p.get("strategy") == "convergence":
            mid = {
                v: (max(x for x, q in b["bids"]) + min(x for x, q in b["asks"])) / 2
                for v, b in books.items()
            }
            gap = math.log(mid[d["short"]] / mid[d["long"]])
            p["live_gap"] = gap
            # The widest move history knows is the line: past it the relationship the
            # trade relies on is not holding. Positions are sized for the hard stop.
            if d.get("stop_gap") is not None:
                if gap >= d["hard_stop_gap"]:
                    return "Fark geçmiş en büyük açılmayı sert sınırın ötesinde aştı; zarar kesildi"
                if gap >= d["stop_gap"]:
                    p["stop_since"] = p.get("stop_since") or now()
                    if now() - p["stop_since"] >= cfg["wide_conv_stop_minutes"] * 60:
                        return "Fark geçmiş en büyük açılmanın ötesinde kaldı; zarar kesildi"
                else:
                    p["stop_since"] = None
            # Earlier positions targeted max(mean, 0); the baseline target may be negative.
            zone = d.get("target_gap", 0.0) + cfg["wide_conv_exit_bps"] / 10000
            # No need to wait for an exact cross: in the mean/cross zone the
            # after-close net decides.
            if gap <= zone and p["net_if_closed"] >= cfg["wide_min_net"]:
                return "Fark ortalama/kesişim bölgesine geldi; kapanış sonrası net hedef sağlandı"
            if gap <= d.get("target_gap", 0.0) and p["net_if_closed"] > 0:
                return "Fiyat farkı normal seviyesine döndü"
            # The entry estimate keeps a risk reserve below the full move back to normal;
            # it is not a profit target, so the position waits for the gap itself.
            if held > d["max_hold_hours"] * 3600:
                return "Yakınsama azami bekleme süresi"
            return None
        if held > cfg["wide_max_hold_hours"] * 3600:
            return "Azami tutma süresi"
        # The carry is the thesis: a price move alone (the hedge's noise) never closes the
        # position; it is held while the funding advantage lasts.
        try:
            stats = pair_stats(
                self.price_history(d["long"], p["asset"]),
                self.price_history(d["short"], p["asset"]),
                now(),
                cfg["wide_horizon"],
                cfg["wide_min_history_days"],
            )
        except Exception:
            stats = None
        if stats:
            p["live_stats"] = {k: stats[k] for k in ("corr", "corr30", "z", "sd")}
            # The hedge is judged on the last 7 days, as at entry; the long window
            # is context and never closes a position.
            if (
                stats["corr"] < cfg["wide_min_corr"]
                or abs(stats["z"]) > cfg["wide_max_z"] + 1
            ):
                return "Fiyat uyumu bozuldu"
        l, s = self.rows.get((d["long"], p["asset"])), self.rows.get(
            (d["short"], p["asset"])
        )
        if l and s and l.get("raw_rate") is not None and s.get("raw_rate") is not None:
            end = now() + cfg["wide_horizon"] * 3600
            ahead = s["raw_rate"] * payments_within(s, now(), end) - l[
                "raw_rate"
            ] * payments_within(l, now(), end)
            p["remaining_funding_fraction"] = ahead
            # Leaving costs the exit fees and spread now. A reversal that costs less than
            # that over the horizon is cheaper to hold through; the loss limits above
            # still close the position whenever they are hit.
            flipped = ahead < 0 and -ahead * d["size"] > p.get("exit_cost", 0.0)
            weak = flipped or (
                p["net_if_closed"] >= cfg["wide_min_net"]
                and ahead * d["size"] < cfg["wide_min_net"]
            )
            # A single quote does not trigger an exit: the weakness must persist.
            if not weak:
                p["weak_since"] = None
            else:
                p["weak_since"] = p.get("weak_since") or now()
                if now() - p["weak_since"] >= cfg["wide_weak_minutes"] * 60:
                    return (
                        "Funding avantajı tersine döndü"
                        if flipped
                        else "Funding zayıfladı; kâr alındı"
                    )
        return None

    def report(self):
        """Paper results per strategy; unverified and estimated funding kept apart.

        net is every settled trade's cash. wins count only trades whose two legs both
        filled: a leg recovery is reported apart (leg_recovery), never as a win. The
        components are kept apart: price PnL (slippage included; slippage is also
        shown alone), SETTLED funding, funding valued on an estimated price, fees."""
        out = {}
        # Every trade of the period, not only the last 500 kept in full.
        trades = self.period_trades()
        for key in ("funding", "convergence"):
            done = [p for p in trades if p["strategy"] == key]
            settled = [p for p in done if not p["pending"]]
            outcomes = {}
            for p in settled:
                o = outcomes.setdefault(outcome_of(p), dict(trades=0, net=0.0))
                o["trades"] += 1
                o["net"] += p["net"]
            recovery = outcomes.get(OUTCOME_LEG_RECOVERY, dict(trades=0, net=0.0))
            slips = [p["slippage"] for p in settled if p.get("slippage") is not None]
            out[key] = dict(
                open=sum(p.get("strategy", "funding") == key for p in self.positions),
                trades=len(done),
                settled=len(settled),
                wins=sum(is_win(p) for p in settled),
                net=sum(p["net"] for p in settled),
                price_pnl=sum(p["price_pnl"] for p in settled),
                funding=sum(p["funding"] for p in settled),
                settled_funding=sum(
                    p["funding"] - p["estimated_funding"] for p in settled
                ),
                estimated_funding=sum(p["estimated_funding"] for p in settled),
                fees=sum(p["fees"] for p in settled),
                slippage=sum(slips) if slips else None,
                unverified_payments=sum(p["unverified"] for p in done),
                pending=len(done) - len(settled),
                outcomes=outcomes,
                leg_recovery=recovery,
                two_leg_net=sum(p["net"] for p in settled) - recovery["net"],
            )
        return out

    def cycle(self, entries=True):
        self.error = None
        diag = self.diag
        diag.start(
            now(),
            dict(
                enabled=bool(self.cfg["wide_enabled"]),
                funding=bool(self.cfg["wide_funding_enabled"]),
                convergence=bool(self.cfg["wide_conv_enabled"]),
                entries=bool(entries),
            ),
        )
        try:
            try:
                rows = self.with_fees(self.source.market_rows())
            except Exception as ex:
                # Open positions are still marked and closed from the books.
                rows = None
                self.error = "Piyasa listesi alınamadı: " + str(ex)
            if rows is not None:
                self.rows = {
                    (r["venue"], r["asset"]): r
                    for r in rows
                    if r.get("kind", "perp") == "perp"
                }
            open_keys = {
                (l["venue"], p["asset"]) for p in self.positions for l in p["legs"]
            }
            for key in open_keys:
                r = self.rows.get(key)
                if r:
                    self.store.mark(key[0], key[1], r["received"], r["mark"])
            for p in list(self.positions):
                try:
                    self.settle(p)
                    books = {
                        l["venue"]: self.book(l["venue"], p["asset"])
                        for l in p["legs"]
                        if not l["closed"]
                    }
                    self.mark_position(p, books)
                    reason = self.exit_reason(p, books)
                    if reason:
                        self.close(p, reason)
                    else:
                        p["status"] = "OPEN"
                        if entries and self.cfg["wide_enabled"]:
                            self.add_tiers(p)
                except Exception as ex:
                    if p["status"] == "OPEN":
                        p["status"] = "DATA_WAIT"
                    self.events(
                        "DATA_WAIT",
                        "Açık pozisyon riski güncellenemedi",
                        position=p["id"],
                        error=str(ex),
                    )
            for p in self.closed[-50:]:
                # Late-published rates replace unverified zero hours for a week after close.
                if p.get("pending_funding") or (
                    (p.get("funding_unverified") or p.get("funding_unknown"))
                    and now() - p.get("closed_at", now()) < LATE_FUNDING_WINDOW
                ):
                    self.settle(p)
                    p["net"] = p["price_pnl"] + p["funding"] - p["fees"]
                    self.record_close(p)
            at = now()
            # Per-venue mode trades only where an account (and its collateral) exists.
            ranked_rows = (
                [r for r in rows if r["venue"] in self.wallet["venues"]]
                if rows is not None and self.per_venue()
                else rows
            )
            # A workspace venue switched off takes no new entries.
            off = set((self.workspace() or {}).get("disabled", []))
            if off and ranked_rows is not None:
                ranked_rows = [r for r in ranked_rows if r["venue"] not in off]
            self.candidates = (
                rank(ranked_rows, self.cfg, at)
                if rows is not None and self.cfg["wide_funding_enabled"]
                else []
            )
            self.conv_candidates = (
                rank_spreads(ranked_rows, at, self.cfg)
                if rows is not None and self.cfg["wide_conv_enabled"]
                else []
            )
            # RFQ pairs stay in ranking. EngineSource routes them to Extended's
            # dedicated real-book stream; a missing/stale stream fails the deep check.
            self.rfq_review = []
            if rows is not None:
                self.update_registry(rows, at)
            # A pair whose leg lacks a verified capability, or whose market lacks its
            # own evidence, stays visible as research and is never deep-checked or
            # executed.
            stored = getattr(self.source, "stored_funding", None)
            for key, ranked in (
                ("funding", self.candidates),
                ("convergence", self.conv_candidates),
            ):
                rwa = self.rwa_assets()
                for i, c in enumerate(ranked):
                    # The legs about to be deep-checked get their own schedule check.
                    if stored and i < 4 * self.cfg["wide_deep_top"]:
                        for v, iv in (
                            (c["long"], c.get("interval_long")),
                            (c["short"], c.get("interval_short")),
                        ):
                            if iv and self.capabilities.due(v, c["asset"], at):
                                self.capabilities.check_market(
                                    v,
                                    c["asset"],
                                    iv,
                                    stored,
                                    at,
                                    at - PERSIST_DAYS * 86400,
                                )
                    why = capabilities.pair_blockers(
                        self.capabilities, self.registry, key, c, self.rows, at
                    )
                    if self.cfg.get("wide_txflow_paper") and "TxFlow" in (
                        c["long"],
                        c["short"],
                    ):
                        why = txflow_waived(why)
                    if c["asset"] in rwa or c["asset"].split("_")[0] in rwa:
                        note = self.rwa_identity(c)
                        if note is None:
                            # Prices agree now; the deep check re-tests 7 days of closes.
                            c["rwa_price_verified"] = True
                        else:
                            why = list(why) + [
                                "Kimlik doğrulanmadı: %s bir borsada RWA/hisse olarak "
                                "listeleniyor; borsalar arası sözleşme eşleşmesi "
                                "doğrulanmadı (%s)" % (c["asset"], note)]
                    if why:
                        c["research"] = why
            diag.set("funding_candidates", len(self.candidates))
            diag.set("price_gap_candidates", len(self.conv_candidates))
            joint_scores = {}
            for ranked in (self.candidates, self.conv_candidates):
                for c in ranked:
                    key = (c["asset"], c["long"], c["short"])
                    joint_scores[key] = max(
                        c.get("screen_score", c["score"]),
                        joint_scores.get(key, float("-inf")),
                    )
                    if c.get("research") and c.get("score", 0) > 0:
                        diag.add("evidence_blocked")
                        diag.note(c, at, "research", c["research"], "evidence")
            diag.set("combined_candidates", len(joint_scores))
            diag.set(
                "economic_candidates",
                sum(score > 0 for score in joint_scores.values()),
            )
            self.price_research(at)
            self.assessed = []
            if (
                entries
                and rows is not None
                and self.cfg["wide_enabled"]
                and len(self.positions) < self.cfg["wide_max_positions"]
                and not any(p["status"] != "OPEN" for p in self.positions)
            ):
                self.rejected = {
                    k: x for k, x in self.rejected.items() if x["until"] > at
                }
                self.review["rounds"] += 1
                self.round = {}
                top = self.cfg["wide_deep_top"]
                trace = self.__dict__.get("rfq_trace")
                tracing = trace is not None and trace.enabled
                if tracing:
                    # Observation only: every call is guarded and cannot raise here.
                    def tnote(*args):
                        trace.guard(trace.note_deep, *args)

                    def tbook(c):
                        return trace.guard(self.trace_book, c)

                    trace.guard(trace.note_deep_ranking, at, top)
                for strategy, ranked in (
                    ("funding", self.candidates),
                    ("convergence", self.conv_candidates),
                ):
                    picked, counted = [], 0
                    for order, c in enumerate(ranked):
                        # Pairs still waiting for history fail fast and do not use up a
                        # deep-check slot; the total per round stays bounded.
                        if counted >= top or len(picked) >= top * 4:
                            if tracing:
                                tnote(strategy, order, c, "stop_quota", False, tbook(c))
                            break
                        if c.get("research"):
                            if tracing:
                                book = tbook(c)
                                if book is not None:
                                    tnote(strategy, order, c, "skip_research", False, book)
                            continue
                        down = self.leg_unavailable(c, at)
                        if down:
                            # The same leg failed for another pair: no slot is spent.
                            self.review["skipped"] += 1
                            diag.note(c, at, "skipped", [down], "pre_check")
                            if tracing:
                                tnote(strategy, order, c, "skip_leg_down", False,
                                      tbook(c), [down])
                            continue
                        if (
                            self.blocked(c)
                            or any(x["asset"] == c["asset"] for x in picked)
                            or self.pair_key(c) in self.rejected
                        ):
                            self.review["skipped"] += 1
                            if self.blocked(c):
                                diag.note(c, at, "skipped", self.blocked(c), "pre_check")
                            if tracing:
                                trace.guard(self.trace_skip, trace, strategy, order, c,
                                            picked)
                            continue
                        unsubscribed = self.rfq_not_subscribed(c)
                        if unsubscribed:
                            # No stream was started for this RFQ market (outside the
                            # stream limit): its book cannot be read, nothing about the
                            # pair is measured, so it is set aside without a slot and
                            # without a rejection wait.
                            self.review["skipped"] += 1
                            diag.note(c, at, "skipped", [unsubscribed], "pre_check")
                            if tracing:
                                tnote(strategy, order, c, "skip_not_subscribed", False,
                                      tbook(c), ["RFQ_STREAM_NOT_SUBSCRIBED"])
                            continue
                        book = tbook(c) if tracing else None
                        x = self.assess(c)
                        self.checked[self.pair_key(c)] = at
                        picked.append(x)
                        consumed = not any(
                            reason_group(r) == "Geçmiş eksik" for r in x["reasons"]
                        )
                        if consumed:
                            counted += 1
                        if tracing:
                            tnote(
                                strategy, order, c, "assessed", consumed, book,
                                ["ELIGIBLE"] if x["eligible"] else
                                [zero_trade.code_of(r)[0] for r in x["reasons"]],
                            )
                    self.assessed += picked
                for x in self.assessed:
                    self.note_review(x, at)
                    if x["eligible"]:
                        diag.add("simulation_passed")
                    else:
                        diag.add("positions_rejected")
                        diag.note(x, at, "rejected", x["reasons"] or ["Bilinmeyen"],
                                  "deep_check")
                # Every qualifying pair is entered, best first, one per asset, while
                # position slots and margin headroom last.
                ready = sorted(
                    (x for x in self.assessed if x["eligible"]),
                    key=lambda x: -x["net"],
                )
                for i, best in enumerate(ready):
                    # An earlier entry this round may have left a leg in recovery or
                    # used up the day's loss budget: check again before every entry.
                    halt = self.entry_halt()
                    if halt:
                        self.events("ENTRY_HALT", "Yeni girişler durduruldu: " + halt)
                        for x in ready[i:]:
                            self.decide(
                                x, at, "skipped", ["Yeni girişler durdu: " + halt]
                            )
                            diag.add("positions_rejected")
                            diag.note(x, at, "skipped",
                                      ["Yeni girişler durdu: " + halt], "risk")
                        break
                    if self.blocked(best):
                        self.decide(best, at, "skipped", self.blocked(best))
                        diag.add("positions_rejected")
                        diag.note(best, at, "skipped", self.blocked(best), "risk")
                        continue
                    # Sized against the headroom before earlier entries this round.
                    if self.per_venue():
                        fees = (best["fee_long"], best["fee_short"])
                        if any(
                            (1 + FILL_TOLERANCE)
                            * best["size"]
                            * (1 / best["leverage"] + f)
                            > self.headroom(v)
                            for v, f in zip((best["long"], best["short"]), fees)
                        ):
                            self.decide(
                                best, at, "skipped", ["Borsa teminatı yetersiz"]
                            )
                            diag.add("positions_rejected")
                            diag.note(best, at, "skipped",
                                      ["Borsa teminatı yetersiz"], "risk")
                            continue
                    else:
                        need = (1 + FILL_TOLERANCE) * (
                            2 * best["size"] / best["leverage"] + best["entry_fee"]
                        )
                        if need > self.headroom():
                            self.decide(best, at, "skipped", ["Teminat yetersiz"])
                            diag.add("positions_rejected")
                            diag.note(best, at, "skipped", ["Teminat yetersiz"], "risk")
                            continue
                    if self.worst_loss(best) > self.risk_budget() + 1e-6:
                        self.decide(
                            best, at, "skipped", ["Günün kalan kayıp bütçesi yetmiyor"]
                        )
                        diag.add("positions_rejected")
                        diag.note(best, at, "skipped",
                                  ["Günün kalan kayıp bütçesi yetmiyor"], "risk")
                        continue
                    # Both legs are re-checked right before the fills: market,
                    # evidence, fees and books, then the funding quote.
                    fresh, error = self.entry_rows()
                    stale = (
                        ["Girişte piyasa verisi yenilenemedi: " + error]
                        if fresh is None
                        else self.entry_evidence(best, fresh)
                        or [x for x in [self.entry_funding_check(best, fresh)] if x]
                    )
                    if stale:
                        best["eligible"] = False
                        best["reasons"] += stale
                        self.review["eligible"] -= 1
                        self.reject(best, stale, at)
                        self.decide(best, at, "rejected")
                        diag.add("positions_rejected")
                        diag.note(best, at, "rejected", stale, "entry_check")
                        self.events(
                            "ENTRY_SKIP",
                            stale[0],
                            asset=best["asset"],
                            strategy=best["strategy"],
                            reasons=stale,
                        )
                    else:
                        diag.add("risk_approved")
                        diag.add("paper_orders_created")
                        missed = self.open(best)
                        if missed:
                            # Eligible, but the orders filled nothing: not a trade.
                            self.decide(best, at, "skipped", [missed])
                            diag.add("positions_rejected")
                            diag.note(best, at, "skipped",
                                      ["Paper emirleri doldurmadı: %s" % missed],
                                      "execution")
                        else:
                            self.review["opened"] += 1
                            self.decide(best, at, "opened", [])
                            diag.add("positions_opened")
                            diag.note(best, at, "opened", [], "opened")
            elif entries and rows is not None and self.cfg["wide_enabled"]:
                # No round ran: the open positions decide why.
                halt = self.entry_halt()
                if halt:
                    code = zero_trade.code_of(halt)[0]
                    diag.current["codes"][code] = diag.current["codes"].get(code, 0) + 1
            if rows is not None:
                self.funnel = self.build_funnel(rows, ranked_rows, at)
                diag.set("markets_discovered", self.funnel["markets"])
                diag.set("data_quality_passed", self.funnel["usable"])
                diag.set("instruments_matched", self.funnel["assets"])
                if not self.funnel["assets"]:
                    diag.current["codes"]["NO_COMMON_INSTRUMENT"] = 1
            previous, self.last_cycle = self.last_cycle, now()
            # Open positions are checked once a cycle; a gap over DOWNTIME_GAP between two
            # cycles counts as downtime in the period report.
            self.cycle_seconds = self.last_cycle - previous if previous else None
            self.record_run(self.last_cycle, entries and self.cfg["wide_enabled"])
            diag.finish(now(), self.error)
            self.persist()
        except Exception as ex:
            self.error = str(ex)
            self.events("ERROR", str(ex))
            if diag.current is not None:
                diag.finish(now(), self.error)

    def record_run(self, at, entries=True):
        """Downtime between cycles, time with new entries switched off, and an hourly
        equity sample, for the period report."""
        run = self.store.get("wide_run", {})
        last = run.get("last")
        if last is not None:
            if at - last > DOWNTIME_GAP:
                run.setdefault("gaps", []).append([last, at])
            elif not entries:
                run["paused"] = run.get("paused", 0.0) + at - last
        run["last"] = at
        self.store.put("wide_run", run)
        self.mark_epoch(at)
        samples = self.store.get("wide_equity", [])
        t = hour(at)
        if not samples or samples[-1][0] != t:
            equity = self.wallet["cash"] + sum(
                p.get("unrealized", 0) for p in self.positions
            )
            samples.append([t, equity])
            self.store.put("wide_equity", samples[-24 * 120 :])

    @staticmethod
    def accounting(p, open_position=False):
        """The three results of a position, kept apart (the wallet, the position's
        net and every limit are unchanged by this split):
          realized         price PnL realized so far, fees and SETTLED funding only;
          estimated        realized + funding valued at an estimated price, and for
                           an open position its unrealized PnL;
          uncertainty_risk possible cost of NOT_RECORDED and UNKNOWN payments (<= 0).
        """
        estimated_funding = p.get("estimated_funding", 0.0) or 0.0
        realized = (
            p.get("price_pnl", 0.0)
            + (p.get("funding", 0.0) - estimated_funding)
            - p.get("fees", 0.0)
        )
        risk = lambda name: sum(x.get("risk") or 0.0 for x in p.get(name, []))
        return dict(
            realized_pnl=realized,
            estimated_pnl=realized
            + estimated_funding
            + (p.get("unrealized", 0.0) if open_position else 0.0),
            uncertainty_risk=risk("funding_unverified") + risk("funding_unknown"),
            not_recorded=len(p.get("funding_unverified", [])),
            unknown=len(p.get("funding_unknown", [])),
        )

    @staticmethod
    def ledger_entry(p):
        side = {leg.get("side"): leg.get("venue") for leg in p["legs"]}
        return dict(
            asset=p.get("asset"),
            long=side.get("long"),
            short=side.get("short"),
            opened=p.get("opened"),
            closed_at=p.get("closed_at"),
            size=(p.get("decision") or {}).get("size"),
            strategy=p.get("strategy", "funding"),
            net=p.get("net", 0.0),
            price_pnl=p.get("price_pnl", 0.0),
            funding=p.get("funding", 0.0),
            estimated_funding=p.get("estimated_funding", 0.0),
            fees=p.get("fees", 0.0),
            venues=[leg.get("venue") for leg in p["legs"]],
            entry_reason=p.get("entry_reason"),
            reason=p.get("close_reason"),
            pending=bool(p.get("pending_funding")),
            unverified=len(p.get("funding_unverified", [])),
            unverified_risk=sum(
                x.get("risk") or 0.0 for x in p.get("funding_unverified", [])
            ),
            unknown=len(p.get("funding_unknown", [])),
            unknown_risk=sum(
                x.get("risk") or 0.0 for x in p.get("funding_unknown", [])
            ),
            realized_pnl=WidePaper.accounting(p)["realized_pnl"],
            fill_ratio=p.get("fill_ratio", 1.0),
            slippage=p.get("slippage"),
            outcome=p.get("outcome")
            or trade_outcome(p.get("close_reason"), len(p["legs"])),
            entry_economics=p.get("entry_economics"),
        )

    def record_close(self, p):
        """Only the last 500 closed trades are kept in full; this compact ledger keeps
        every trade of the period, so a long period never loses its early results."""
        if not p.get("legs") or not p.get("id"):
            return
        ledger = self.store.get("wide_ledger", {})
        entry = self.ledger_entry(p)
        if ledger.get(p["id"]) != entry:
            ledger[p["id"]] = entry
            self.store.put("wide_ledger", ledger)
        self.ledger.record_trade(p)

    def period_trades(self):
        trades = dict(self.store.get("wide_ledger", {}))
        for i, p in enumerate(self.closed):
            if p.get("legs"):
                trades[p.get("id") or "closed-%d" % i] = self.ledger_entry(p)
        return [dict(x, id=k) for k, x in trades.items()]

    def trade_log(self):
        """Every closed trade of the period, latest first."""
        return sorted(self.period_trades(), key=lambda x: -(x.get("closed_at") or 0))

    def period_report(self):
        """Is this period's result trustworthy? Each check is shown with its threshold;
        none of them is a guarantee of future results."""
        at = now()
        start = self.store.get("wide_epoch_start", None) or at
        run = self.store.get("wide_run", {})
        gaps = run.get("gaps", [])
        if run.get("last") is not None and at - run["last"] > DOWNTIME_GAP:
            gaps = gaps + [[run["last"], at]]
        down = sum(min(b, at) - max(a, start) for a, b in gaps if b > start)
        span = max(at - start, 1)
        paused = run.get("paused", 0.0)
        changes = [t for t in run.get("changes", []) if t >= start]
        opened = [p for p in self.positions if p.get("legs")]
        open_net = sum(p.get("net_if_closed", 0) for p in opened)
        done = self.period_trades()
        settled = [p for p in done if not p["pending"]]
        nets = sorted((p["net"] for p in settled), reverse=True)
        total = sum(nets)
        gains = sum(x for x in nets if x > 0)
        losses = -sum(x for x in nets if x < 0)
        peak = drawdown = 0.0
        for _, equity in self.store.get("wide_equity", []):
            peak = max(peak, equity)
            drawdown = max(drawdown, peak - equity)
        venues = {}
        for p in done:
            for v in p["venues"]:
                venues[v] = venues.get(v, 0) + 1
        collateral = sum(
            str(p["reason"] or "").startswith("Borsa teminatı riski") for p in done
        )
        unverified = sum(p["unverified"] for p in done)
        unverified_risk = sum(p.get("unverified_risk") or 0.0 for p in settled)
        accounting = self.period_accounting(done, opened)
        pf = gains / losses if losses else (None if not gains else math.inf)
        top3 = sum(nets[:3]) / total if total > 0 else None
        days = span / 86400
        stress = [
            dict(label=label, net=stressed(settled, **kw)) for label, kw in STRESS
        ]
        t = PERIOD_CHECKS
        # Every closed trade's ledger events (price, fees, each payment) must sum to
        # its net; a database before migration 1 has no ledger to check.
        mismatched = self.ledger.reconcile() if self.ledger.ready() else []
        checks = [
            ("Süre", f"{days:.1f} / {t['days']} gün", days >= t["days"]),
            (
                "Kesintisiz izleme",
                f"%{down / span * 100:.1f} kesinti (sınır %{t['downtime_share'] * 100:.0f})",
                down / span <= t["downtime_share"],
            ),
            (
                "İşlem sayısı",
                f"{len(settled)} / {t['trades']}",
                len(settled) >= t["trades"],
            ),
            ("Ücretler sonrası net", f"{total:+.2f} $", total > 0),
            (
                "Stres altında net (hepsi birlikte)",
                f"{stress[-1]['net']:+.2f} $",
                stress[-1]["net"] > 0,
            ),
            (
                "Kazanç / kayıp oranı",
                "—" if pf is None else ("kayıp yok" if pf == math.inf else f"{pf:.2f}"),
                pf is not None and pf >= t["profit_factor"],
            ),
            (
                "En iyi 3 işlemin nete payı",
                "—" if top3 is None else f"%{top3 * 100:.0f}",
                top3 is not None and top3 < t["top3_share"],
            ),
            (
                "Yeni girişler açık kaldı",
                f"%{paused / span * 100:.1f} kapalı (sınır %{t['paused_share'] * 100:.0f})",
                paused / span <= t["paused_share"],
            ),
            (
                "Doğrulanmamış funding aleyhte sayılınca net",
                f"{unverified + accounting['unknown']} ödeme · "
                f"{total + unverified_risk + accounting['closed_unknown_risk']:+.2f} $",
                total + unverified_risk + accounting["closed_unknown_risk"] > 0,
            ),
            ("Dönem içinde ayar değişikliği", str(len(changes)), not changes),
            (
                "Muhasebe defteri işlemlerle tutarlı",
                f"{len(mismatched)} uyumsuz işlem",
                not mismatched,
            ),
            ("Borsa teminatı riski kapanışı", str(collateral), collateral == 0),
        ]
        return dict(
            start=start,
            days=days,
            downtime_hours=down / 3600,
            gaps=len(gaps),
            paused_hours=paused / 3600,
            changes=len(changes),
            open=len(opened),
            open_net=open_net,
            trades=len(done),
            settled=len(settled),
            wins=sum(is_win(p) for p in settled),
            leg_recovery=sum(outcome_of(p) == OUTCOME_LEG_RECOVERY for p in settled),
            leg_recovery_net=sum(
                p["net"] for p in settled if outcome_of(p) == OUTCOME_LEG_RECOVERY
            ),
            net=total,
            profit_factor=None if pf in (None, math.inf) else pf,
            top3_share=top3,
            max_drawdown=drawdown,
            capital=self.cfg["wide_capital"],
            collateral_closes=collateral,
            unverified_payments=unverified,
            unverified_risk=unverified_risk,
            accounting=accounting,
            venues=dict(sorted(venues.items(), key=lambda kv: -kv[1])),
            checks=[dict(label=a, value=b, ok=bool(c)) for a, b, c in checks],
            ready=all(c for _, _, c in checks),
            stress=stress,
            stress_unmeasured=sum(p.get("slippage") is None for p in settled),
            scorecard=scorecard(settled),
        )

    def period_accounting(self, done, opened):
        """Realized PnL, estimated PnL and uncertainty risk of the period (closed
        trades plus open positions), and its payments by status. Entries kept before
        these fields existed are read from their own fields."""
        realized = estimated = risk = closed_unknown_risk = 0.0
        unknown = 0
        for x in done:
            est = x.get("estimated_funding") or 0.0
            r = x.get("realized_pnl", (x.get("net") or 0.0) - est)
            realized += r
            estimated += r + est
            closed_unknown_risk += x.get("unknown_risk") or 0.0
            risk += (x.get("unverified_risk") or 0.0) + (x.get("unknown_risk") or 0.0)
            unknown += x.get("unknown") or 0
        for p in opened:
            a = self.accounting(p, open_position=True)
            realized += a["realized_pnl"]
            estimated += a["estimated_pnl"]
            risk += a["uncertainty_risk"]
            unknown += a["unknown"]
        ids = {p["id"] for p in opened} | {x.get("id") for x in done}
        statuses = {}
        with self.store.lock:
            rows = self.store.db.execute("select body from payments").fetchall()
        for (body,) in rows:
            b = json.loads(body)
            if b.get("position") in ids:
                k = payment_status(b)
                statuses[k] = statuses.get(k, 0) + 1
        return dict(
            realized_pnl=realized,
            estimated_pnl=estimated,
            uncertainty_risk=risk,
            unknown=unknown,
            closed_unknown_risk=closed_unknown_risk,
            payments=statuses,
            note=(
                "Gerçekleşmiş: fiyat PnL'si, ücret ve yalnız SETTLED funding. Tahmini: "
                "gerçekleşmiş + tahmini fiyatlı funding + açık pozisyonların "
                "gerçekleşmemiş PnL'si. Belirsizlik riski: NOT_RECORDED ve UNKNOWN "
                "ödemelerin olası maliyeti. Cüzdan, pozisyon neti ve limitler bu "
                "ayrımdan etkilenmez."
            ),
        )

    def rfq_not_subscribed(self, c):
        """Why a pair with an Extended RFQ leg cannot be deep-checked now: the engine has
        no stream for its market. None when the pair has no RFQ leg, when its stream
        exists (a started but failing stream is still checked and rejected as before),
        or when there is no stream registry to ask."""
        if not (c.get("rfq_long") or c.get("rfq_short")):
            return None
        rfq = getattr(getattr(self.source, "engine", None), "rfq", None)
        streams = getattr(rfq, "streams", None)
        if not isinstance(streams, dict) or c["asset"] in streams:
            return None
        return "Extended %s: RFQ akışı bu piyasa için başlatılmadı" % c["asset"]

    def trace_skip(self, trace, strategy, order, c, picked):
        """Observation only: why the deep check skipped this pair without a slot."""
        blocked = self.blocked(c)
        if blocked:
            action, why = "skip_blocked", list(blocked)
        elif any(x["asset"] == c["asset"] for x in picked):
            action, why = "skip_same_asset", []
        else:
            action = "skip_rejected_waiting"
            why = [(self.rejected.get(self.pair_key(c)) or {}).get("group") or ""]
        trace.note_deep(strategy, order, c, action, False, self.trace_book(c), why)

    def trace_book(self, c):
        """Observation only: the Extended RFQ book state of a pair's RFQ leg right now
        (None for a pair without an RFQ leg). Reads the stream's status under the
        stream's own lock; never touches its socket."""
        if not (c.get("rfq_long") or c.get("rfq_short")):
            return None
        from rfq_trace import book_state

        engine = getattr(self.source, "engine", None)
        rfq = getattr(engine, "rfq", None)
        streams = getattr(rfq, "streams", None) or {}
        s = streams.get(c["asset"])
        return book_state(s.status() if s is not None else None)

    @staticmethod
    def pair_key(c):
        return (c.get("strategy") or "funding", c["asset"], c["long"], c["short"])

    def note_review(self, x, at):
        """Count a deep check; a rejected pair is set aside so later rounds move down the list."""
        r = self.review
        r["examined"] += 1
        r["eligible"] += bool(x["eligible"])
        if not x["eligible"]:
            self.reject(x, x["reasons"] or ["Bilinmeyen"], at)
        self.decide(x, at, "eligible" if x["eligible"] else "rejected")

    def decide(self, x, at, outcome, reasons=None):
        """Keep the desk's latest word on a pair: eligible, rejected, skipped (eligible
        but not entered) or opened, with the reasons and the expected net."""
        if reasons is None:
            reasons = x.get("reasons") or []
        # A pair passes through several outcomes in one round (eligible, then opened,
        # skipped or rejected at entry); the round counts its last one only.
        self.round.setdefault(x.get("strategy") or "funding", {})[
            self.pair_key(x)
        ] = outcome
        d = dict(at=at, outcome=outcome, reasons=list(reasons)[:4], net=x.get("net"))
        context = x.get("context") or {}
        if context.get("notes"):
            d.update(notes=context["notes"][:3], confidence=context["confidence"])
        self.decisions[self.pair_key(x)] = d
        if len(self.decisions) > 5000:
            for k in sorted(self.decisions, key=lambda k: self.decisions[k]["at"])[
                :1000
            ]:
                del self.decisions[k]

    def verdict(self, asset, a, b):
        """What the desk did with one asset on two venues, per strategy: data for each
        leg, the candidate rank, the latest decision and when a rejected pair returns.
        """
        venues = {a, b}

        def same(x):
            return x.get("asset") == asset and {x.get("long"), x.get("short")} == venues

        at = now()
        legs = {}
        for v in (a, b):
            r = self.rows.get((v, asset))
            if self.per_venue() and v not in self.wallet["venues"]:
                legs[v] = "hesap listesinde değil"
            elif not r:
                legs[v] = "piyasa verisi yok"
            elif r.get("fee") is None:
                legs[v] = "taker ücreti bilinmiyor"
            elif not r.get("interval") or r.get("raw_rate") is None:
                legs[v] = "funding oranı/aralığı yok"
            elif at - r["received"] > ROW_MAX_AGE:
                legs[v] = "veri eski"
            elif r.get("rfq"):
                try:
                    self.book(v, asset)
                    legs[v] = None
                except Exception as ex:
                    legs[v] = "RFQ defteri kullanılamıyor: " + str(ex)[:100]
            else:
                legs[v] = None
        out = dict(
            legs=legs,
            positions=[
                dict(
                    strategy=p.get("strategy", "funding"),
                    long=next(
                        (l["venue"] for l in p["legs"] if l["side"] == "long"), None
                    ),
                    short=next(
                        (l["venue"] for l in p["legs"] if l["side"] == "short"), None
                    ),
                    opened=p.get("opened"),
                    net_if_closed=p.get("net_if_closed"),
                    entry_reason=p.get("entry_reason"),
                )
                for p in self.positions
                if p["asset"] == asset
            ],
            trades=[x for x in self.trade_log() if same(x)][:5],
            strategies=[],
        )
        for key, ranked, flag in (
            ("funding", self.candidates, "wide_funding_enabled"),
            ("convergence", self.conv_candidates, "wide_conv_enabled"),
        ):
            c = next((x for x in ranked if same(x)), None)
            d = next(
                (
                    dict(v, long=k[2], short=k[3])
                    for k, v in self.decisions.items()
                    if k[0] == key and k[1] == asset and {k[2], k[3]} == venues
                ),
                None,
            )
            wait = next(
                (x for x in self.rejected.values() if x["strategy"] == key and same(x)),
                None,
            )
            out["strategies"].append(
                dict(
                    strategy=key,
                    enabled=bool(self.cfg[flag]),
                    rank=c["rank"] if c else None,
                    candidates=len(ranked),
                    score=c["score"] if c else None,
                    long=(c or d or {}).get("long"),
                    short=(c or d or {}).get("short"),
                    decision=d,
                    retry_at=wait["until"] if wait else None,
                )
            )
        return out

    def rwa_identity(self, c):
        """None when the owner-enabled price check passes for an RWA pair: both legs'
        current marks within `wide_rwa_max_gap_bps`. Otherwise the reason it stays
        research. Only the identity block is lifted; every other gate still applies."""
        if not self.cfg.get("wide_rwa_verified"):
            return "fiyat-uyum doğrulaması kapalı"
        marks = [
            (self.rows.get((v, c["asset"])) or {}).get("mark") for v in (c["long"], c["short"])
        ]
        if not all(m and m > 0 for m in marks):
            return "bacak fiyatı yok"
        gap = abs(math.log(marks[1] / marks[0])) * 1e4
        limit = self.cfg["wide_rwa_max_gap_bps"]
        if gap > limit:
            return "anlık fiyat farkı %.1f bp > %.0f bp" % (gap, limit)
        return None

    def rwa_history_gap(self, c, left, right, at):
        """Deep-check half of the RWA price check: the median absolute gap of the last
        7 days of matched hourly closes. A reason when it is too wide, else None."""
        if not c.get("rwa_price_verified"):
            return None
        times = matched(left, right, at, 7 * 24)
        gaps = sorted(
            abs(math.log(right["prices"][t] / left["prices"][t])) * 1e4 for t in times
        )
        med = statistics.median(gaps)
        limit = self.cfg["wide_rwa_max_gap_bps"]
        if med > limit:
            return "RWA fiyat uyumu yok: 7g medyan fark %.1f bp > %.0f bp" % (med, limit)
        return None

    def rwa_assets(self):
        """Tickers some venue lists as a real-world asset (Extended category RWA, RISEx
        stocks/ETF/commodity). Lighter publishes no asset class, so a same-named market
        there could be the same equity or not: every pair on such a ticker stays research
        (IDENTITY_UNVERIFIED) until the contracts are matched. Only adds a block."""
        out = set()
        for (v, a), r in list(self.rows.items()):
            if str(r.get("category") or "").upper() == "RWA":
                out.update((a, a.split("_")[0]))
        engine = getattr(self.source, "engine", None)
        out.update(getattr(getattr(engine, "feed", None), "rwa_tickers", None) or ())
        for r in list(getattr(getattr(engine, "wide", None), "price_discovery_rows", None) or []):
            if str(r.get("category") or "").upper() == "RWA":
                out.update((r["asset"], r["asset"].split("_")[0]))
        return out

    CANDIDATE_PAGE_MAX = 200

    def candidate_page(self, strategy="funding", offset=0, limit=100, asset=None,
                       venue=None, long=None, short=None):
        """Read-only, paged view of the WHOLE ranked candidate list of one strategy (the
        state snapshot shows only the first 40). Each row: rank, screen score (not a net),
        every research reason, class, the latest decision with its first and secondary
        reason codes, and any rejection wait. Being beyond the first 40 is not a
        rejection. A queried pair that is not ranked at all says why (its legs)."""
        ranked = list(self.conv_candidates if strategy == "convergence" else self.candidates)
        limit = max(1, min(int(limit), self.CANDIDATE_PAGE_MAX))
        offset = max(0, int(offset))

        def keep(c):
            if asset and c["asset"] != asset:
                return False
            if venue and venue not in (c["long"], c["short"]):
                return False
            if long and c["long"] != long or short and c["short"] != short:
                return False
            return True

        hits = [c for c in ranked if keep(c)]
        opened = {(p.get("strategy", "funding"), p["asset"], l, s) for p in self.positions
                  for l, s in [(next((x["venue"] for x in p["legs"] if x["side"] == "long"), None),
                                next((x["venue"] for x in p["legs"] if x["side"] == "short"), None))]}
        at = now()
        rows = []
        for c in hits[offset:offset + limit]:
            key = (strategy, c["asset"], c["long"], c["short"])
            d = self.decisions.get(key)
            wait = self.rejected.get(key)
            codes = [zero_trade.code_of(r)[0] for r in (d or {}).get("reasons") or []]
            if key in opened:
                cls = "OPENED"
            elif c.get("research"):
                cls = "RESEARCH_CANDIDATE"
            elif d and d["outcome"] in ("eligible", "skipped"):
                cls = "PAPER_EXECUTABLE"
            elif d and d["outcome"] == "rejected":
                cls = "REJECTED"
            else:
                cls = "PENDING_DEEP_CHECK"
            rows.append(dict(
                rank=c.get("rank"), asset=c["asset"], long=c["long"], short=c["short"],
                screen_score_not_net=c.get("score"), funding_gap=c.get("funding_gap"),
                rfq=dict(long=bool(c.get("rfq_long")), short=bool(c.get("rfq_short"))),
                cls=cls, research=list(c.get("research") or []),
                decision=d, first_code=codes[0] if codes else None,
                secondary_codes=list(dict.fromkeys(codes[1:])),
                waiting_until=wait["until"] if wait and wait["until"] > at else None,
            ))
        out = dict(strategy=strategy, total=len(ranked), matched=len(hits), offset=offset,
                   limit=limit, rows=rows)
        if not hits and asset and long and short:
            v = self.verdict(asset, long, short)
            out["not_ranked"] = dict(
                legs=v["legs"],
                why=[f"{x}: {r}" for x, r in v["legs"].items() if r]
                or ["Sıralamada yok; bacak verisi tamam (yön veya skor sırası dışında)"])
        return out

    def reject(self, x, reasons, at):
        groups = list(dict.fromkeys(reason_group(t) for t in reasons))
        for g in groups:
            self.review["reasons"][g] = self.review["reasons"].get(g, 0) + 1
        wait = (
            HISTORY_RETRY
            if groups[0] == "Geçmiş eksik"
            else max(reason_wait(g) for g in groups)
        )
        self.rejected[self.pair_key(x)] = dict(
            strategy=x.get("strategy") or "funding",
            asset=x["asset"],
            long=x["long"],
            short=x["short"],
            reason=reasons[0],
            group=groups[0],
            at=at,
            until=at + wait,
        )

    def build_funnel(self, rows, ranked_rows, at):
        """From the scan to an opened trade, with counts at every step: perp markets
        scanned, markets left out (by reason), venue pairs, ranked candidates and those
        positive after fees, pairs deep-checked in the last hour, how far down each list
        the deep check has reached, and what the latest round decided."""
        self.checked = {
            k: t for k, t in self.checked.items() if at - t < CHECKED_WINDOW
        }
        waiting = [x for x in self.rejected.values() if x["until"] > at]
        perps = [r for r in rows if r.get("kind", "perp") == "perp"]
        why = {}
        if len(ranked_rows) < len(rows):
            why["Çalışma alanı dışında"] = sum(
                r.get("kind", "perp") == "perp" for r in rows
            ) - sum(r.get("kind", "perp") == "perp" for r in ranked_rows)
        groups = usable_rows(ranked_rows, at, why)
        out = dict(
            at=at,
            markets=len(perps),
            usable=sum(len(g) for g in groups.values()),
            excluded=dict(sorted(why.items(), key=lambda kv: -kv[1])),
            assets=sum(len(g) > 1 for g in groups.values()),
            pairs=sum(len(g) * (len(g) - 1) // 2 for g in groups.values()),
            strategies={},
        )
        for key, ranked, flag in (
            ("funding", self.candidates, "wide_funding_enabled"),
            ("convergence", self.conv_candidates, "wide_conv_enabled"),
        ):
            positive = [c for c in ranked if c["score"] > 0]
            # How far down the list the deep check has reached: leading candidates that
            # were checked within the cooldown, are set aside, or are blocked.
            reached = 0
            for c in positive:
                k = self.pair_key(c)
                if (
                    self.rejected.get(k, {}).get("until", 0) > at
                    or at - self.checked.get(k, -math.inf) < REJECT_COOLDOWN
                    or self.blocked(c)
                    or c.get("research")
                ):
                    reached += 1
                    continue
                break
            out["strategies"][key] = dict(
                enabled=bool(self.cfg[flag]),
                candidates=len(ranked),
                positive=len(positive),
                research=sum(bool(c.get("research")) for c in positive),
                research_reasons=dict(
                    collections.Counter(
                        r.split(": ", 1)[1].split(" · ")[0]
                        for c in positive
                        for r in c.get("research") or []
                    ).most_common(4)
                ),
                reached=reached,
                checked=sum(k[0] == key for k in self.checked),
                waiting=sum(x["strategy"] == key for x in waiting),
                round=round_counts(self.round.get(key, {})),
            )
        return out

    def review_snapshot(self):
        waiting = {}
        for x in self.rejected.values():
            waiting[x["group"]] = waiting.get(x["group"], 0) + 1
        return dict(
            self.review,
            reasons=dict(sorted(self.review["reasons"].items(), key=lambda kv: -kv[1])),
            waiting=dict(sorted(waiting.items(), key=lambda kv: -kv[1])),
            rejected=sorted(self.rejected.values(), key=lambda x: -x["at"])[:40],
            cooldown=REJECT_COOLDOWN,
            history_retry=HISTORY_RETRY,
        )

    def history_needs(self, limit=40):
        """(venue, asset) legs of shortlisted candidates, rejected-for-history first."""
        out = []
        for x in sorted(self.rejected.values(), key=lambda x: -x["at"]):
            if x["group"] == "Geçmiş eksik":
                out += [(x["long"], x["asset"]), (x["short"], x["asset"])]
        for ranked in (self.candidates, self.conv_candidates):
            for c in ranked[:limit]:
                out += [(c["long"], c["asset"]), (c["short"], c["asset"])]
        return list(dict.fromkeys(out))

    def snapshot(self):
        venues = sorted({v for v, a in self.rows})
        return dict(
            config=self.cfg,
            balance=self.balance(),
            venue_balances=self.venue_balances(),
            account_venues=list(ACCOUNT_VENUES),
            venue_choices=venue_choices(),
            fees=self.fees,
            daily_pnl=self.daily_pnl(),
            positions=self.positions,
            position_accounting={
                p["id"]: self.accounting(p, open_position=True)
                for p in self.positions
                if p.get("id")
            },
            closed=self.closed[-100:],
            report=self.report(),
            candidates=self.candidates[:40],
            candidate_count=len(self.candidates),
            conv_candidates=self.conv_candidates[:40],
            conv_candidate_count=len(self.conv_candidates),
            rfq_review=self.rfq_review[:40],
            rfq_review_count=len(self.rfq_review),
            assessed=[{k: v for k, v in c.items()} for c in self.assessed],
            review=self.review_snapshot(),
            funnel=self.funnel,
            why_no_trade=self.diag.report(now()),
            epochs=self.epochs(),
            period=self.period_report(),
            trades=self.trade_log()[:200],
            epoch_start=self.store.get("wide_epoch_start", None),
            venues=venues,
            last_cycle=self.last_cycle,
            capabilities=self.capability_summary(),
            workspace=self.workspace(),
            workspace_choices=self.workspace_choices(),
            cycle_seconds=self.cycle_seconds,
            downtime_gap=DOWNTIME_GAP,
            error=self.error,
            method=(
                "İki strateji, taranan tüm borsa çiftleri ve tüm varlıklar (seçili liste dışındakiler OI veya "
                "hacmi ≥ $1M bacaklarla); net = iki bacağın fiyat PnL'si + net funding − "
                "komisyon, kayma dolum fiyatlarında. Funding: bugünkü oran ve son 24 saatte ödenen "
                "funding (bacak başına kötüsü) avantaj göstermeli; son 3 ve 7 günde bu yönde gerçekten "
                "ödenen funding pozitif olmalı ve tek bir güne dayanmamalı; fiyatlar son 7 günde birlikte "
                "hareket etmeli (korelasyon, beta, z, fark sd). Beklenen funding 1g tahmini ile 3g "
                "ortalamasından düşük olanı; ücret, kayma ve fark riski payını karşılarsa açılır. 30 güne "
                "kadar uzun dönem yalnızca bağlamdır: korelasyon ya da funding kısa dönemle çelişirse "
                "büyüklük yarıya iner. Zayıflık kalıcıysa, 7g uyum bozulursa veya bacak marjini riske "
                "girerse çıkılır. "
                "Yakınsama: çiftin normal fiyat farkı (7g/30g medyanı; sıfır olması gerekmez) etrafında 7g ve "
                "30g düzenli kesişim ve dönüş süresi; ucuzda long, pahalıda short, eşit miktar, en fazla 5x; "
                "fark, 30 günün en büyük sapmasının %50'sini geçince kademeli girilir (%50 / %70 / %85, "
                "kayıp bütçesinin %20 / %30 / %50'si; her kademe kendi genişliğinden en az 3 dönüş "
                "ister); fark normal seviyesine dönünce kapanır, en büyük sapmanın %10 ötesinde 5 dk "
                "kalırsa ya da %25 ötesine geçerse zarar kesilir; büyüklük sert stoptaki zarar bütçeye "
                "sığacak şekilde; normal fark kayıyorsa ya da geçmiş sınır ileri dönemde aşıldıysa girilmez. "
                "Kaldıraç tavandır, her bacağın kendi marjinine göre küçülür. Gerçek emir ve API anahtarı yok."
            ),
        )
