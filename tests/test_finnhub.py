"""Finnhub provider tests. IMPORTANT: they run the real HTTP client against a LOCAL MOCK of Finnhub (written from the
documented response shapes). They prove the client handles those shapes and failure modes; they do not prove Finnhub's
live behaviour or which endpoints your plan allows - use `python bot.py --check-finnhub` for that."""
import asyncio
import json
import logging
import time
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from urllib.parse import parse_qs, urlsplit

from gainers.monitor import GainersMonitor
from gainers.providers import (FinnhubProvider, Mover, ProviderError, RateBudget, parse_candles, parse_quote)
from news.fetch import HttpFetcher
from tests.helpers import tmpdb
from tests.test_gainers import Clock, FakeProvider, H, T0, gcfg, nosleep
from tests.test_resilience import LocalServer

KEY = "SECRETTOKEN123"
NOW_TS = int(time.time())


def jb(x):
    return json.dumps(x).encode()


def quote_doc(c, pc=None, t=None, dp="auto"):
    pc = pc if pc is not None else c
    return {"c": c, "d": round(c - pc, 4), "dp": (round((c - pc) / pc * 100, 4) if dp == "auto" else dp), "h": c, "l": c,
            "o": pc, "pc": pc, "t": NOW_TS if t is None else t}


ZERO = {"c": 0, "d": None, "dp": None, "h": 0, "l": 0, "o": 0, "pc": 0, "t": 0}  # what Finnhub returns for unknown symbols


class Mock:
    """Local stand-in for finnhub.io/api/v1."""

    def __init__(self, srv):
        self.srv, self.log, self.quotes, self.profiles = srv, [], {}, {}
        self.candles = {"s": "no_data"}
        r = srv.routes

        def guarded(fn):
            def route(h, n):
                self.log.append((h.path, dict(h.headers)))
                if h.headers.get("X-Finnhub-Token") != KEY:
                    return h.reply(401, jb({"error": "Invalid API key."}))
                return fn(h, n, parse_qs(urlsplit(h.path).query))
            return route

        r["/api/v1/quote"] = guarded(lambda h, n, q: h.reply(200, jb(self.quotes.get(q["symbol"][0], ZERO))))
        r["/api/v1/stock/profile2"] = guarded(lambda h, n, q: h.reply(200, jb(self.profiles.get(q["symbol"][0], {}))))
        r["/api/v1/stock/candle"] = guarded(lambda h, n, q: h.reply(200, jb(self.candles)))
        r["/api/v1/search"] = guarded(lambda h, n, q: h.reply(200, jb({"count": 1, "result": [
            {"description": "APPLE INC", "displaySymbol": "AAPL", "symbol": "AAPL", "type": "Common Stock"}]})))

    def hits(self, endpoint):
        return sum(1 for p, _ in self.log if urlsplit(p).path.endswith(endpoint))


def fetcher(**kw):
    sleeps = kw.pop("sleeps", [])

    async def sleep(d):
        sleeps.append(d)

    return HttpFetcher("TestBot/1.0 (+t@real.org)", timeout=kw.pop("timeout", 1), total_timeout=kw.pop("total", 3), retries=kw.pop("retries", 3),
                       sleep=sleep, default_min_interval=0, host_min_interval={}, rng=lambda: 0.5, **kw)


def provider(s, key=KEY, **kw):
    return FinnhubProvider(kw.pop("fetcher", None) or fetcher(), key, base_url=f"{s.url}/api/v1", **kw)


