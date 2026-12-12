"""Market-data provider interface + Finnhub implementation.

STATUS: Finnhub endpoints, parameters and field names below come from my knowledge of https://finnhub.io/docs/api and
could NOT be verified live from the build sandbox (no network). They are exercised only against a local mock server in the
tests. Run `python bot.py --check-finnhub` with your key: it probes every endpoint and records which ones your plan allows.
Replace the provider by implementing `MarketDataProvider` and registering it in `build_provider`.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Protocol, Sequence

from ai.keys import KeyPool, parse_keys
from news.fetch import FetchError
from text import iso, utcnow

log = logging.getLogger("finnhub")

SYMBOL_RE = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")


class ProviderError(Exception):
    """category: auth | rate_limited | timeout | connection | malformed | http_5xx | http_4xx | error"""

    def __init__(self, message: str, category: str = "error", status: int | None = None,
                 retry_after: float | None = None):
        super().__init__(message)
        self.category, self.status, self.retry_after = category, status, retry_after


@dataclass(frozen=True)
class Mover:
    symbol: str
    price: Decimal | None
    daily_pct: Decimal | None


@dataclass(frozen=True)
class Quote:
    symbol: str
    price: Decimal
    ts: datetime  # timestamp of the trade/quote itself (UTC), NOT the time we fetched it
    daily_pct: Decimal | None = None
    volume: int | None = None
    prev_volume: int | None = None
    prev_close: Decimal | None = None


@dataclass(frozen=True)
class ProviderInfo:
    name: str
    realtime: bool
    freshness: str  # human label shown in Discord
    volume_note: str = ""
    has_volume: bool = True  # False when the source's quote carries no volume (volume filters are then skipped)


@dataclass(frozen=True)
class AssetInfo:
    name: str | None = None
    exchange: str | None = None


class MarketDataProvider(Protocol):
    info: ProviderInfo

    async def top_gainers(self, limit: int) -> list[Mover]: ...
    async def quotes(self, symbols: list[str]) -> dict[str, Quote]: ...
    async def asset_info(self, symbol: str) -> AssetInfo | None: ...


def to_decimal(x) -> Decimal | None:
    """Positive-or-zero finite Decimal from JSON number/str; None if unusable (never via float arithmetic)."""
    if x is None or isinstance(x, bool):
        return None
    try:
        d = Decimal(str(x))
    except InvalidOperation:
        return None
    return d if d.is_finite() else None


_FRAC = re.compile(r"(\.\d{6})\d+")


def parse_ts(s) -> datetime | None:
    if not isinstance(s, str):
        return None
    try:
        dt = datetime.fromisoformat(_FRAC.sub(r"\1", s.strip()).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


@dataclass(frozen=True)
class Candle:
    ts: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int | None


class RateBudget:
    """Sliding-window limiter (calls per minute). `acquire` gives up instead of blocking longer than `max_wait`."""

    def __init__(self, per_minute: int, clock=time.monotonic, sleep=asyncio.sleep):
        self.per_minute, self.clock, self.sleep = max(1, per_minute), clock, sleep
        self._calls: deque[float] = deque()

    async def acquire(self, max_wait: float = 5.0) -> bool:
        waited = 0.0
        while True:
            now = self.clock()
            while self._calls and now - self._calls[0] >= 60:
                self._calls.popleft()
            if len(self._calls) < self.per_minute:
                self._calls.append(now)
                return True
            wait = 60 - (now - self._calls[0]) + 0.01
            if waited + wait > max_wait:
                return False
            await self.sleep(wait)
            waited += wait

    def used(self) -> int:
        now = self.clock()
        return sum(1 for c in self._calls if now - c < 60)


@dataclass
class ApiStats:
    calls: int = 0
    ok: int = 0
    deferred: int = 0  # requests skipped because the per-minute budget was exhausted
    rate_limit_hits: int = 0
    errors: dict = field(default_factory=dict)  # category -> count
    last_request_at: datetime | None = None
    last_success_at: datetime | None = None
    last_error: str | None = None
    last_error_at: datetime | None = None
    newest_quote_ts: datetime | None = None
    endpoints: dict = field(default_factory=dict)  # endpoint -> ok | plan | auth | error


def parse_quote(symbol: str, doc, now: datetime | None = None) -> Quote | None:
    """Finnhub /quote -> Quote. Unknown symbols come back as all zeros (c=0, t=0): treated as 'no data'."""
    if not isinstance(doc, dict):
        return None
    price, t = to_decimal(doc.get("c")), doc.get("t")
    if price is None or price <= 0 or isinstance(t, bool) or not isinstance(t, (int, float)) or t <= 0:
        return None
    try:
        ts = datetime.fromtimestamp(t, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None
    pc, dp = to_decimal(doc.get("pc")), to_decimal(doc.get("dp"))
    prev = pc if pc is not None and pc > 0 else None
    daily = dp if dp is not None else ((price - prev) / prev * 100 if prev else None)
    return Quote(symbol.upper(), price, ts, daily, None, None, prev)


def parse_candles(doc) -> list[Candle]:
    if not isinstance(doc, dict):
        raise ProviderError("candle response was not an object", "malformed")
    status = doc.get("s")
    if status == "no_data":
        return []
    if status != "ok":
        raise ProviderError(f"candle response status {status!r}", "malformed")
    cols = {k: doc.get(k) for k in ("t", "o", "h", "l", "c")}
    if not all(isinstance(v, list) for v in cols.values()) or len({len(v) for v in cols.values()}) != 1:
        raise ProviderError("candle arrays missing or of unequal length", "malformed")
    vols = doc.get("v") if isinstance(doc.get("v"), list) and len(doc["v"]) == len(cols["t"]) else [None] * len(cols["t"])
    out = []
    for t, o, h, l, c, v in zip(cols["t"], cols["o"], cols["h"], cols["l"], cols["c"], vols):
        dec = [to_decimal(x) for x in (o, h, l, c)]
        if isinstance(t, bool) or not isinstance(t, (int, float)) or t <= 0 or any(x is None or x <= 0 for x in dec):
            continue  # skip a malformed bar rather than trusting it
        out.append(Candle(datetime.fromtimestamp(t, tz=timezone.utc), *dec,
                          int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0 else None))
    return sorted(out, key=lambda c: c.ts)


class FinnhubProvider:
    """Finnhub REST client: API key in a header (never in URLs/logs), per-minute budget, in-flight de-duplication,
    short quote cache, persistent profile cache, validated responses and categorised errors."""

    supports_top_gainers = False  # no market-wide movers endpoint: discovery uses a rate-limited universe scan

    def __init__(self, fetcher, api_key: "str | Sequence[str]", *, base_url: str = "https://finnhub.io/api/v1", calls_per_minute: int = 50,
                 quote_ttl: float = 10.0, max_wait: float = 5.0, delayed: bool = False, store=None,
                 profile_ttl: float = 30 * 86400, clock=utcnow, budget: RateBudget | None = None):
        # One key (str) behaves exactly as before. Several keys: when one is rejected (401) or rate-limited (429) the next one
        # is used automatically, and each key gets its OWN per-minute budget (Finnhub's limits are per key).
        keys = parse_keys(api_key) if isinstance(api_key, str) else tuple(api_key)
        self.keys = KeyPool(keys, keep_one=True)  # never parks the last usable key: a lone key keeps being tried
        self.fetcher, self.base = fetcher, base_url.rstrip("/")
        self.quote_ttl, self.max_wait, self.profile_ttl, self.store, self.clock = quote_ttl, max_wait, profile_ttl, store, clock
        self.budget = budget or RateBudget(calls_per_minute)  # key #1's budget (kept as an attribute for compatibility)
        self._budgets = [self.budget] + [RateBudget(calls_per_minute) for _ in range(len(keys) - 1)]
        host = self.base.split("//")[-1].split("/")[0]
        if hasattr(fetcher, "host_min_interval"):
            fetcher.host_min_interval.setdefault(host, 0.05)  # the per-minute budget is the real limiter
        self.stats = ApiStats()
        self._inflight: dict = {}
        self._quotes: dict[str, tuple[float, Quote | None]] = {}
        self._profiles: dict[str, tuple[float, dict | None]] = {}
        self.info = ProviderInfo(
            "Finnhub", not delayed,
            ("Delayed (per your FINNHUB_DELAYED setting)" if delayed else
             "Real-time for US stocks per Finnhub's documentation (confirm your plan; each quote carries its own timestamp)"),
            "", has_volume=False)

    # -------------------------------------------------------------- transport
    async def _get(self, endpoint: str, params: dict):
        key = (endpoint, tuple(sorted(params.items())))
        if key in self._inflight:  # identical request already running: share its result
            return await asyncio.shield(self._inflight[key])
        fut = asyncio.get_running_loop().create_future()
        self._inflight[key] = fut
        try:
            res = await self._request(endpoint, params)
        except BaseException as e:
            fut.set_exception(e)
            fut.exception()  # mark retrieved so asyncio does not warn when nobody else awaited it
            raise
        else:
            fut.set_result(res)
            return res
        finally:
            self._inflight.pop(key, None)

    async def _acquire(self, tried: set[int]) -> int | None:
        """Index of a usable key with budget left (None = every usable key is out of per-minute budget)."""
        order = self.keys.available(exclude=tried)
        for i in order:  # prefer a key that has budget right now
            if await self._budgets[i].acquire(0):
                return i
        if order and await self._budgets[order[0]].acquire(self.max_wait):  # all busy: wait briefly on the preferred key
            return order[0]
        return None

    async def _request(self, endpoint: str, params: dict):
        st = self.stats
        from urllib.parse import urlencode
        url = f"{self.base}{endpoint}?{urlencode(params)}"
        tried: set[int] = set()
        while True:
            i = await self._acquire(tried)
            if i is None:
                st.deferred += 1
                raise ProviderError("per-minute request budget exhausted; deferred", "budget")
            tried.add(i)
            more = bool(self.keys.available(exclude=tried))  # another key could take over if this one fails
            st.calls += 1
            st.last_request_at = self.clock()
            try:
                res = await self.fetcher.fetch(url, accept="application/json", retry_rate_limited=not more,
                                               extra_headers={"X-Finnhub-Token": self.keys.secret(i)})
            except FetchError as e:
                cat = {401: "auth", 403: "plan"}.get(e.status, e.category)
                if cat == "rate_limited":
                    st.rate_limit_hits += 1
                msg = {"auth": "Finnhub rejected the API key (HTTP 401): check FINNHUB_API_KEY",
                       "plan": f"{endpoint} is not available on your Finnhub plan (HTTP 403)"}.get(cat, str(e))
                self._fail(endpoint, msg, cat)
                if cat in ("auth", "rate_limited") and len(self.keys) > 1:
                    self.keys.cool(i, 3600 if cat == "auth" else min(e.retry_after or 60.0, 3600.0),
                                   "rejected" if cat == "auth" else "rate limited")
                    if more:
                        log.warning("Finnhub %s %s; switching to the next key", self.keys.label(i),
                                    "was rejected" if cat == "auth" else "is rate-limited")
                        continue
                raise ProviderError(msg, cat, e.status, e.retry_after) from None
            break
        try:
            doc = json.loads(res.body)
        except ValueError:
            self._fail(endpoint, "response was not valid JSON", "malformed")
            raise ProviderError("response was not valid JSON", "malformed", res.status) from None
        if isinstance(doc, dict) and isinstance(doc.get("error"), str):
            self._fail(endpoint, doc["error"][:200], "error")
            raise ProviderError(f"Finnhub error: {doc['error'][:200]}", "error", res.status)
        st.ok += 1
        st.last_success_at = self.clock()
        st.endpoints[endpoint] = "ok"
        return doc

    def _fail(self, endpoint: str, msg: str, cat: str) -> None:
        st = self.stats
        st.errors[cat] = st.errors.get(cat, 0) + 1
        st.last_error, st.last_error_at = f"[{cat}] {endpoint}: {msg}"[:300], self.clock()
        if cat in ("auth", "plan"):
            st.endpoints[endpoint] = cat
        elif endpoint not in st.endpoints:
            st.endpoints[endpoint] = "error"

    # ----------------------------------------------------------------- quotes
    async def quote(self, symbol: str) -> Quote | None:
        sym = symbol.upper()
        hit = self._quotes.get(sym)
        if hit and time.monotonic() - hit[0] < self.quote_ttl:
            return hit[1]
        doc = await self._get("/quote", {"symbol": sym})
        q = parse_quote(sym, doc)
        self._quotes[sym] = (time.monotonic(), q)
        if q and (self.stats.newest_quote_ts is None or q.ts > self.stats.newest_quote_ts):
            self.stats.newest_quote_ts = q.ts
        return q

    async def quotes(self, symbols: list[str]) -> dict[str, Quote]:
        """One /quote call per distinct symbol (cached, de-duplicated, budgeted). Symbols without usable data are omitted;
        transient errors raise only if NOTHING could be fetched."""
        out: dict[str, Quote] = {}
        first_error: ProviderError | None = None
        for sym in dict.fromkeys(s.upper() for s in symbols if SYMBOL_RE.match(s.upper())):
            try:
                q = await self.quote(sym)
            except ProviderError as e:
                if e.category == "budget":
                    break  # stop for this cycle; remaining symbols are simply not refreshed
                first_error = first_error or e
                if e.category in ("auth", "plan", "rate_limited"):
                    break
                continue
            if q:
                out[sym] = q
        if not out and first_error:
            raise first_error
        return out

    # --------------------------------------------------------------- metadata
    async def profile(self, symbol: str) -> dict | None:
        """Normalised /stock/profile2 (name, exchange, industry, currency, country). Cached in memory and in SQLite."""
        sym = symbol.upper()
        hit = self._profiles.get(sym)
        if hit and time.monotonic() - hit[0] < self.profile_ttl:
            return hit[1]
        if self.store is not None:
            stored = await asyncio.to_thread(self.store.get_profile, sym, self.profile_ttl)
            if stored:
                self._profiles[sym] = (time.monotonic(), stored)
                return stored
        doc = await self._get("/stock/profile2", {"symbol": sym})
        prof = None
        if isinstance(doc, dict) and doc:  # an unknown symbol returns {}
            prof = {"name": doc.get("name") if isinstance(doc.get("name"), str) else None,
                    "exchange": doc.get("exchange") if isinstance(doc.get("exchange"), str) else None,
                    "industry": doc.get("finnhubIndustry") if isinstance(doc.get("finnhubIndustry"), str) else None,
                    "currency": doc.get("currency") if isinstance(doc.get("currency"), str) else None,
                    "country": doc.get("country") if isinstance(doc.get("country"), str) else None}
            if not any(prof.values()):
                prof = None
        self._profiles[sym] = (time.monotonic(), prof)
        if prof and self.store is not None:
            await asyncio.to_thread(self.store.save_profile, sym, prof)
        return prof

    async def asset_info(self, symbol: str) -> AssetInfo | None:
        try:
            p = await self.profile(symbol)
        except ProviderError:
            return None  # decoration only
        return AssetInfo(p.get("name"), p.get("exchange")) if p else None

    async def search(self, query: str) -> list[dict]:
        doc = await self._get("/search", {"q": query})
        rows = doc.get("result") if isinstance(doc, dict) else None
        if not isinstance(rows, list):
            raise ProviderError("search response missing 'result' list", "malformed")
        return [{"symbol": r.get("symbol"), "description": r.get("description"), "type": r.get("type")}
                for r in rows if isinstance(r, dict) and isinstance(r.get("symbol"), str)]

    async def candles(self, symbol: str, resolution: str, start: datetime, end: datetime) -> list[Candle]:
        """OHLCV bars via /stock/candle (resolution: 1, 5, 15, 30, 60, D, W, M). Often a PREMIUM endpoint: a 403 is
        reported as category 'plan'."""
        if not SYMBOL_RE.match(symbol.upper()):
            raise ProviderError(f"invalid symbol {symbol!r}", "invalid_symbol")
        doc = await self._get("/stock/candle", {"symbol": symbol.upper(), "resolution": resolution,
                                                "from": int(start.timestamp()), "to": int(end.timestamp())})
        return parse_candles(doc)

    async def top_gainers(self, limit: int) -> list[Mover]:
        raise ProviderError("Finnhub has no market-wide top-gainers endpoint (use the universe scan)", "unsupported")

    # ------------------------------------------------------------ diagnostics
    async def probe(self, sample: str = "AAPL") -> dict[str, str]:
        """Try each endpoint once and report ok / plan / auth / error (used by --check-finnhub and /api status)."""
        end = self.clock()
        checks = {"/quote": lambda: self.quote(sample), "/stock/profile2": lambda: self.profile(sample),
                  "/search": lambda: self.search(sample),
                  "/stock/candle": lambda: self.candles(sample, "1", end - timedelta(hours=2), end)}
        out = {}
        for ep, fn in checks.items():
            try:
                await fn()
                out[ep] = "ok"
            except ProviderError as e:
                out[ep] = e.category if e.category in ("auth", "plan", "rate_limited", "budget") else f"error ({e.category})"
        return out

    def status(self) -> dict:
        st = self.stats
        return {"calls": st.calls, "ok": st.ok, "deferred": st.deferred, "rate_limit_hits": st.rate_limit_hits,
                "errors": dict(st.errors), "budget_used_last_minute": sum(b.used() for b in self._budgets),
                "keys": self.keys.status(),
                "last_request_at": st.last_request_at, "last_success_at": st.last_success_at, "last_error": st.last_error,
                "last_error_at": st.last_error_at, "newest_quote_ts": st.newest_quote_ts, "endpoints": dict(st.endpoints)}


def build_provider(cfg, fetcher, store=None) -> MarketDataProvider:
    if cfg.gainers.provider == "finnhub":
        return FinnhubProvider(fetcher, cfg.finnhub_api_keys or cfg.finnhub_api_key, base_url=cfg.finnhub_base_url,
                               calls_per_minute=cfg.finnhub_calls_per_minute, delayed=cfg.finnhub_delayed,
                               quote_ttl=cfg.finnhub_quote_ttl, store=store)
    raise ValueError(f"unknown provider {cfg.gainers.provider!r}")
