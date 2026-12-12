"""Top-gainer discovery + daily-gain tier alerts + rolling-window spike detection + alert persistence/delivery.

Daily tiers (GAINERS_DAILY_TIERS, e.g. 1,3,5,10): a symbol that is up X% ON THE DAY (vs the previous close) alerts once
each time it reaches a HIGHER tier than any it already alerted today (1% -> 3% -> 5% ...). This is what finds early
movers across the whole scanned universe, independent of whether you hold the stock.

Rule: five_min_change = ((current_price - reference_price) / reference_price) * 100, computed with Decimal
(so exactly +5.00% is not lost to binary rounding). `current_price` is the latest valid trade; `reference_price`
is the latest stored observation AT OR BEFORE (current_quote_time - window), no older than `tolerance`,
from the same stock, trading date and session type (pre/regular/after).
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Awaitable, Callable

from config import Config
from database import Database
from gainers.market import session_at
from gainers.providers import AssetInfo, MarketDataProvider, Mover, ProviderError, Quote
from text import iso, parse_iso, utcnow

log = logging.getLogger("gainers")
WARRANT_RE = re.compile(r"\b(warrants?|rights?|units?)\b", re.I)
ETF_RE = re.compile(r"\b(etf|etn|fund|trust)\b", re.I)  # name heuristic only: the data source has no instrument-type flag


def pct_change(current: Decimal, reference: Decimal) -> Decimal:
    return (current - reference) / reference * 100


@dataclass
class Evaluation:
    symbol: str
    status: str  # alert | below_threshold | no_reference | stale | invalid | filtered | session_disabled
    reason: str = ""
    price: Decimal | None = None
    ts: datetime | None = None
    ref_price: Decimal | None = None
    ref_ts: datetime | None = None
    pct: Decimal | None = None
    session: str = ""
    trading_date: str = ""
    daily_pct: Decimal | None = None
    volume: int | None = None


@dataclass
class CycleResult:
    session: str = ""
    skipped: str = ""
    discovered: int = 0
    monitored: int = 0
    quotes: int = 0
    stale: int = 0
    invalid: int = 0
    no_reference: int = 0
    suppressed: int = 0
    deferred: int = 0
    created: int = 0
    error: str | None = None
    error_category: str | None = None


Sender = Callable[[dict], Awaitable[str | None]]


class GainersMonitor:
    def __init__(self, cfg: Config, db: Database, provider: MarketDataProvider, send: Sender | None, *,
                 clock: Callable[[], datetime] = utcnow, sleep=asyncio.sleep):
        self.cfg, self.g, self.db, self.provider, self.send = cfg, cfg.gainers, db, provider, send
        self.clock, self.sleep = clock, sleep
        self._wake = asyncio.Event()
        self._lock, self._deliver_lock = asyncio.Lock(), asyncio.Lock()
        self._tasks: list[asyncio.Task] = []
        self._pending_outlier: dict[str, Decimal] = {}
        self._assets: dict[str, AssetInfo | None] = {}
        self._last_prune: float | None = None
        self._day: str = ""  # trading date the in-memory daily state below belongs to
        self._daily: dict[str, tuple[Decimal, Decimal, float]] = {}  # symbol -> (daily %, price, unix time scanned)
        self._seen: dict[str, Decimal] = {}  # symbol -> last daily % we observed (this process, this trading day)
        self._scan_quotes: dict[str, Quote] = {}
        self.started_at = self.clock()

    # ---------------------------------------------------------------- sessions
    def session_monitored(self, name: str) -> bool:
        return name == "regular" or (name == "pre" and self.g.premarket) or (name == "after" and self.g.afterhours)

    # -------------------------------------------------------------- evaluation
    def evaluate(self, q: Quote, now: datetime, store: bool) -> Evaluation:
        g = self.g
        ev = Evaluation(q.symbol, "invalid", price=q.price, ts=q.ts, daily_pct=q.daily_pct, volume=q.volume)
        if q.price is None or not q.price.is_finite() or q.price <= 0:
            ev.reason = "missing, zero or non-finite price"
            return ev
        if q.ts > now + timedelta(seconds=10):
            ev.reason = "quote timestamp is in the future"
            return ev
        age = (now - q.ts).total_seconds()
        if age > g.max_quote_age:
            ev.status, ev.reason = "stale", f"quote is {int(age)}s old (limit {g.max_quote_age}s; halted or illiquid?)"
            return ev
        sess = session_at(q.ts)
        ev.session, ev.trading_date = sess.name, sess.trading_date or ""
        if sess.name == "closed":
            ev.reason = f"quote timestamp outside trading hours ({sess.reason})"
            return ev
        if not self.session_monitored(sess.name):
            ev.status, ev.reason = "session_disabled", f"{sess.label} monitoring is disabled"
            return ev
        if q.price < g.min_price or (g.max_price is not None and q.price > g.max_price):
            ev.status, ev.reason = "filtered", "price outside configured min/max"
            return ev
        if g.min_prev_day_volume and getattr(self.provider.info, "has_volume", True) \
                and (q.prev_volume is None or q.prev_volume < g.min_prev_day_volume):
            ev.status, ev.reason = "filtered", "previous-day volume below configured minimum"
            return ev
        last = self.db.last_observation(q.symbol)
        if last and last["session"] == sess.name and last["trading_date"] == sess.trading_date:
            jump = abs(pct_change(q.price, Decimal(last["price"])))
            if jump > g.outlier_pct:  # possible bad tick: accept only if a second quote confirms it
                pending = self._pending_outlier.get(q.symbol)
                confirmed = pending is not None and abs(pct_change(q.price, pending)) <= 5
                if not confirmed:
                    if store:
                        self._pending_outlier[q.symbol] = q.price
                    ev.reason = f"possible outlier ({jump:.1f}% jump vs previous quote), awaiting confirmation"
                    return ev
            if store:
                self._pending_outlier.pop(q.symbol, None)
        if store and (last is None or q.ts > parse_iso(last["ts"])):
            self.db.add_observation(q.symbol, q.ts, q.price, sess.name, sess.trading_date, q.volume)
        ref = self.db.reference_observation(q.symbol, q.ts - timedelta(seconds=g.window_seconds), g.tolerance_seconds,
                                            sess.trading_date, sess.name)
        if ref is None:
            first = self.db.first_observation_ts(q.symbol)
            ev.status = "no_reference"
            ev.reason = ("no observation yet" if first is None else
                         f"no valid reference near {g.window_seconds}s ago in this session "
                         f"(history starts {parse_iso(first):%H:%M:%S} UTC); waiting for history")
            return ev
        ev.ref_price, ev.ref_ts = Decimal(ref["price"]), parse_iso(ref["ts"])
        ev.pct = pct_change(q.price, ev.ref_price)
        ev.status = "alert" if ev.pct >= g.spike_pct else "below_threshold"
        return ev

    # ------------------------------------------------------------------- cycle
    async def run_cycle(self) -> CycleResult | None:
        if self._lock.locked():
            log.info("Gainers cycle skipped: previous cycle still running")
            return None
        async with self._lock:
            now = self.clock()
            res = CycleResult()
            sess = session_at(now)
            res.session = sess.name
            await self._set("gainers.session", sess.name)
            try:
                if not self.session_monitored(sess.name):
                    res.skipped = f"market {sess.label}" + (f" ({sess.reason})" if sess.reason else "")
                else:
                    await self._cycle(now, res)
                    await self._record_ok(now)
            except ProviderError as e:
                res.error, res.error_category = str(e), e.category
                await self._record_failure(now, str(e), e.category, e.status, e.retry_after)
            except Exception as e:  # noqa: BLE001  never let a bug kill the loop (or the news tasks)
                log.exception("Unexpected gainers failure")
                res.error, res.error_category = f"Unexpected {type(e).__name__}", "error"
                await self._record_failure(now, res.error, "error", None, None)
            await self._maybe_prune(now)
            return res

    async def _cycle(self, now: datetime, res: CycleResult) -> None:
        g = self.g
        self._scan_quotes = {}
        if getattr(self.provider, "supports_top_gainers", True):
            movers = await self.provider.top_gainers(g.top_n)
        else:
            movers = await self._scan_universe()
        if g.daily_tiers:
            await self._daily_tiers(now, res, movers)
        if not g.spike_enabled:
            return
        selected = [m for m in movers if self._mover_ok(m)]
        selected = await self._instrument_filter(selected)
        res.discovered = len(selected)
        if not g.daily_tiers:  # with tiers, gainers.top is the ranked scan snapshot (see _daily_tiers)
            await self._set("gainers.top", json.dumps([{"symbol": m.symbol, "price": str(m.price),
                                                         "daily_pct": None if m.daily_pct is None else f"{m.daily_pct:.2f}"}
                                                        for m in selected]))
        recent = await asyncio.to_thread(self.db.recent_symbols, now - timedelta(seconds=g.window_seconds * 2))
        symbols = list(dict.fromkeys([m.symbol for m in selected] + recent))[: g.max_symbols]
        res.monitored = len(symbols)
        await self._set("gainers.monitored", str(len(symbols)))
        if not symbols:
            return
        quotes = await self.provider.quotes(symbols)
        res.quotes = len(quotes)
        evals = await asyncio.to_thread(lambda: [self.evaluate(q, now, store=True) for q in quotes.values()])
        for ev in evals:
            if ev.status == "stale":
                res.stale += 1
            elif ev.status == "invalid":
                res.invalid += 1
            elif ev.status == "no_reference":
                res.no_reference += 1
        candidates = sorted((e for e in evals if e.status == "alert"), key=lambda e: e.pct, reverse=True)
        for ev in candidates:
            why = await asyncio.to_thread(self.db.alert_suppressed, ev.symbol, now, g.cooldown_seconds, ev.ref_ts,
                                          g.tolerance_seconds)
            if why:
                res.suppressed += 1
                continue
            if res.created >= g.max_alerts_per_cycle:
                res.deferred += 1
                continue
            info = await self._asset(ev.symbol)
            q = quotes[ev.symbol]
            alert = {"symbol": ev.symbol, "company": info.name if info else None, "price": ev.price,
                     "ref_price": ev.ref_price, "change_5m": ev.pct, "daily_change": q.daily_pct,
                     "volume": q.volume if q.volume and q.volume > 0 else None,
                     "volume_note": self.provider.info.volume_note, "exchange": info.exchange if info else None,
                     "session": ev.session, "quote_ts": ev.ts, "ref_ts": ev.ref_ts, "window_seconds": g.window_seconds,
                     "source": self.provider.info.name, "freshness": self._freshness(ev.session)}
            aid = await asyncio.to_thread(self.db.create_gainer_alert, alert, g.cooldown_seconds, g.tolerance_seconds, now)
            if aid is None:
                res.suppressed += 1
            else:
                res.created += 1
                log.info("Spike alert %s: %s %+.2f%% over %ss", aid, ev.symbol, ev.pct, g.window_seconds)

    # ----------------------------------------------------- universe discovery
    def universe(self) -> list[str]:
        """Symbols we can afford to scan (Finnhub has no market-wide movers list): GAINERS_UNIVERSE_FILE, tracked stocks
        (news/portfolio/watchlist) and held positions."""
        from gainers.providers import SYMBOL_RE
        syms: list[str] = []
        try:
            with open(self.g.universe_file, encoding="utf-8-sig") as fh:
                for line in fh:
                    syms += [t for t in line.split("#")[0].replace(",", " ").split()]
        except OSError:
            pass
        syms += [r["ticker"] for r in self.db.list_stocks()] + [r["ticker"] for r in self.db.risk_positions()]
        out = [t.upper() for t in dict.fromkeys(syms) if SYMBOL_RE.match(t.upper())]
        return out

    def _pick_batch(self, uni: list[str], n: int) -> list[str]:
        """Symbols to quote this cycle: first the 'hot' ones (close to their next tier, due for a refresh), then a
        round-robin slice of the rest so the whole universe is still covered."""
        g, now_m = self.g, self.clock().timestamp()
        batch: list[str] = []
        if g.daily_tiers and g.daily_hot_fraction > 0:
            inset = set(uni)
            cand = []
            for sym, (pct, _p, t) in self._daily.items():
                nxt = min((x for x in g.daily_tiers if x > pct), default=None)
                if sym not in inset or nxt is None or pct <= 0 or now_m - t < g.daily_hot_refresh_seconds:
                    continue
                closeness = pct / nxt  # 0.95 = 95% of the way to the next tier
                if closeness >= Decimal("0.5"):
                    cand.append((nxt, closeness, sym))
            # bigger tiers first (rare, valuable), then the ones closest to crossing; the crowded 1% tier gets the leftovers
            cand.sort(reverse=True)
            batch = [sym for _n, _c, sym in cand[: int(n * g.daily_hot_fraction)]]
        chosen = set(batch)
        start = getattr(self, "_scan_pos", 0) % len(uni)
        i = 0
        while len(batch) < n and i < len(uni):
            sym = uni[(start + i) % len(uni)]
            i += 1
            if sym not in chosen:
                batch.append(sym)
                chosen.add(sym)
        self._scan_pos = start + i
        return batch

    async def _scan_universe(self) -> list[Mover]:
        """Quote the next slice of the universe (`scan_per_cycle` symbols = that many Finnhub calls)."""
        uni = await asyncio.to_thread(self.universe)
        if not uni:
            return []
        batch = self._pick_batch(uni, min(self.g.scan_per_cycle, len(uni)))
        quotes = await self.provider.quotes(batch)  # cached by the provider, so the later quotes() call is free
        self._scan_quotes = quotes
        await self._set("gainers.universe", f"{len(uni)}")
        return [Mover(q.symbol, q.price, q.daily_pct) for q in quotes.values() if q.daily_pct is not None]

    # ------------------------------------------------------- daily-gain tiers
    def tier_for(self, pct: Decimal) -> Decimal | None:
        reached = [t for t in self.g.daily_tiers if pct >= t]
        return max(reached) if reached else None

    def _daily_pct(self, q: Quote) -> Decimal | None:
        if q.prev_close and q.prev_close > 0:
            return pct_change(q.price, q.prev_close)  # exact, from the previous close
        return q.daily_pct

    def _daily_valid(self, q: Quote, now: datetime, tdate: str) -> str:
        """'' if usable, otherwise the reason it is skipped (stale, wrong session/day, filtered price...)."""
        g = self.g
        if q.price is None or not q.price.is_finite() or q.price <= 0:
            return "bad price"
        if q.ts > now + timedelta(seconds=10):
            return "future timestamp"
        if (now - q.ts).total_seconds() > g.max_quote_age:
            return "stale quote"
        sess = session_at(q.ts)
        if sess.trading_date != tdate or not self.session_monitored(sess.name):
            return "outside monitored session/day"
        if q.price < g.min_price or (g.max_price is not None and q.price > g.max_price):
            return "price filter"
        return ""

    async def _asset_ok(self, symbol: str) -> bool:
        g = self.g
        if not (g.exchanges or g.exclude_otc or g.exclude_etfs or g.exclude_warrants):
            return True
        info = await self._asset(symbol)
        if info is None:
            return True
        ex = (info.exchange or "").upper()
        if g.exclude_otc and "OTC" in ex:
            return False
        if g.exchanges and ex and not any(x in ex for x in g.exchanges):
            return False
        return not (info.name and ((g.exclude_warrants and WARRANT_RE.search(info.name))
                                   or (g.exclude_etfs and ETF_RE.search(info.name))))

    async def _daily_tiers(self, now: datetime, res: CycleResult, movers: list[Mover]) -> None:
        g = self.g
        sess = session_at(now)
        tdate = sess.trading_date or ""
        if not tdate:
            return
        if tdate != self._day:  # new trading day: forget yesterday's in-memory state
            self._day, self._daily, self._seen = tdate, {}, {}
        quotes = dict(self._scan_quotes)
        if not quotes and movers:  # provider with a market-wide movers list: quote the ones near/above the first tier
            floor = min(g.daily_tiers)
            syms = [m.symbol for m in movers if m.daily_pct is not None and m.daily_pct >= floor][: g.max_symbols]
            quotes = await self.provider.quotes(syms) if syms else {}
        res.quotes += len(quotes)
        state = await asyncio.to_thread(self.db.daily_tier_state, tdate)
        now_m = now.timestamp()
        rows: list[tuple[Decimal, Quote, Decimal | None, bool]] = []  # (pct, quote, tier, catch_up)
        for sym, q in quotes.items():
            why = self._daily_valid(q, now, tdate)
            if why:
                if why == "stale quote":
                    res.stale += 1
                continue
            pct = self._daily_pct(q)
            if pct is None:
                continue
            last_seen = self._seen.get(sym)
            if pct >= g.outlier_pct and (last_seen is None or pct - last_seen > 10):  # bad-tick guard: needs 2 sightings
                self._seen[sym] = pct
                continue
            self._daily[sym] = (pct, q.price, now_m)
            first_sight = last_seen is None
            self._seen[sym] = pct
            tier = self.tier_for(pct)
            if tier is None:
                continue
            handled = state.get(sym)
            if handled is not None and handled >= tier:
                continue
            if first_sight and pct < g.daily_catchup_min_pct:
                # already above this tier when we first looked (e.g. bot just started): remember it, do not alert,
                # so a restart does not flood the channel. A LATER higher tier still alerts.
                await asyncio.to_thread(self.db.baseline_daily_tier, sym, tdate, tier, now)
                state[sym] = tier
                continue
            rows.append((pct, q, tier, first_sight))
        cutoff = now_m - 1800
        live = {s: v for s, v in self._daily.items() if v[2] >= cutoff}
        ranked = sorted(live.items(), key=lambda kv: kv[1][0], reverse=True)
        await self._set("gainers.top", json.dumps([{"symbol": s, "price": str(p), "daily_pct": f"{pc:.2f}"}
                                                    for s, (pc, p, _t_) in ranked[: g.top_n]]))
        await self._set("gainers.scanned", str(len(live)))
        positions = {s: i + 1 for i, (s, _v) in enumerate(ranked)}
        for pct, q, tier, catch_up in sorted(rows, key=lambda r: r[0], reverse=True):
            if res.created >= g.max_alerts_per_cycle:
                res.deferred += 1
                continue
            if not await self._asset_ok(q.symbol):
                continue
            info = await self._asset(q.symbol)
            alert = {"symbol": q.symbol, "company": info.name if info else None, "price": q.price,
                     "ref_price": q.prev_close if q.prev_close else q.price / (1 + pct / 100),
                     "daily_change": pct, "tier": tier, "rank": positions.get(q.symbol), "scanned": len(live),
                     "volume_note": "Already above this tier when first scanned (bot start / first look)" if catch_up else "",
                     "exchange": info.exchange if info else None, "session": session_at(q.ts).name, "quote_ts": q.ts,
                     "source": self.provider.info.name, "freshness": self._freshness(session_at(q.ts).name),
                     "trading_date": tdate}
            aid = await asyncio.to_thread(self.db.create_daily_alert, alert, now)
            if aid is not None:
                res.created += 1
                log.info("Daily-tier alert %s: %s %+.2f%% on the day (tier %s%%, rank %s/%s)", aid, q.symbol, pct, tier,
                         alert["rank"], len(live))

    def _freshness(self, session: str) -> str:
        label = self.provider.info.freshness
        return label + (" - extended hours" if session in ("pre", "after") else "")

    def _mover_ok(self, m: Mover) -> bool:
        g = self.g
        if m.daily_pct is None or m.daily_pct < g.min_daily_pct:
            return False
        if m.price is not None and (m.price < g.min_price or (g.max_price is not None and m.price > g.max_price)):
            return False
        return True

    async def _instrument_filter(self, movers: list[Mover]) -> list[Mover]:
        g = self.g
        if not (g.exchanges or g.exclude_otc or g.exclude_etfs or g.exclude_warrants):
            return movers
        out = []
        for m in movers:
            info = await self._asset(m.symbol)
            if info is None:
                out.append(m)  # unknown instrument type: keep, rather than silently dropping real movers
                continue
            ex = (info.exchange or "").upper()
            if g.exclude_otc and "OTC" in ex:
                continue
            if g.exchanges and ex and not any(x in ex for x in g.exchanges):
                continue
            if info.name and ((g.exclude_warrants and WARRANT_RE.search(info.name)) or
                              (g.exclude_etfs and ETF_RE.search(info.name))):
                continue
            out.append(m)
        return out

    async def _asset(self, symbol: str) -> AssetInfo | None:
        if symbol not in self._assets:
            try:
                self._assets[symbol] = await asyncio.wait_for(self.provider.asset_info(symbol), 10)
            except Exception:  # noqa: BLE001  names/exchanges are optional decoration
                self._assets[symbol] = None
        return self._assets[symbol]

    # ---------------------------------------------------------- health / state
    async def _set(self, key: str, value: str) -> None:
        await asyncio.to_thread(self.db.set_setting, key, value)

    async def _record_ok(self, now: datetime) -> None:
        for k, v in (("gainers.last_poll", iso(now)), ("gainers.failures", "0")):
            await self._set(k, v)

    async def _record_failure(self, now, msg, category, status, retry_after) -> None:
        n = int(await asyncio.to_thread(self.db.get_setting, "gainers.failures", "0") or 0) + 1
        for k, v in (("gainers.failures", str(n)), ("gainers.last_error", f"[{category}{f' HTTP {status}' if status else ''}] {msg}"[:300]),
                     ("gainers.last_error_at", iso(now)), ("gainers.retry_after", str(retry_after or 0))):
            await self._set(k, v)
        log.warning("Market-data failure #%d [%s]: %s", n, category, msg)

    async def _maybe_prune(self, now: datetime) -> None:
        import time as _t
        if self._last_prune is not None and _t.monotonic() - self._last_prune < 60:
            return
        self._last_prune = _t.monotonic()
        keep = self.g.window_seconds * 2 + self.g.tolerance_seconds + 300  # window + safety margin
        n = await asyncio.to_thread(self.db.prune_observations, now - timedelta(seconds=keep))
        if n:
            log.debug("Pruned %d old price observations", n)
        await asyncio.to_thread(self.db.prune_daily_state, (now - timedelta(days=3)).date().isoformat())

    # ---------------------------------------------------------------- delivery
    async def deliver(self, max_attempts: int = 5) -> dict:
        if self.send is None or self._deliver_lock.locked():
            return {"sent": 0, "failed": 0, "expired": 0}
        async with self._deliver_lock:
            now = self.clock()
            out = {"sent": 0, "failed": 0, "expired": 0}
            for a in await asyncio.to_thread(self.db.due_gainer_alerts, 10, now):
                if (now - parse_iso(a["detected_at"])).total_seconds() > self.g.alert_max_age:
                    await asyncio.to_thread(self.db.gainer_expired, a["id"], now)  # a late spike alert is misleading
                    out["expired"] += 1
                    continue
                try:
                    mid = await self.send(a)
                except Exception as e:  # noqa: BLE001
                    await asyncio.to_thread(self.db.gainer_failed, a["id"], f"{type(e).__name__}: {e}", max_attempts, now)
                    out["failed"] += 1
                else:  # only now, after Discord confirmed the message, is the alert marked delivered
                    await asyncio.to_thread(self.db.gainer_sent, a["id"], mid, now)
                    out["sent"] += 1
            return out

    # ------------------------------------------------------------------- loops
    def reschedule(self) -> None:
        """Called by /reload after the config swap: a sleeping poll loop re-reads self.g.poll_interval now (no new task)."""
        self._wake.set()

    async def _nap(self, delay: float, normal: bool) -> None:
        """Sleep `delay` s. Woken by reschedule(): a normal wait is re-measured against the NEW interval; a backoff wait is kept."""
        start = time.monotonic()
        remaining = delay
        while remaining > 0:
            self._wake.clear()
            sleeper, waiter = asyncio.ensure_future(self.sleep(remaining)), asyncio.ensure_future(self._wake.wait())
            try:
                done, _ = await asyncio.wait({sleeper, waiter}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for t in (sleeper, waiter):
                    t.cancel()
            if sleeper in done:
                sleeper.result()  # re-raise what the sleep raised (e.g. cancellation)
                return
            elapsed = time.monotonic() - start
            remaining = (self.g.poll_interval if normal else delay) - elapsed

    async def _loop(self) -> None:
        while True:
            delay = base = self.g.poll_interval
            try:
                res = await self.run_cycle()
                await self.deliver()
                if res is not None:
                    if res.error:
                        fails = int(self.db.get_setting("gainers.failures", "1") or 1)
                        delay = max(min(self.g.poll_interval * 2 ** min(fails, 5), 600),
                                    float(self.db.get_setting("gainers.retry_after", "0") or 0))
                    elif res.skipped:
                        delay = max(delay, 60)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("Gainers loop crashed; continuing")
            await self._nap(delay, delay == base)

    async def _retry_loop(self) -> None:
        while True:
            try:
                await self.deliver()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("Gainers retry loop crashed; continuing")
            await self.sleep(15)

    def start(self) -> None:
        loop = asyncio.get_running_loop()
        self._tasks = [loop.create_task(self._loop(), name="gainers"), loop.create_task(self._retry_loop(), name="gainers-retry")]

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks = []

    # -------------------------------------------------------- command helpers
    async def check_symbol(self, symbol: str) -> tuple[Evaluation | None, str | None, dict | None]:
        """(evaluation, suppression reason, error) for /gainers check. Read-only: stores nothing."""
        now = self.clock()
        quotes = await self.provider.quotes([symbol])
        q = quotes.get(symbol)
        if q is None:
            return None, None, None
        ev = await asyncio.to_thread(self.evaluate, q, now, False)
        why = None
        if ev.status == "alert":
            why = await asyncio.to_thread(self.db.alert_suppressed, symbol, now, self.g.cooldown_seconds, ev.ref_ts,
                                          self.g.tolerance_seconds)
        return ev, why, None