class Quotes(unittest.IsolatedAsyncioTestCase):
    async def test_latest_quote_and_secret_handling(self):
        with LocalServer() as s:
            m = Mock(s.srv)
            m.quotes["MU"] = quote_doc(111.24, pc=100)
            p = provider(s)
            q = await p.quote("mu")
            self.assertEqual((q.symbol, q.price, q.prev_close), ("MU", Decimal("111.24"), Decimal("100")))
            self.assertEqual(q.daily_pct, Decimal("11.24"))
            self.assertAlmostEqual((datetime.now(timezone.utc) - q.ts).total_seconds(), 0, delta=30)
            path, hdrs = m.log[0]
            self.assertNotIn(KEY, path)  # the key never appears in a URL (which could be logged)
            self.assertEqual(hdrs["X-Finnhub-Token"], KEY)
            self.assertEqual(p.stats.newest_quote_ts, q.ts)
            self.assertNotIn(KEY, repr(p.status()))

    async def test_daily_pct_falls_back_to_previous_close(self):
        q = parse_quote("X", quote_doc(110, pc=100, dp=None))
        self.assertEqual(q.daily_pct, Decimal("10"))
        self.assertIsNone(parse_quote("X", {"c": 5, "t": NOW_TS}).daily_pct)

    async def test_invalid_ticker_and_missing_data(self):
        with LocalServer() as s:
            m = Mock(s.srv)
            m.quotes["AAPL"] = quote_doc(200, 198)
            p = provider(s)
            self.assertIsNone(await p.quote("ZZZZNOTREAL"))  # all-zero document = no data, not a price of 0
            self.assertEqual(list(await p.quotes(["ZZZZNOTREAL", "AAPL", "bad symbol!", "AAPL"])), ["AAPL"])
            self.assertEqual(m.hits("/quote"), 2)  # invalid text never sent; duplicate symbol requested once
        for bad in (None, [], {}, {"c": "abc", "t": 5}, {"c": -1, "t": 5}, {"c": 5, "t": 0}, {"c": 5, "t": "x"}, {"c": float("nan"), "t": 5}, {"c": 5, "t": 10**20}):
            self.assertIsNone(parse_quote("X", bad), bad)

    async def test_stale_quote_keeps_its_own_timestamp(self):
        with LocalServer() as s:
            m = Mock(s.srv)
            old = int((datetime.now(timezone.utc) - timedelta(days=1)).timestamp())
            m.quotes["MU"] = quote_doc(100, 100, t=old)
            q = await provider(s).quote("MU")
            self.assertGreater((datetime.now(timezone.utc) - q.ts).total_seconds(), 80000)  # callers judge freshness

    async def test_cache_and_inflight_deduplication(self):
        with LocalServer() as s:
            m = Mock(s.srv)
            m.quotes["MU"] = quote_doc(100, 99)
            p = provider(s, quote_ttl=30)
            await asyncio.gather(*(p.quote("MU") for _ in range(6)))  # concurrent identical requests share one call
            self.assertEqual(m.hits("/quote"), 1)
            await p.quote("MU")
            self.assertEqual(m.hits("/quote"), 1)  # served from the cache
            p2 = provider(s, quote_ttl=0)
            await p2.quote("MU")
            await p2.quote("MU")
            self.assertEqual(m.hits("/quote"), 3)  # ttl=0: always refetch


