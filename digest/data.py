"""Proxy readings. A US-listed proxy ETF only reflects a region's close if it TRADED after that close: Finnhub's quote carries
the time of the last trade, so a reading is 'aligned' only when that time is not earlier than (close - tolerance). Otherwise the
value is n/a with the reason - never the stale number presented as today's move. (Tokyo closes 06:30 UTC; EWJ's last trade at that
moment is the previous US session, a day old.) Nothing here is invented or estimated."""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from digest.regions import Proxy

log = logging.getLogger("digest.data")
TOLERANCE = timedelta(minutes=15)
QUOTE_TIMEOUT = 12.0


@dataclass(frozen=True)
class Reading:
    proxy: Proxy
    pct: Decimal | None  # 1-day change vs the previous US close, rounded to 0.01; None = n/a
    ts: datetime | None  # time of the last trade (UTC)
    note: str = ""  # why it is n/a


def _pct(q) -> Decimal | None:
    if q.daily_pct is not None:
        return Decimal(q.daily_pct).quantize(Decimal("0.01"))
    if q.prev_close:
        return ((q.price - q.prev_close) / q.prev_close * 100).quantize(Decimal("0.01"))
    return None


async def read_proxies(provider, proxies: list[Proxy], close_utc: datetime, tolerance: timedelta = TOLERANCE) -> list[Reading]:
    """One batched quote call. Never raises: a provider failure gives n/a for everything."""
    syms = [p.symbol for p in proxies]
    try:
        quotes = await asyncio.wait_for(provider.quotes(syms), QUOTE_TIMEOUT) if provider is not None else {}
    except asyncio.CancelledError:
        raise
    except Exception as e:  # noqa: BLE001
        log.warning("Digest quotes failed: %s", e)
        quotes = {}
    out = []
    for p in proxies:
        q = quotes.get(p.symbol)
        if q is None:
            out.append(Reading(p, None, None, "no quote"))
            continue
        ts = q.ts if q.ts.tzinfo else q.ts.replace(tzinfo=timezone.utc)
        pct = _pct(q)
        if pct is None:
            out.append(Reading(p, None, ts, "no previous close"))
        elif ts < close_utc - tolerance:
            out.append(Reading(p, None, ts, "last trade is older than the region's close (US market has not traded since)"))
        else:
            out.append(Reading(p, pct, ts))
    return out
