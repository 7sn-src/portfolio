"""US equity market sessions in America/New_York (DST-aware).

Holidays are COMPUTED from NYSE's published rules (not fetched from an official calendar). Ad-hoc closures
(e.g. national days of mourning) and any rule change are not covered.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from functools import lru_cache
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")


def easter(year: int) -> date:
    a, b, c = year % 19, year // 100, year % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month, day = divmod(h + l - 7 * m + 114, 31)
    return date(year, month, day + 1)


def _nth(year: int, month: int, weekday: int, n: int) -> date:
    if n > 0:
        d = date(year, month, 1)
        d += timedelta(days=(weekday - d.weekday()) % 7 + 7 * (n - 1))
        return d
    d = date(year + (month == 12), month % 12 + 1, 1) - timedelta(days=1)  # last day of month
    return d - timedelta(days=(d.weekday() - weekday) % 7)


def _observed(d: date) -> date:
    return d - timedelta(days=1) if d.weekday() == 5 else d + timedelta(days=1) if d.weekday() == 6 else d


@lru_cache(maxsize=32)
def holidays(year: int) -> dict[date, str]:
    h: dict[date, str] = {}
    ny = date(year, 1, 1)
    if ny.weekday() != 5:  # Saturday Jan 1: NYSE stays open the previous Friday
        h[_observed(ny)] = "New Year's Day"
    h[_nth(year, 1, 0, 3)] = "Martin Luther King Jr. Day"
    h[_nth(year, 2, 0, 3)] = "Washington's Birthday"
    h[easter(year) - timedelta(days=2)] = "Good Friday"
    h[_nth(year, 5, 0, -1)] = "Memorial Day"
    if year >= 2022:
        h[_observed(date(year, 6, 19))] = "Juneteenth"
    h[_observed(date(year, 7, 4))] = "Independence Day"
    h[_nth(year, 9, 0, 1)] = "Labor Day"
    h[_nth(year, 11, 3, 4)] = "Thanksgiving Day"
    h[_observed(date(year, 12, 25))] = "Christmas Day"
    return h


def is_trading_day(d: date) -> bool:
    return d.weekday() < 5 and d not in holidays(d.year)


def is_early_close(d: date) -> bool:
    if not is_trading_day(d):
        return False
    if d == _nth(d.year, 11, 3, 4) + timedelta(days=1):
        return True
    if d.month == 12 and d.day == 24:
        return True
    return d.month == 7 and d.day == 3 and date(d.year, 7, 4).weekday() < 5


@dataclass(frozen=True)
class Session:
    name: str  # pre | regular | after | closed
    trading_date: str | None  # ISO date of the trading day (None when closed)
    local: datetime
    reason: str = ""

    @property
    def label(self) -> str:
        return {"pre": "pre-market (extended hours)", "regular": "regular session",
                "after": "after-hours (extended hours)", "closed": "closed"}[self.name]


def session_at(moment: datetime) -> Session:
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    local = moment.astimezone(NY)
    d, t = local.date(), local.time()
    if d.weekday() >= 5:
        return Session("closed", None, local, "weekend")
    if d in holidays(d.year):
        return Session("closed", None, local, holidays(d.year)[d])
    close = time(13, 0) if is_early_close(d) else time(16, 0)
    after_end = time(17, 0) if is_early_close(d) else time(20, 0)
    if time(4, 0) <= t < time(9, 30):
        name = "pre"
    elif time(9, 30) <= t < close:
        name = "regular"
    elif close <= t < after_end:
        name = "after"
    else:
        return Session("closed", None, local, "outside extended hours")
    return Session(name, d.isoformat(), local)