class Errors(unittest.IsolatedAsyncioTestCase):
    async def test_invalid_api_key(self):
        with LocalServer() as s:
            Mock(s.srv)
            p = provider(s, key="WRONGKEY")
            with self.assertRaises(ProviderError) as cm:
                await p.quote("AAPL")
            self.assertEqual((cm.exception.category, cm.exception.status), ("auth", 401))
            self.assertIn("FINNHUB_API_KEY", str(cm.exception))
            self.assertNotIn("WRONGKEY", str(cm.exception))
            with self.assertRaises(ProviderError):
                await p.quotes(["AAPL", "MSFT"])  # auth failure: stop immediately, do not hammer the API
            self.assertEqual((p.stats.errors["auth"], p.stats.endpoints["/quote"]), (2, "auth"))

    async def test_premium_endpoint_reports_plan_not_failure(self):
        with LocalServer() as s:
            Mock(s.srv)
            s.srv.routes["/api/v1/stock/candle"] = lambda h, n: h.reply(403, jb({"error": "You don't have access to this resource."}))
            p = provider(s)
            with self.assertRaises(ProviderError) as cm:
                await p.candles("AAPL", "1", datetime.now(timezone.utc) - timedelta(hours=1), datetime.now(timezone.utc))
            self.assertEqual((cm.exception.category, cm.exception.status), ("plan", 403))
            self.assertIn("not available on your Finnhub plan", str(cm.exception))
            self.assertEqual(p.stats.endpoints["/stock/candle"], "plan")

    async def test_rate_limit_retry_after_and_counters(self):
        with LocalServer() as s:
            m = Mock(s.srv)
            m.quotes["MU"] = quote_doc(100, 100)
            s.srv.routes["/api/v1/quote"] = lambda h, n: (h.reply(429, b"", {"Retry-After": "1"}) if n == 1 else h.reply(200, jb(m.quotes["MU"])))
            sleeps = []
            p = provider(s, fetcher=fetcher(sleeps=sleeps))
            self.assertIsNotNone(await p.quote("MU"))
            self.assertIn(1.0, sleeps)  # Retry-After honoured by the fetch layer
            s.srv.routes["/api/v1/quote"] = lambda h, n: h.reply(429, b"", {"Retry-After": "300"})
            p2 = provider(s)
            with self.assertRaises(ProviderError) as cm:
                await p2.quote("AAPL")
            self.assertEqual((cm.exception.category, cm.exception.retry_after, p2.stats.rate_limit_hits), ("rate_limited", 300.0, 1))

    async def test_timeout(self):
        with LocalServer() as s:
            s.srv.routes["/api/v1/quote"] = lambda h, n: (time.sleep(1.5), h.reply(200, jb(ZERO)))
            p = provider(s, fetcher=HttpFetcher("T/1 (+t@r.org)", timeout=0.3, total_timeout=0.6, retries=1, default_min_interval=0, host_min_interval={}))
            with self.assertRaises(ProviderError) as cm:
                await p.quote("AAPL")
            self.assertEqual(cm.exception.category, "timeout")
            self.assertEqual(p.stats.errors.get("timeout"), 1)

    async def test_api_error_json_and_malformed_body(self):
        with LocalServer() as s:
            s.srv.routes["/api/v1/quote"] = lambda h, n: h.reply(200, jb({"error": "Symbol not supported"}))
            s.srv.routes["/api/v1/stock/profile2"] = lambda h, n: h.reply(200, b"<html>maintenance</html>")
            p = provider(s)
            with self.assertRaises(ProviderError) as cm:
                await p.quote("AAPL")
            self.assertEqual(cm.exception.category, "error")
            with self.assertRaises(ProviderError) as cm:
                await p.profile("AAPL")
            self.assertEqual(cm.exception.category, "malformed")

    async def test_partial_failures(self):
        with LocalServer() as s:
            m = Mock(s.srv)
            m.quotes["AAPL"] = quote_doc(200, 198)
            good = s.srv.routes["/api/v1/quote"]
            s.srv.routes["/api/v1/quote"] = lambda h, n: h.reply(500, b"oops") if "symbol=BAD" in h.path else good(h, n)
            p = provider(s)
            self.assertEqual(list(await p.quotes(["BAD", "AAPL"])), ["AAPL"])  # one bad symbol does not poison the rest
            with self.assertRaises(ProviderError) as cm:
                await provider(s).quotes(["BAD"])  # nothing usable: surface the error so monitors record a failure
            self.assertEqual(cm.exception.category, "http_5xx")

    async def test_secret_never_logged(self):
        with LocalServer() as s:
            Mock(s.srv)
            s.srv.routes["/api/v1/quote"] = lambda h, n: h.reply(500, b"x")
            with self.assertLogs(level=logging.DEBUG) as cap:
                logging.getLogger().debug("start")
                with self.assertRaises(ProviderError):
                    await provider(s).quote("AAPL")
            self.assertNotIn(KEY, "\n".join(cap.output))


