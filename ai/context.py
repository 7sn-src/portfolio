"""PUBLIC context for the advice prompt: competition clock, US market state, today's moves of the stock / its sector ETF / SPY,
the latest global closes, and the public leaderboard gap. Nothing here reads a position (no quantity, cost, price, P/L);
`ai.prompts.ADVICE_CONTEXT_KEYS` is the whitelist the prompt builder applies on top. Every part degrades to None on failure."""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation

from digest.summary import summary_lines
from gainers.market import session_at
from text import utcnow

log = logging.getLogger("ai.context")

SECTOR_ETF = (("technology", "XLK"), ("financ", "XLF"), ("industrial", "XLI"), ("energy", "XLE"), ("health", "XLV"),
              ("consumer disc", "XLY"), ("consumer stap", "XLP"), ("utilit", "XLU"), ("material", "XLB"), ("real estate", "XLRE"),
              ("communication", "XLC"))
QUOTE_TIMEOUT = 4.0  # the whole context fetch may delay an alert by at most this much


def sector_etf(sector: str | None) -> str | None:
    s = (sector or "").lower()
    return next((etf for key, etf in SECTOR_ETF if key in s), None)


def competition_clock(start: str, end: str, today: date) -> tuple[int | None, str]:
    """(days_left, phase). Phases: early / mid / late (thirds of the span) / final week (last 7 days) / ended / unknown (no end date)."""
    try:
        e = date.fromisoformat(end) if end else None
    except ValueError:
        e = None
    if e is None:
        return None, "unknown"
    left = (e - today).days
    if left < 0:
        return left, "ended"
    if left <= 7:
        return left, "final week"
    try:
        s = date.fromisoformat(start)
        frac = (today - s).days / max(1, (e - s).days)
    except ValueError:
        return left, "mid"
    return left, "early" if frac < 1 / 3 else "mid" if frac < 2 / 3 else "late"


def market_state(moment: datetime) -> str:
    s = session_at(moment)
    if s.name == "closed":
        return f"closed ({'weekend' if s.reason == 'weekend' else 'holiday: ' + s.reason})"
    return {"regular": "open (regular session)", "pre": "pre-market", "after": "after-hours"}[s.name]


def _dec(v) -> Decimal | None:
    try:
        return Decimal(re.sub(r"[^0-9.\-]", "", str(v)))
    except (InvalidOperation, TypeError):
        return None


def rank_gap(rows: list[dict], us_name: str, today: date, max_age_days: int = 4) -> tuple[float | None, float | None]:
    """(behind_pct, ahead_pct): percentage-point gap to the next rank up / down, from the latest public leaderboard snapshot.
    Only these two rounded numbers ever leave this function: no rank, no name, no value."""
    ours = [r for r in rows if (r.get("username") or "").strip().lower() == us_name.strip().lower() and _dec(r.get("value"))]
    if not ours:
        return None, None
    day = max(r["snapshot_date"] for r in ours)
    try:
        if (today - date.fromisoformat(day)).days > max_age_days:
            return None, None
    except ValueError:
        return None, None
    mine = _dec(max((r for r in ours if r["snapshot_date"] == day), key=lambda r: r.get("captured_at") or "")["value"])
    vals = sorted((v for v in (_dec(r.get("value")) for r in rows if r["snapshot_date"] == day) if v is not None), reverse=True)
    if not mine or mine <= 0 or len(vals) < 2:
        return None, None
    above = [v for v in vals if v > mine]
    below = [v for v in vals if v < mine]
    behind = float((min(above) - mine) / mine * 100) if above else None
    ahead = float((mine - max(below)) / mine * 100) if below else None
    return (round(behind, 1) if behind is not None else None, round(ahead, 1) if ahead is not None else None)


class AdviceContext:
    def __init__(self, cfg, db, provider=None, clock=utcnow):
        self.cfg, self.db, self.provider, self.clock = cfg, db, provider, clock

    async def _quotes(self, symbols: list[str]) -> dict:
        if self.provider is None:
            return {}
        try:
            return await asyncio.wait_for(self.provider.quotes(symbols), QUOTE_TIMEOUT)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001  - missing public data must never hurt the alert
            log.debug("advice context quotes unavailable: %s", e)
            return {}

    async def build(self, alert: dict) -> dict:
        now = self.clock().astimezone(timezone.utc)
        comp = self.cfg.competition
        left, phase = competition_clock(comp.start_date, comp.end_date, now.date())
        ctx: dict = {"days_left": left, "phase": phase, "market_state": market_state(now), "stock_day_pct": None,
                     "sector_etf": sector_etf(alert.get("sector")), "sector_day_pct": None, "market_day_pct": None,
                     "digest_lines": [], "behind_pct": None, "ahead_pct": None}
        tk = str(alert.get("ticker") or "").upper()
        syms = [x for x in (tk, ctx["sector_etf"], "SPY") if x]
        quotes = await self._quotes(syms)
        for key, sym in (("stock_day_pct", tk), ("sector_day_pct", ctx["sector_etf"]), ("market_day_pct", "SPY")):
            q = quotes.get(sym) if sym else None
            ctx[key] = float(q.daily_pct) if q is not None and q.daily_pct is not None else None
        try:
            rows = await asyncio.to_thread(self.db.digest_all)
            ctx["digest_lines"] = summary_lines(rows, now)
            ctx["behind_pct"], ctx["ahead_pct"] = rank_gap(await asyncio.to_thread(self.db.ranking_rows), comp.us_name, now.date())
        except Exception:  # noqa: BLE001
            log.exception("advice context (digest / ranking part) failed; continuing without it")
        return ctx
