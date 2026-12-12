"""Per-exchange trading calendar and close times for the global digests (DST-aware through zoneinfo).

COARSE ON PURPOSE. Holidays come from published rules (Easter, "first Monday of May", substitute days ...) plus a small table of
dates read on exchange / government pages in December 2026 (see VARIABLE). NOT covered: ad-hoc closures (storms, mourning days,
elections, special sessions), lunar-calendar holidays of markets that have not published a year yet (NSE 2027 festivals,
KRX 2027 is from a secondary source), and the unverified items listed in the README. A missed holiday only means a digest is
posted for a day the exchange was shut (the proxy data then shows n/a or stale and says so); it never invents numbers.
Early closes are listed only where a source gave the time; elsewhere the regular close is used (the digest is then simply later).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from functools import lru_cache
from typing import Callable
from zoneinfo import ZoneInfo

from gainers.market import NY, _nth, easter


def _next_weekday_if_weekend(d: date) -> date:
    """Saturday -> Monday, Sunday -> Monday (the 'substitute day' rule of UK / Australia / South Africa for a single holiday)."""
    return d + timedelta(days=(7 - d.weekday()) % 7) if d.weekday() >= 5 else d


def _christmas_pair(y: int) -> list[date]:
    """25 and 26 December with substitutes (UK / ASX / JSE style): each moves to the next free weekday."""
    c, b = date(y, 12, 25), date(y, 12, 26)
    cs = _next_weekday_if_weekend(c)
    bs = _next_weekday_if_weekend(b)
    if bs == cs:
        bs += timedelta(days=1)
    return [cs, bs]


def _first_weekday_on_or_after(d: date) -> date:
    return _next_weekday_if_weekend(d)


# ------------------------------------------------------------------------------------------------- holiday rules
def _western_base(y: int) -> dict[date, str]:
    e = easter(y)
    return {e - timedelta(days=2): "Good Friday", e + timedelta(days=1): "Easter Monday"}


def h_asx(y: int) -> dict[date, str]:
    h = {**_western_base(y)}
    h[_next_weekday_if_weekend(date(y, 1, 1))] = "New Year's Day"
    h[_next_weekday_if_weekend(date(y, 1, 26))] = "Australia Day"
    h[_nth(y, 6, 0, 2)] = "King's Birthday"
    c, b = _christmas_pair(y)
    h[c], h[b] = "Christmas Day", "Boxing Day"
    return h  # ANZAC Day (25 Apr) has no weekday substitute on the ASX (2027-04-26 is open)


def _tokyo_equinox(y: int, spring: bool) -> int:
    base = 20.8431 if spring else 23.2488  # standard approximation, valid 1980-2099
    return int(base + 0.242194 * (y - 1980) - int((y - 1980) / 4))


def h_tse(y: int) -> dict[date, str]:
    fixed = {date(y, 1, 1): "New Year", date(y, 1, 2): "Market holiday", date(y, 1, 3): "Market holiday",
             date(y, 2, 11): "Foundation Day", date(y, 2, 23): "Emperor's Birthday", date(y, 3, _tokyo_equinox(y, True)): "Vernal Equinox",
             date(y, 4, 29): "Showa Day", date(y, 5, 3): "Constitution Day", date(y, 5, 4): "Greenery Day",
             date(y, 5, 5): "Children's Day", date(y, 8, 11): "Mountain Day", date(y, 9, _tokyo_equinox(y, False)): "Autumnal Equinox",
             date(y, 11, 3): "Culture Day", date(y, 11, 23): "Labor Thanksgiving", date(y, 12, 31): "Market holiday",
             _nth(y, 1, 0, 2): "Coming of Age Day", _nth(y, 7, 0, 3): "Marine Day", _nth(y, 9, 0, 3): "Respect for the Aged Day",
             _nth(y, 10, 0, 2): "Sports Day"}
    out = dict(fixed)
    for d, name in sorted(fixed.items()):  # a national holiday on a Sunday moves to the next non-holiday day (Dec 31 / Jan 2-3 are market closures only)
        if d.weekday() == 6 and name not in ("Market holiday", "New Year"):
            n = d + timedelta(days=1)
            while n in out:
                n += timedelta(days=1)
            out[n] = f"{name} (observed)"
    return out


# Dates read on official pages in December 2026 (HKEX circular SEHK_CT_077, State Council notice for 2027, B3 OC 057/2026 ...) or from
# the secondary sources named in the README. Add next year's list when the exchanges publish it.
VARIABLE: dict[str, dict[date, str]] = {
    "hkex": {date(2027, 2, 8): "Lunar New Year", date(2027, 2, 9): "Lunar New Year", date(2027, 4, 5): "Ching Ming",
             date(2027, 5, 13): "Buddha's Birthday", date(2027, 6, 9): "Tuen Ng", date(2027, 7, 1): "HKSAR Day",
             date(2027, 9, 16): "Day after Mid-Autumn", date(2027, 10, 1): "National Day", date(2027, 10, 8): "Chung Yeung"},
    "sse": {**{date(2027, 1, 1): "New Year"}, **{date(2027, 2, d): "Spring Festival" for d in (5, 8, 9, 10, 11, 12)},
            date(2027, 4, 5): "Qingming", **{date(2027, 5, d): "Labour Day" for d in (3, 4, 5)}, date(2027, 6, 9): "Dragon Boat",
            date(2027, 9, 15): "Mid-Autumn", **{date(2027, 10, d): "National Day" for d in (1, 4, 5, 6, 7)}},
    "krx": {date(2027, 2, 8): "Seollal", date(2027, 2, 9): "Seollal (substitute)", date(2027, 3, 1): "Independence Movement Day",
            date(2027, 5, 3): "Labour Day (substitute)", date(2027, 5, 5): "Children's Day", date(2027, 5, 13): "Buddha's Birthday",
            date(2027, 7, 19): "Constitution Day (substitute)", date(2027, 8, 16): "Liberation Day (substitute)",
            date(2027, 9, 14): "Chuseok", date(2027, 9, 15): "Chuseok", date(2027, 9, 16): "Chuseok",
            date(2027, 10, 4): "National Foundation Day (substitute)", date(2027, 10, 11): "Hangeul Day (substitute)",
            date(2027, 12, 27): "Christmas (substitute)"},
}


def h_hkex(y: int) -> dict[date, str]:
    h = {**_western_base(y), date(y, 1, 1): "New Year's Day"}
    c = date(y, 12, 25)
    h[c] = "Christmas Day"
    h[date(y, 12, 27) if c.weekday() == 5 else date(y, 12, 26)] = "First weekday after Christmas"
    h.update({d: n for d, n in VARIABLE["hkex"].items() if d.year == y})
    return h


def h_sse(y: int) -> dict[date, str]:
    h = {date(y, 1, 1): "New Year"}
    h.update({d: n for d, n in VARIABLE["sse"].items() if d.year == y})
    return h  # years not in VARIABLE: only 1 January is known (documented gap)


def h_krx(y: int) -> dict[date, str]:
    h = {date(y, 1, 1): "New Year's Day", date(y, 12, 25): "Christmas Day", date(y, 12, 31): "Year-end closing"}
    h.update({d: n for d, n in VARIABLE["krx"].items() if d.year == y})
    return h


def h_nse(y: int) -> dict[date, str]:
    return {**{e: n for e, n in _western_base(y).items() if n == "Good Friday"}, date(y, 1, 26): "Republic Day",
            date(y, 8, 15): "Independence Day", date(y, 10, 2): "Gandhi Jayanti", date(y, 12, 25): "Christmas Day"}  # Diwali, Holi, Eid ... NOT covered


def h_lse(y: int) -> dict[date, str]:
    h = {**_western_base(y), _next_weekday_if_weekend(date(y, 1, 1)): "New Year's Day",
         _nth(y, 5, 0, 1): "Early May bank holiday", _nth(y, 5, 0, -1): "Spring bank holiday", _nth(y, 8, 0, -1): "Summer bank holiday"}
    c, b = _christmas_pair(y)
    h[c], h[b] = "Christmas Day", "Boxing Day"
    return h


def h_xetra(y: int) -> dict[date, str]:
    return {**_western_base(y), date(y, 1, 1): "New Year's Day", date(y, 5, 1): "Labour Day", date(y, 12, 24): "Christmas Eve",
            date(y, 12, 25): "Christmas Day", date(y, 12, 26): "Boxing Day", date(y, 12, 31): "New Year's Eve"}


def h_euronext(y: int) -> dict[date, str]:
    return {**_western_base(y), date(y, 1, 1): "New Year's Day", date(y, 5, 1): "Labour Day", date(y, 12, 25): "Christmas Day",
            date(y, 12, 26): "Boxing Day"}


def h_jse(y: int) -> dict[date, str]:
    e = easter(y)
    base = {date(y, 1, 1): "New Year's Day", date(y, 3, 21): "Human Rights Day", e - timedelta(days=2): "Good Friday",
            e + timedelta(days=1): "Family Day", date(y, 4, 27): "Freedom Day", date(y, 5, 1): "Workers' Day",
            date(y, 6, 16): "Youth Day", date(y, 8, 9): "National Women's Day", date(y, 9, 24): "Heritage Day",
            date(y, 12, 16): "Day of Reconciliation", date(y, 12, 25): "Christmas Day", date(y, 12, 26): "Day of Goodwill"}
    out = dict(base)
    for d, n in sorted(base.items()):
        if d.weekday() == 6:  # a public holiday on a Sunday: the Monday is a holiday too
            m = d + timedelta(days=1)
            while m in out:
                m += timedelta(days=1)
            out[m] = f"{n} (observed)"
    return out


def h_b3(y: int) -> dict[date, str]:
    e = easter(y)
    return {date(y, 1, 1): "New Year's Day", e - timedelta(days=48): "Carnival", e - timedelta(days=47): "Carnival",
            e - timedelta(days=2): "Good Friday", date(y, 4, 21): "Tiradentes", date(y, 5, 1): "Labour Day",
            e + timedelta(days=60): "Corpus Christi", date(y, 9, 7): "Independence Day", date(y, 10, 12): "Our Lady Aparecida",
            date(y, 11, 2): "All Souls", date(y, 11, 15): "Republic Day", date(y, 11, 20): "Black Awareness Day",
            date(y, 12, 24): "Christmas Eve (no session)", date(y, 12, 25): "Christmas Day", date(y, 12, 31): "New Year's Eve (no session)"}


def h_bmv(y: int) -> dict[date, str]:
    e = easter(y)
    return {date(y, 1, 1): "New Year's Day", _nth(y, 2, 0, 1): "Constitution Day", _nth(y, 3, 0, 3): "Benito Juarez Day",
            e - timedelta(days=3): "Holy Thursday", e - timedelta(days=2): "Good Friday", date(y, 5, 1): "Labour Day",
            date(y, 9, 16): "Independence Day", date(y, 11, 2): "Day of the Dead", _nth(y, 11, 0, 3): "Revolution Day",
            date(y, 12, 12): "Our Lady of Guadalupe", date(y, 12, 25): "Christmas Day"}


# --------------------------------------------------------------------------------------------------- exchanges
@dataclass(frozen=True)
class Exchange:
    key: str
    name: str
    tz: str
    close: time | Callable[[date], time]  # regular close, local time (B3 follows US daylight saving)
    holidays: Callable[[int], dict[date, str]]
    early: Callable[[date], time | None] = lambda d: None  # early close on that date (only where a source gave the time)

    def zone(self) -> ZoneInfo:
        return ZoneInfo(self.tz)

    def regular_close(self, d: date) -> time:
        return self.close(d) if callable(self.close) else self.close

    def holiday(self, d: date) -> str | None:
        return None if d.weekday() >= 5 else cached_holidays(self.key, d.year).get(d)

    def is_trading_day(self, d: date) -> bool:
        return d.weekday() < 5 and self.holiday(d) is None

    def close_local(self, d: date) -> time:
        return self.early(d) or self.regular_close(d)

    def close_utc(self, d: date) -> datetime:
        """Close of local date `d` as a UTC instant (zoneinfo handles the UTC offset of that date, i.e. DST)."""
        return datetime.combine(d, self.close_local(d), self.zone()).astimezone(timezone.utc)


def _dec_24_31(t: time) -> Callable[[date], time | None]:
    return lambda d: t if (d.month, d.day) in ((12, 24), (12, 31)) else None


def _b3_close(d: date) -> time:
    # Press report (Nov 2026): B3 closes 17:55 BRT while US daylight saving is off and an hour earlier while it is on.
    return time(16, 55) if datetime.combine(d, time(12), NY).dst() else time(17, 55)


EXCHANGES: dict[str, Exchange] = {x.key: x for x in (
    Exchange("asx", "ASX Sydney", "Australia/Sydney", time(16, 0), h_asx, _dec_24_31(time(14, 10))),
    Exchange("tse", "Tokyo (TSE)", "Asia/Tokyo", time(15, 30), h_tse),
    Exchange("hkex", "Hong Kong (HKEX)", "Asia/Hong_Kong", time(16, 0), h_hkex,
             lambda d: time(12, 0) if (d.month, d.day) in ((12, 24), (12, 31)) or d == date(2027, 2, 5) else None),
    Exchange("sse", "Shanghai (SSE)", "Asia/Shanghai", time(15, 0), h_sse),
    Exchange("krx", "Seoul (KRX)", "Asia/Seoul", time(15, 30), h_krx),
    Exchange("nse", "India (NSE)", "Asia/Kolkata", time(15, 30), h_nse),
    Exchange("lse", "London (LSE)", "Europe/London", time(16, 30), h_lse, _dec_24_31(time(12, 30))),
    Exchange("xetra", "Frankfurt (Xetra)", "Europe/Berlin", time(17, 30), h_xetra),
    Exchange("euronext", "Paris (Euronext)", "Europe/Paris", time(17, 30), h_euronext),
    Exchange("jse", "Johannesburg (JSE)", "Africa/Johannesburg", time(17, 0), h_jse, _dec_24_31(time(12, 0))),
    Exchange("b3", "Sao Paulo (B3)", "America/Sao_Paulo", _b3_close, h_b3),
    Exchange("bmv", "Mexico City (BMV)", "America/Mexico_City", time(15, 0), h_bmv),
)}


@lru_cache(maxsize=256)
def cached_holidays(key: str, year: int) -> dict[date, str]:
    return EXCHANGES[key].holidays(year)


def closes_on(ex_keys: tuple[str, ...], day: date) -> tuple[list[tuple[Exchange, datetime]], list[tuple[Exchange, str]]]:
    """For the exchanges' LOCAL date `day`: (open ones with their close instant UTC, closed ones with the reason)."""
    opened, shut = [], []
    for k in ex_keys:
        ex = EXCHANGES[k]
        if ex.is_trading_day(day):
            opened.append((ex, ex.close_utc(day)))
        else:
            shut.append((ex, ex.holiday(day) or "weekend"))
    return opened, shut