class Candles(unittest.IsolatedAsyncioTestCase):
    async def test_intraday_and_historical_candles(self):
        t0 = 1_760_000_000
        doc = {"s": "ok", "t": [t0 + 120, t0, t0 + 60], "o": [3, 1, 2], "h": [3, 1, 2], "l": [3, 1, 2], "c": [3.5, 1.5, 2.5], "v": [30, 10, 20]}
        with LocalServer() as s:
            m = Mock(s.srv)
            m.candles = doc
            p = provider(s)
            end = datetime.fromtimestamp(t0 + 3600, tz=timezone.utc)
            intraday = await p.candles("mu", "1", end - timedelta(hours=1), end)
            self.assertEqual([c.close for c in intraday], [Decimal("1.5"), Decimal("2.5"), Decimal("3.5")])  # ascending
            self.assertEqual(intraday[0].volume, 10)
            qs = parse_qs(urlsplit(m.log[0][0]).query)
            self.assertEqual((qs["symbol"], qs["resolution"], qs["from"], qs["to"]), (["MU"], ["1"], [str(t0)], [str(t0 + 3600)]))
            m.candles = {"s": "no_data"}
            self.assertEqual(await p.candles("MU", "D", end - timedelta(days=30), end), [])  # historical, no data
            with self.assertRaises(ProviderError) as cm:
                await p.candles("bad symbol", "1", end, end)
            self.assertEqual(cm.exception.category, "invalid_symbol")

    def test_candle_validation(self):
        for bad in (None, {"s": "error"}, {"s": "ok", "t": [1], "o": [1], "h": [1], "l": [1]}, {"s": "ok", "t": [1, 2], "o": [1], "h": [1], "l": [1], "c": [1]}):
            with self.assertRaises(ProviderError, msg=bad):
                parse_candles(bad)
        got = parse_candles({"s": "ok", "t": [10, 20, 30], "o": [1, 0, 3], "h": [1, 1, 3], "l": [1, 1, 3], "c": [1, 1, "x"], "v": [1, 2, 3]})
        self.assertEqual(len(got), 1)  # bars with zero/invalid prices are dropped, not trusted


class Metadata(unittest.IsolatedAsyncioTestCase):
    async def test_profile_search_and_persistent_cache(self):
        with LocalServer() as s:
            m = Mock(s.srv)
            m.profiles["MU"] = {"name": "Micron Technology Inc", "exchange": "NASDAQ NMS - GLOBAL MARKET", "finnhubIndustry": "Semiconductors",
                                "currency": "USD", "country": "US", "marketCapitalization": 1}
            db, path = tmpdb()
            p = provider(s, store=db)
            prof = await p.profile("MU")
            self.assertEqual((prof["name"], prof["industry"], prof["currency"]), ("Micron Technology Inc", "Semiconductors", "USD"))
            info = await p.asset_info("MU")
            self.assertEqual((info.name, "NASDAQ" in info.exchange), ("Micron Technology Inc", True))
            self.assertEqual(m.hits("/profile2"), 1)
            p2 = provider(s, store=db)  # new process, same database: no new request
            self.assertEqual((await p2.profile("MU"))["industry"], "Semiconductors")
            self.assertEqual(m.hits("/profile2"), 1)
            self.assertIsNone(await p2.profile("NOPE"))  # {} = unknown company
            self.assertIsNone(await p2.asset_info("NOPE"))
            self.assertEqual((await p2.search("apple"))[0]["symbol"], "AAPL")

    async def test_probe_reports_plan_availability(self):
        with LocalServer() as s:
            m = Mock(s.srv)
            m.quotes["AAPL"] = quote_doc(200, 198)
            m.profiles["AAPL"] = {"name": "Apple", "finnhubIndustry": "Technology"}
            s.srv.routes["/api/v1/stock/candle"] = lambda h, n: h.reply(403, jb({"error": "no access"}))
            res = await provider(s).probe("AAPL")
            self.assertEqual(res, {"/quote": "ok", "/stock/profile2": "ok", "/search": "ok", "/stock/candle": "plan"})
        with LocalServer() as s:
            Mock(s.srv)
            self.assertEqual(set((await provider(s, key="bad").probe()).values()), {"auth"})

    async def test_top_gainers_is_explicitly_unsupported(self):
        with LocalServer() as s:
            with self.assertRaises(ProviderError) as cm:
                await provider(s).top_gainers(10)
            self.assertEqual(cm.exception.category, "unsupported")


