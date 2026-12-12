"""The 10/90 cash rule: cash may not exceed 10% of the portfolio ON AVERAGE.

    daily cash %   = cash balance / total portfolio value x 100
    average cash % = arithmetic mean of the daily cash % over the days that can be computed

Inputs (never assumed from portfolio value alone):
  * total portfolio value per day = OUR `Value` in the stored ranking snapshots (assumption: Value is total portfolio value);
  * cash per day = (1) an imported cash history (authoritative), else (2) RECONSTRUCTED from our transactions:
        cash(day) = starting cash +/- every buy/sell up to that day (needs COMPETITION_STARTING_CASH; assumes no dividends,
        interest, fees or deposits other than those in the transactions, and that the starting cash is the balance before the
        first imported transaction).
Days without both numbers are NOT interpolated: they are listed as missing and the coverage is reported.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal

from gainers.market import is_trading_day
from datetime import datetime, timezone

from text import parse_iso
from competition.ranking import NY


def trading_days(start: date, end: date) -> list[date]:
    out, d = [], start
    while d <= end:
        if is_trading_day(d):
            out.append(d)
        d += timedelta(days=1)
    return out


@dataclass
class CashDay:
    date: str
    value: Decimal | None
    cash: Decimal | None
    pct: Decimal | None
    cash_source: str  # 'imported' | 'reconstructed' | 'missing'


@dataclass
class CashReport:
    days: list[CashDay] = field(default_factory=list)
    limit: Decimal = Decimal(10)
    warn: Decimal = Decimal(8)
    average_pct: Decimal | None = None
    days_computed: int = 0
    days_expected: int = 0
    missing_dates: list[str] = field(default_factory=list)
    latest: CashDay | None = None
    status: str = "UNKNOWN"  # COMPLIANT (< warn) | WARNING (warn <= average <= limit: still compliant, approaching) | VIOLATION (> limit) | UNKNOWN
    within_limit: bool | None = None  # average <= limit
    cash_available_to_invest: Decimal | None = None
    headroom_now: Decimal | None = None  # limit% x value - cash: how much MORE cash could be held today at exactly the limit
    days_total: int | None = None
    days_future: int | None = None
    allowed_future_avg_pct: Decimal | None = None
    allowed_cash_now: Decimal | None = None
    achievable: bool | None = None
    assumptions: list[str] = field(default_factory=list)


def reconstruct_cash(txns: list[dict], starting_cash: Decimal) -> list[tuple[date, Decimal]]:
    """End-of-day cash balance for every date with a trade (buys/sells only)."""
    flows: dict[date, Decimal] = {}
    for t in txns:
        if t["type"] not in ("buy", "sell"):
            continue
        q, p, fee = Decimal(str(t["quantity"])), Decimal(str(t["price"])), Decimal(str(t.get("fees") or 0))
        when = t["executed_at"] if isinstance(t["executed_at"], datetime) else parse_iso(t["executed_at"])
        day = (when if when.tzinfo else when.replace(tzinfo=timezone.utc)).astimezone(NY).date()
        flows[day] = flows.get(day, Decimal(0)) + (-(q * p + fee) if t["type"] == "buy" else (q * p - fee))
    out, bal = [], starting_cash
    for day in sorted(flows):
        bal += flows[day]
        out.append((day, bal))
    return out


def cash_report(us_values: dict[str, Decimal], imported_cash: dict[str, Decimal], txns: list[dict] | None, starting_cash: Decimal | None, *,
                start: date, end: date | None, limit: Decimal = Decimal(10), warn: Decimal = Decimal(8)) -> CashReport:
    R = CashReport(limit=limit, warn=warn)
    if not us_values:
        R.assumptions.append("no ranking snapshots for our account: total portfolio value is unknown, so no cash percentage can be computed")
        return R
    rec: list[tuple[date, Decimal]] = []
    if txns and starting_cash is not None:
        rec = reconstruct_cash(txns, starting_cash)
        R.assumptions.append(f"cash reconstructed from transactions with starting cash {starting_cash:,.2f}: assumes no dividends/interest/fees/"
                             "deposits beyond the trades, and that the starting cash is the balance before the first imported transaction")
    elif txns and not imported_cash:
        R.assumptions.append("transactions are available but COMPETITION_STARTING_CASH is not set (and no cash history imported): cash cannot be reconstructed")
    if imported_cash:
        R.assumptions.append("cash taken from the imported cash history on the dates it covers")
    R.assumptions.append("total portfolio value = our ranking 'Value' (to be confirmed against your export)")
    for ds in sorted(us_values):
        d = date.fromisoformat(ds)
        if d < start:
            continue
        value, cash, src = us_values[ds], None, "missing"
        if ds in imported_cash:
            cash, src = imported_cash[ds], "imported"
        elif rec:
            before = [bal for rd, bal in rec if rd <= d]
            cash, src = (before[-1] if before else starting_cash), "reconstructed"
        pct = (cash / value * 100) if cash is not None and value else None
        R.days.append(CashDay(ds, value, cash, pct, src))
    computed = [x for x in R.days if x.pct is not None]
    R.days_computed = len(computed)
    latest_day = date.fromisoformat(R.days[-1].date) if R.days else start
    expected = trading_days(start, latest_day)
    R.days_expected = len(expected)
    have = {x.date for x in computed}
    R.missing_dates = [d.isoformat() for d in expected if d.isoformat() not in have]
    R.latest = R.days[-1] if R.days else None
    if computed:
        R.average_pct = sum((x.pct for x in computed), Decimal(0)) / len(computed)
        R.within_limit = R.average_pct <= limit
        R.status = "VIOLATION" if R.average_pct > limit else "WARNING" if R.average_pct >= warn else "COMPLIANT"
    if R.latest and R.latest.cash is not None and R.latest.value:
        R.cash_available_to_invest = R.latest.cash
        R.headroom_now = limit / 100 * R.latest.value - R.latest.cash
    if end and computed and R.latest and R.latest.value:
        total = len(trading_days(start, end))
        future = len(trading_days(latest_day + timedelta(days=1), end)) if end > latest_day else 0
        R.days_total, R.days_future = total, future
        if future > 0:
            missing_past = max(0, R.days_expected - R.days_computed)
            s_known = sum((x.pct for x in computed), Decimal(0))
            R.allowed_future_avg_pct = (limit * total - s_known - R.average_pct * missing_past) / future
            R.achievable = R.allowed_future_avg_pct >= 0
            if R.achievable:
                R.allowed_cash_now = min(R.allowed_future_avg_pct, Decimal(100)) / 100 * R.latest.value
            if missing_past:
                R.assumptions.append(f"{missing_past} past trading day(s) have no data: assumed equal to the average of the known days in the projection")
    return R
