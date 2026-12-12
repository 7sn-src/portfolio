"""Competition analytics from stored ranking snapshots (pure, Decimal arithmetic, nothing invented).

Conventions
  * a "snapshot" is one date; if a day was captured several times the LATEST capture of that day is used;
  * rank: lower is better. `rank_change` is positive when a competitor MOVED UP;
  * gap = competitor value - our value (positive = they are ahead of us);
  * `gap_change` positive = the competitor improved relative to us (gained on us / pulled away);
  * any metric that needs a second snapshot (or a missing field) is None - never filled in.
Threat levels (behind us): HIGH if closing and projected to pass us within HIGH_SNAPSHOTS snapshots or within HIGH_GAP_PCT of our value;
MEDIUM within MEDIUM_SNAPSHOTS / MEDIUM_GAP_PCT. Competitors already ahead are labelled AHEAD.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

HIGH_SNAPSHOTS, MEDIUM_SNAPSHOTS = 5, 20
HIGH_GAP_PCT, MEDIUM_GAP_PCT = Decimal(1), Decimal(3)
LOOKBACK = 5  # snapshots used for the closing-rate estimate


def _d(x) -> Decimal | None:
    return None if x is None else Decimal(str(x))


def build_history(rows: list[dict], start: str | None = None) -> dict[str, dict[str, dict]]:
    """date -> user_key -> latest capture (rows must be in capture order, as returned by Database.ranking_rows)."""
    hist: dict[str, dict[str, dict]] = {}
    for r in rows:
        if start and r["snapshot_date"] < start:
            continue
        hist.setdefault(r["snapshot_date"], {})[r["user_key"]] = r
    for day, users in hist.items():  # give rows without any rank an in-memory derived rank (marked), best value first
        if any(u["rank"] is None for u in users.values()) and all(u["value"] is not None for u in users.values()):
            for i, u in enumerate(sorted(users.values(), key=lambda x: _d(x["value"]), reverse=True), start=1):
                u["rank"], u["rank_derived"] = i, 1
    return dict(sorted(hist.items()))


@dataclass
class Competitor:
    user_key: str
    username: str
    is_us: bool = False
    is_active: bool | None = None
    rank: int | None = None
    rank_prev: int | None = None
    rank_first: int | None = None
    rank_change_1d: int | None = None
    rank_change_since_start: int | None = None
    value: Decimal | None = None
    value_change_1d: Decimal | None = None
    value_change_1d_pct: Decimal | None = None
    value_change_since_start: Decimal | None = None
    value_change_since_start_pct: Decimal | None = None
    growth_per_snapshot_pct: float | None = None
    pct_return: Decimal | None = None
    pct_return_change_1d: Decimal | None = None
    trades_made: int | None = None
    trades_change_1d: int | None = None
    sharpe: Decimal | None = None
    alpha: Decimal | None = None
    beta: Decimal | None = None
    gap_value: Decimal | None = None  # vs us
    gap_pct_of_our_value: Decimal | None = None
    gap_change_1d: Decimal | None = None
    gap_change_per_snapshot: Decimal | None = None
    status: str = "n/a"  # ahead | behind | us
    gain_needed_to_overtake: Decimal | None = None  # value THEY must gain (if we stay flat); 0 when already ahead
    gain_needed_to_overtake_pct: Decimal | None = None
    we_need_to_pass: Decimal | None = None  # value WE must gain to pass them; 0 when we are ahead
    we_need_to_pass_pct: Decimal | None = None
    snapshots_to_overtake: Decimal | None = None
    snapshots_until_we_pass: Decimal | None = None
    threat_level: str = "n/a"
    notes: list[str] = field(default_factory=list)


@dataclass
class Analysis:
    dates: list[str] = field(default_factory=list)
    latest_date: str | None = None
    prev_date: str | None = None
    first_date: str | None = None
    us: Competitor | None = None
    competitors: list[Competitor] = field(default_factory=list)  # everyone except us, latest rank order
    everyone: list[Competitor] = field(default_factory=list)
    first_place: Competitor | None = None
    top3: list[Competitor] = field(default_factory=list)
    ahead: list[Competitor] = field(default_factory=list)
    behind: list[Competitor] = field(default_factory=list)
    gaining: list[Competitor] = field(default_factory=list)
    losing: list[Competitor] = field(default_factory=list)
    biggest_gainers: list[Competitor] = field(default_factory=list)
    biggest_losers: list[Competitor] = field(default_factory=list)
    approaching: list[Competitor] = field(default_factory=list)
    threats: list[Competitor] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def _pct(part: Decimal | None, whole: Decimal | None) -> Decimal | None:
    return None if part is None or not whole else part / whole * 100


def analyze(rows: list[dict], us_name: str, start: str | None = None, lookback: int = LOOKBACK) -> Analysis:
    A = Analysis()
    hist = build_history(rows, start)
    if not hist:
        A.notes.append("no ranking snapshots stored" + (f" on/after {start}" if start else "") + " - import an export first")
        return A
    A.dates = list(hist)
    A.latest_date, A.first_date = A.dates[-1], A.dates[0]
    A.prev_date = A.dates[-2] if len(A.dates) > 1 else None
    if len(A.dates) == 1:
        A.notes.append("only one snapshot so far: changes, trends and overtake projections need at least two")
    latest = hist[A.latest_date]
    us_key = next((k for k, r in latest.items() if r["username"].strip().lower() == us_name.strip().lower()), None)
    if us_key is None:
        A.notes.append(f"'{us_name}' is not in the latest snapshot ({A.latest_date}): no comparison with us is possible")
    us_row = latest.get(us_key) if us_key else None
    us_val = _d(us_row["value"]) if us_row else None

    def at(day: str | None, key: str):
        return hist.get(day, {}).get(key) if day else None

    idx = {d: i for i, d in enumerate(A.dates)}
    for key, r in latest.items():
        c = Competitor(key, r["username"], is_us=(key == us_key), is_active=None if r["is_active"] is None else bool(r["is_active"]))
        prev, first = at(A.prev_date, key), at(A.first_date, key)
        c.rank, c.value, c.pct_return = r["rank"], _d(r["value"]), _d(r["pct_return"])
        c.trades_made, c.sharpe, c.alpha, c.beta = r["trades_made"], _d(r["sharpe"]), _d(r["alpha"]), _d(r["beta"])
        if prev:
            c.rank_prev = prev["rank"]
            if c.rank is not None and prev["rank"] is not None:
                c.rank_change_1d = prev["rank"] - c.rank
            pv = _d(prev["value"])
            if c.value is not None and pv is not None:
                c.value_change_1d, c.value_change_1d_pct = c.value - pv, _pct(c.value - pv, pv)
            if c.pct_return is not None and _d(prev["pct_return"]) is not None:
                c.pct_return_change_1d = c.pct_return - _d(prev["pct_return"])
            if c.trades_made is not None and prev["trades_made"] is not None:
                c.trades_change_1d = c.trades_made - prev["trades_made"]
        if first and first is not r:
            c.rank_first = first["rank"]
            if c.rank is not None and first["rank"] is not None:
                c.rank_change_since_start = first["rank"] - c.rank
            fv = _d(first["value"])
            if c.value is not None and fv:
                c.value_change_since_start, c.value_change_since_start_pct = c.value - fv, _pct(c.value - fv, fv)
                n = idx[A.latest_date] - idx[A.first_date]
                if n > 0 and fv > 0 and c.value > 0:
                    c.growth_per_snapshot_pct = (float(c.value / fv) ** (1 / n) - 1) * 100
        if us_val is not None and c.value is not None and not c.is_us:
            c.gap_value = c.value - us_val
            c.gap_pct_of_our_value = _pct(c.gap_value, us_val)
            c.status = "ahead" if c.gap_value > 0 else "behind" if c.gap_value < 0 else "level"
            c.gain_needed_to_overtake = max(Decimal(0), -c.gap_value)
            c.gain_needed_to_overtake_pct = _pct(c.gain_needed_to_overtake, c.value)
            c.we_need_to_pass = max(Decimal(0), c.gap_value)
            c.we_need_to_pass_pct = _pct(c.we_need_to_pass, us_val)
            up = at(A.prev_date, us_key)
            if prev and up and _d(up["value"]) is not None and _d(prev["value"]) is not None:
                c.gap_change_1d = c.gap_value - (_d(prev["value"]) - _d(up["value"]))
            # closing rate over up to `lookback` earlier snapshots where both of us were present
            for back in range(min(lookback, len(A.dates) - 1), 0, -1):
                day = A.dates[idx[A.latest_date] - back]
                cu, uu = at(day, key), at(day, us_key)
                if cu and uu and _d(cu["value"]) is not None and _d(uu["value"]) is not None:
                    c.gap_change_per_snapshot = (c.gap_value - (_d(cu["value"]) - _d(uu["value"]))) / back
                    break
            rate = c.gap_change_per_snapshot
            if c.gap_value < 0 and rate and rate > 0:
                c.snapshots_to_overtake = (-c.gap_value) / rate
            if c.gap_value > 0 and rate and rate < 0:
                c.snapshots_until_we_pass = c.gap_value / (-rate)
            if c.gap_value > 0:
                c.threat_level = "AHEAD"
            elif c.gap_value < 0:
                gp = -c.gap_pct_of_our_value
                s = c.snapshots_to_overtake
                c.threat_level = ("HIGH" if (s is not None and s <= HIGH_SNAPSHOTS) or gp <= HIGH_GAP_PCT else
                                  "MEDIUM" if (s is not None and s <= MEDIUM_SNAPSHOTS) or gp <= MEDIUM_GAP_PCT else "LOW")
            else:
                c.threat_level = "HIGH"  # level with us
        elif c.is_us:
            c.status = "us"
        A.everyone.append(c)
    key_rank = lambda c: (c.rank is None, c.rank if c.rank is not None else 0, c.username.lower())  # noqa: E731
    A.everyone.sort(key=key_rank)
    A.us = next((c for c in A.everyone if c.is_us), None)
    A.competitors = [c for c in A.everyone if not c.is_us]
    A.first_place = A.everyone[0] if A.everyone else None
    A.top3 = A.everyone[:3]
    A.ahead = [c for c in A.competitors if c.status == "ahead"]
    A.behind = [c for c in A.competitors if c.status in ("behind", "level")]
    A.gaining = sorted([c for c in A.competitors if c.gap_change_1d and c.gap_change_1d > 0], key=lambda c: -c.gap_change_1d)
    A.losing = sorted([c for c in A.competitors if c.gap_change_1d and c.gap_change_1d < 0], key=lambda c: c.gap_change_1d)
    pick = lambda c: c.value_change_1d_pct if c.value_change_1d_pct is not None else c.value_change_since_start_pct  # noqa: E731
    movers = [c for c in A.competitors if pick(c) is not None]
    A.biggest_gainers = sorted(movers, key=lambda c: -pick(c))[:5]
    A.biggest_losers = sorted(movers, key=lambda c: pick(c))[:5]
    inf = Decimal("Infinity")
    A.approaching = sorted([c for c in A.behind if c.snapshots_to_overtake is not None],
                           key=lambda c: (c.snapshots_to_overtake, abs(c.gap_value or 0)))
    order = {"HIGH": 0, "MEDIUM": 1, "LOW": 2}
    A.threats = sorted([c for c in A.behind if c.threat_level in order],
                       key=lambda c: (order[c.threat_level], c.snapshots_to_overtake if c.snapshots_to_overtake is not None else inf, abs(c.gap_value or 0)))
    return A


def leaderboard_long(hist: dict[str, dict[str, dict]]) -> list[dict]:
    """Every competitor on every date (the historical leaderboard), original figures untouched."""
    out = []
    for day, users in hist.items():
        for r in sorted(users.values(), key=lambda x: (x["rank"] is None, x["rank"] or 0, x["username"].lower())):
            out.append({"date": day, "rank": r["rank"], "rank_derived": bool(r["rank_derived"]), "username": r["username"], "user_id": r["user_id"],
                        "value": r["value"], "pct_return": r["pct_return"], "sharpe": r["sharpe"], "trades_made": r["trades_made"],
                        "alpha": r["alpha"], "beta": r["beta"], "is_active": r["is_active"], "created_raw": r["created_raw"]})
    return out