class Budget(unittest.IsolatedAsyncioTestCase):
    async def test_sliding_window(self):
        t = [0.0]
        waits = []

        async def sleep(d):
            waits.append(d)
            t[0] += d

        b = RateBudget(3, clock=lambda: t[0], sleep=sleep)
        self.assertEqual([await b.acquire(0.5) for _ in range(3)], [True] * 3)
        self.assertFalse(await b.acquire(0.5))  # would have to wait ~60s: gives up instead of blocking
        self.assertTrue(await b.acquire(100))  # allowed to wait: sleeps until the oldest call leaves the window
        self.assertGreater(sum(waits), 59)

    async def test_provider_defers_instead_of_exceeding_budget(self):
        with LocalServer() as s:
            m = Mock(s.srv)
            for sym in "ABCDE":
                m.quotes[sym] = quote_doc(10, 10)
            t = [0.0]

            async def sleep(_):
                t[0] += 100

            p = provider(s, budget=RateBudget(2, clock=lambda: t[0], sleep=lambda d: asyncio.sleep(0)), max_wait=0.1)
            got = await p.quotes(list("ABCDE"))
            self.assertEqual((len(got), m.hits("/quote"), p.stats.deferred), (2, 2, 1))  # no exception, no overrun


class Integration(unittest.IsolatedAsyncioTestCase):
    async def test_stale_finnhub_quote_never_triggers_risk_or_gainer_logic(self):
        from tests.test_risk import MU, RH
        with LocalServer() as s:
            m = Mock(s.srv)
            old = int((datetime.now(timezone.utc) - timedelta(hours=2)).timestamp())
            m.quotes["MU"] = quote_doc(150, 100, t=old)
            h = RH()
            h.mon.provider = provider(s)
            await h.load(MU())
            r = await h.tick(None)
            self.assertEqual((h.alerts(), h.db.risk_state("default:MU")["status"]), ([], "no_price"))


class FinnhubLike(FakeProvider):
    """A provider without a movers endpoint (like Finnhub): the monitor must fall back to scanning a universe."""
    supports_top_gainers = False

    def __init__(self, clock):
        super().__init__(clock)
        self.requested = []

    async def top_gainers(self, limit):
        raise AssertionError("must not be called")

    async def quotes(self, symbols):
        self.requested.append(list(symbols))
        return await super().quotes(symbols)


class UniverseScan(unittest.IsolatedAsyncioTestCase):
    def make(self, universe, **kw):
        import os, tempfile
        path = os.path.join(tempfile.mkdtemp(), "universe.txt")
        with open(path, "w") as fh:
            fh.write("\n".join(universe) + "\n# comment line\n")
        h = H(universe_file=path, scan_per_cycle=2, window_seconds=60, tolerance_seconds=45, spike_pct=Decimal("1"), **kw)
        h.prov = FinnhubLike(h.clock)
        h.mon.provider = h.prov
        h.mon.universe_file = path
        return h

    async def test_round_robin_scan_discovers_and_alerts_on_one_percent_per_minute(self):
        h = self.make(["AAA", "BBB", "CCC", "DDD"])
        for sym, price in (("AAA", "20"), ("BBB", "20"), ("CCC", "20"), ("DDD", "20")):
            h.prov.prices[sym] = Decimal(price)
        await h.tick(0)
        n0 = len(h.prov.requested)
        await h.tick(30)
        # each cycle: first call = the next universe slice (2 symbols), then the monitored set; slices rotate through all 4
        self.assertEqual((set(h.prov.requested[0]), set(h.prov.requested[n0])), ({"AAA", "BBB"}, {"CCC", "DDD"}))
        h.prov.prices["AAA"] = Decimal("20.20")  # +1% in 60s
        await h.tick(60)
        await h.tick(90)
        await h.tick(120)
        self.assertEqual([a["symbol"] for a in h.alerts()], ["AAA"])

    async def test_volume_filter_is_skipped_when_provider_has_no_volume(self):
        h = self.make(["AAA"], min_prev_day_volume=1_000_000)
        h.prov.prices["AAA"] = Decimal("20")
        h.prov.info = type(h.prov.info)("Finnhub", True, "x", "", has_volume=False)
        await h.tick(0, "20", "AAA")
        await h.tick(60, "20.30", "AAA")
        self.assertEqual(len(h.alerts()), 1)  # would be filtered out forever if the missing volume were enforced


if __name__ == "__main__":
    unittest.main()
