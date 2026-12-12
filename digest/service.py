"""Global market-close digests. ADVICE ONLY and never in anybody's way:

  * one digest per region and session, posted shortly after the region's LAST open exchange closed (DST-aware, holidays skipped);
  * the numbers are 1-day changes of US-listed proxy ETFs computed by the bot; a proxy that has not traded since the region's close
    is shown as n/a (see digest.data). Regions that close before the US session (Asia, Oceania) therefore WAIT, retrying every
    15 minutes, until their proxy has traded after the close (US pre-market if Finnhub reports it, else the US open) - and at the
    deadline post whatever exists, with n/a where the data is missing;
  * the AI only interprets those numbers (one call per digest, the shared budget and limiter apply); a failed AI call means the
    digest is posted without the AI section;
  * every error is logged and contained: a crash in one region, the AI, Discord or the feeds never stops the loop, the news
    scheduler, the alerts or the other regions.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone

from ai.parsing import DigestRead
from digest.calendar import EXCHANGES, closes_on
from digest.data import Reading, read_proxies
from digest.regions import REGIONS, SPY, Region, proxies_of, region_for
from gainers.market import NY, is_trading_day, session_at
from text import fmt_bahrain, parse_iso, utcnow

log = logging.getLogger("digest")
RETRY_EVERY = timedelta(minutes=15)
CATCH_UP = timedelta(hours=18)  # a session older than this is skipped, never posted late
OVERLAP_WAIT = timedelta(minutes=45)  # regions that close while the US trades: how long to wait for a fresh proxy quote
LAG_CAP = timedelta(hours=12)
SEND_ATTEMPTS = 3


@dataclass(frozen=True)
class Job:
    region: Region
    session_date: date
    close_utc: datetime
    ready_at: datetime
    deadline: datetime
    open_names: tuple[str, ...]
    shut: tuple[tuple[str, str], ...]


def next_us_open(after: datetime) -> datetime:
    """The next regular-session US open (09:30 New York) at or after `after`."""
    d = after.astimezone(NY).date()
    for _ in range(10):
        if is_trading_day(d):
            o = datetime.combine(d, time(9, 30), NY).astimezone(timezone.utc)
            if o >= after:
                return o
        d += timedelta(days=1)
    raise RuntimeError("no US trading day within 10 days")  # cannot happen with the NYSE calendar


def us_window(now: datetime) -> str:
    if session_at(now).name == "regular":
        return "open now"
    mins = int((next_us_open(now) - now).total_seconds() // 60)
    return f"{mins // 60} h {mins % 60:02d} min" if mins >= 60 else f"{max(mins, 0)} min"


def plan(region: Region, now: datetime, delay_minutes: int) -> Job | None:
    """The most recent session of the region whose last open exchange has already closed (None if none in the last 4 days)."""
    for back in range(0, 5):
        d = now.astimezone(timezone.utc).date() - timedelta(days=back)
        opened, shut = closes_on(region.exchanges, d)
        if not opened:
            continue
        close = max(c for _, c in opened)
        if close > now:
            continue
        ready = close + timedelta(minutes=delay_minutes)
        deadline = (min(next_us_open(close) + timedelta(minutes=3), close + LAG_CAP) if region.us_lag else close + OVERLAP_WAIT)
        deadline = max(deadline, ready + RETRY_EVERY)
        return Job(region, d, close, ready, deadline, tuple(e.name for e, _ in opened), tuple((e.name, why) for e, why in shut))
    return None


def _allowed_numbers(readings: list[Reading], extra: list[float]) -> set[str]:
    out: set[str] = set()
    for v in [float(r.pct) for r in readings if r.pct is not None] + extra:
        for x in (abs(v), round(abs(v), 1), round(abs(v))):
            out.add(f"{x:g}")
    return out


def _row(r: Reading) -> dict:
    return {"symbol": r.proxy.symbol, "label": f"{r.proxy.symbol} ({r.proxy.label})", "name": r.proxy.name,
            "pct": None if r.pct is None else str(r.pct), "note": r.note, "ts": r.ts.isoformat() if r.ts else None}


def _hours(td: timedelta) -> str:
    m = max(int(td.total_seconds() // 60), 0)
    return f"{m // 60} h {m % 60:02d} min" if m >= 60 else f"{m} min"


class DigestService:
    def __init__(self, cfg, db, provider, headlines, send, ai=None, *, clock=utcnow, sleep=asyncio.sleep):
        self.cfg, self.db, self.provider, self.headlines, self.send, self.ai = cfg, db, provider, headlines, send, ai
        self.clock, self.sleep = clock, sleep
        self._next_try: dict[str, datetime] = {}  # region -> earliest next attempt (waiting for aligned data / retrying a send)
        self._send_fails: dict[str, int] = {}
        self._wake = asyncio.Event()
        self._task: asyncio.Task | None = None

    @property
    def dg(self):
        return self.cfg.digest

    def regions(self) -> list[Region]:
        return [region_for(k, self.dg.include_mexico) for k in self.dg.regions if k in REGIONS]

    # ------------------------------------------------------------------ building one digest
    async def build(self, job: Job, now: datetime, *, final: bool) -> dict | None:
        """Payload for one digest, or None when the proxy data is not aligned yet and the deadline has not passed (keep waiting)."""
        r = job.region
        readings = await read_proxies(self.provider, proxies_of(r), job.close_utc)
        aligned = [x for x in readings if x.pct is not None]
        head = readings[0]
        if head.pct is None and not final:
            return None  # the headline proxy has not traded since the close: wait (deadline posts n/a)
        extra = (await read_proxies(self.provider, [SPY], job.close_utc - timedelta(days=3)))[0]  # US reference: not close-gated
        us_ref = (f"SPY (US large caps) {extra.pct:+.2f}% vs previous US close, last trade {fmt_bahrain(extra.ts)}"
                  if extra.pct is not None and extra.ts else None)
        heads = await self.headlines.for_region(r.feed, r.keywords) if self.headlines is not None else []
        by_sym = {x.proxy.symbol: x for x in readings}
        rows = [by_sym[p.symbol] for p in (r.headline, *r.members)]
        sectors = [by_sym[p.symbol] for p in r.sectors]
        payload = {
            "kind": "region", "region": r.key, "region_label": r.label, "session_date": job.session_date.isoformat(),
            "closed_at": job.close_utc.isoformat(), "posted_at": now.isoformat(),
            "open": list(job.open_names), "shut": [list(x) for x in job.shut],
            "headline": _row(head), "rows": [_row(x) for x in rows[1:]], "sectors": [_row(x) for x in sectors],
            "us_reference": us_ref, "headlines": heads, "window": f"US market: {us_window(now)}", "ai": None, "ai_note": "",
            "data_note": ("" if aligned else "No proxy has traded since the close, so no numbers are available.")}
        facts = {"region": r.label, "open": ", ".join(job.open_names), "shut": ", ".join(f"{n} ({w})" for n, w in job.shut),
                 "closed_ago": _hours(now - job.close_utc), "us_opens_in": us_window(now), "us_state": session_at(now).name,
                 "rows": [{"label": f"{x.proxy.symbol} ({x.proxy.label})", "pct": x.pct,
                           "note": "" if x.pct is not None else x.note} for x in rows],
                 "sectors": [{"label": x.proxy.label, "pct": x.pct} for x in sectors], "us_reference": us_ref, "headlines": heads}
        payload["ai"], payload["ai_note"] = await self._ai(job.region.key, facts, readings, [float(extra.pct)] if extra.pct is not None else [])
        return payload

    async def _ai(self, key: str, facts: dict, readings: list[Reading], extra: list[float]) -> tuple[dict | None, str]:
        if self.ai is None:
            return None, ""
        if not any(x.pct is not None for x in readings) and not facts["headlines"]:
            return None, "AI view skipped: no numbers and no headlines to interpret."
        read = await self.ai.digest_view(int(self.clock().timestamp()), facts, _allowed_numbers(readings, extra))
        return (read.as_dict(), "") if read else (None, "AI view unavailable right now (the numbers above are unaffected).")

    # ------------------------------------------------------------------ scheduled run
    async def _finish(self, job: Job, now: datetime, payload: dict) -> None:
        key = job.region.key
        try:
            mid = await self.send(payload, self.dg.channel_id)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            n = self._send_fails[key] = self._send_fails.get(key, 0) + 1
            log.warning("Digest %s: could not post (%s) [attempt %d/%d]", key, e, n, SEND_ATTEMPTS)
            if n < SEND_ATTEMPTS:
                self._next_try[key] = now + timedelta(minutes=5)
                return
            await asyncio.to_thread(self.db.digest_put, key, job.session_date.isoformat(), "send_failed", payload, None, None, now)
            self._send_fails.pop(key, None)
            return
        self._send_fails.pop(key, None)
        tone = (payload.get("ai") or {}).get("tone")
        await asyncio.to_thread(self.db.digest_put, key, job.session_date.isoformat(), "ok", payload, tone, mid, now)
        log.info("Digest %s for %s posted (AI: %s)", key, job.session_date, "yes" if payload.get("ai") else "no")

    async def run_region(self, region: Region, now: datetime) -> None:
        job = plan(region, now, self.dg.delay_minutes)
        if job is None or now < job.ready_at or now - job.close_utc > CATCH_UP:
            return
        stored = await asyncio.to_thread(self.db.digest_get, region.key)
        if stored and stored["session_date"] >= job.session_date.isoformat():
            return
        if self._next_try.get(region.key, now) > now:
            return
        payload = await self.build(job, now, final=now >= job.deadline)
        if payload is None:
            self._next_try[region.key] = now + RETRY_EVERY
            log.info("Digest %s: waiting for a proxy quote newer than the close (deadline %s)", region.key, job.deadline.isoformat())
            return
        self._next_try.pop(region.key, None)
        await self._finish(job, now, payload)

    async def tick(self, now: datetime | None = None) -> None:
        now = now or self.clock()
        if not self.dg.enabled:
            return
        for r in self.regions():
            try:
                await self.run_region(r, now)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001  - one region's failure must not stop the others or the loop
                log.exception("Digest %s failed (ignored; news, alerts and the other regions are unaffected)", r.key)
        if self.dg.rollup:
            try:
                await self.run_rollup(now)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("Digest roll-up failed (ignored)")

    # ------------------------------------------------------------------ morning roll-up
    async def run_rollup(self, now: datetime) -> None:
        if session_at(now).name == "regular":
            return
        opening = next_us_open(now)
        due = opening - timedelta(minutes=self.dg.rollup_minutes_before_open)
        key = f"digest.rollup.{opening.astimezone(NY).date().isoformat()}"
        if not (due <= now < opening) or await asyncio.to_thread(self.db.get_setting, key):
            return
        payload = await self.build_rollup(now)
        if payload is None:
            await asyncio.to_thread(self.db.set_setting, key, "empty")
            return
        await self.send(payload, self.dg.channel_id)  # raises -> logged by tick; retried on the next tick until the open
        await asyncio.to_thread(self.db.set_setting, key, now.isoformat())

    async def build_rollup(self, now: datetime) -> dict | None:
        rows = [r for r in await asyncio.to_thread(self.db.digest_all)
                if r["status"] == "ok" and now - parse_iso(r["created_at"]) <= timedelta(hours=30)]
        if not rows:
            return None
        items = []
        for r in rows:
            p = r["payload"]
            items.append({"region": p.get("region_label", r["region"]), "session_date": r["session_date"], "headline": p.get("headline") or {},
                          "tone": r.get("tone")})
        facts = {"region": "All regions (morning roll-up)", "open": ", ".join(i["region"] for i in items), "shut": "",
                 "closed_ago": "several hours", "us_opens_in": us_window(now), "us_state": session_at(now).name,
                 "rows": [{"label": f"{(i['headline'].get('symbol') or '?')} ({i['region']})",
                           "pct": i["headline"].get("pct"), "note": f"AI tone: {i['tone'] or 'none'}"} for i in items],
                 "sectors": [], "us_reference": None, "headlines": []}
        nums = [float(i["headline"]["pct"]) for i in items if i["headline"].get("pct") is not None]
        ai = None
        if self.ai is not None:
            allowed = _allowed_numbers([], nums)
            read = await self.ai.digest_view(int(now.timestamp()), facts, allowed)
            ai = read.as_dict() if read else None
        return {"kind": "rollup", "posted_at": now.isoformat(), "window": f"US market: {us_window(now)}", "items": items, "ai": ai,
                "ai_note": "" if ai or self.ai is None else "AI view unavailable right now."}

    # ------------------------------------------------------------------ manual command (ephemeral, nothing stored or posted)
    async def manual(self, region_key: str, now: datetime | None = None) -> dict | None:
        now = now or self.clock()
        job = plan(region_for(region_key, self.dg.include_mexico), now, self.dg.delay_minutes)
        if job is None:
            return None
        payload = await self.build(job, now, final=True)
        payload["manual"] = True
        return payload

    # ------------------------------------------------------------------ loop
    def poke(self) -> None:
        """Called by /reload after the config swap: the sleeping loop re-reads the config now (no new task)."""
        self._wake.set()

    async def _loop(self) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("Digest loop iteration failed; continuing")
            self._wake.clear()
            sleeper, waiter = asyncio.ensure_future(self.sleep(60)), asyncio.ensure_future(self._wake.wait())
            try:
                await asyncio.wait({sleeper, waiter}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for f in (sleeper, waiter):
                    f.cancel()

    def start(self) -> None:
        self._task = asyncio.get_running_loop().create_task(self._loop(), name="digest")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
