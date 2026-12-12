import asyncio
import gzip
import json
import tempfile
import threading
import unittest
import zlib
from collections import Counter
from dataclasses import replace
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from database import MIGRATIONS, Database
from news.adapters import RssAdapter, SecAdapter
from news.feeds import FeedParseError, parse_feed_result
from news.fetch import FetchError, FetchResult, HttpFetcher, TransportError
from news.health import format_source_line, source_status
from news.sec import SecCikMap, parse_submissions
from scheduler import Scheduler
from tests.helpers import E, NOW, rss, tmpdb
from tests.test_core import GOOD
from tests.test_delivery_scheduler import FakeAdapter, cfg

ITEMS3 = [("Microsoft raises quarterly outlook on cloud strength", "https://cnbc.com/1", "Earnings beat"),
          ("Coca-Cola announces dividend increase", "https://cnbc.com/2", "Dividend news"),
          ("Microsoft to acquire AI startup in cash deal", "https://cnbc.com/3", "Acquisition")]
FULL = rss(ITEMS3)
HEAD = FULL[:FULL.index(b"<item>")]
_i1 = FULL.index(b"<item>")
_i2 = FULL.index(b"<item>", _i1 + 1)
_i3 = FULL.index(b"<item>", _i2 + 1)
TWO = FULL[:_i3]                                                       # exactly 2 complete items, then cut
TRUNC_TAG = TWO + b"<item><title>Coca-Cola third"                      # cut inside a tag/text
TRUNC_CDATA = TWO + b"<item><title><![CDATA[Microsoft thi"             # unclosed CDATA
AMP = rss([ITEMS3[0], ("AT&T results", "https://cnbc.com/9", "x"), ITEMS3[1]]).replace(b"<![CDATA[AT&T results]]>", b"AT&T results")
WIDE = {"max_article_age_hours": 24 * 365 * 5}
ATOM = (b'<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"><title>t</title>'
        b'<entry><title>Microsoft files <![CDATA[8-K]]></title><link rel="alternate" href="https://sec.gov/a"/>'
        b'<updated>2026-10-22T10:00:00Z</updated><summary type="html">&lt;b&gt;Item 2.02&lt;/b&gt; results</summary></entry></feed>')


async def nosleep(_):
    return None


class Parsing(unittest.TestCase):
    def test_valid_rss_and_atom(self):
        self.assertEqual(len(parse_feed_result(FULL, "CNBC").articles), 3)
        (a,) = parse_feed_result(ATOM, "SEC").articles
        self.assertEqual((a.headline, a.summary), ("Microsoft files 8-K", "Item 2.02 results"))
        self.assertEqual(a.published_at.isoformat(), "2026-10-22T10:00:00+00:00")

    def test_truncated_and_unclosed_cdata(self):
        for body in (TRUNC_TAG, TRUNC_CDATA, FULL[:-30]):
            with self.assertRaises(FeedParseError) as cm:
                parse_feed_result(body)
            self.assertEqual(cm.exception.category, "truncated", body[-30:])

    def test_html_block_page_and_empty_and_json(self):
        for body, cat in ((b"<!DOCTYPE html><html><body>Access Denied</body></html>", "html_block"),
                          (b"  \n<HTML><head></head></HTML>", "html_block"), (b"", "empty"), (b" \n ", "empty"),
                          (b'{"error": "blocked"}', "not_feed")):
            with self.assertRaises(FeedParseError) as cm:
                parse_feed_result(body)
            self.assertEqual(cm.exception.category, cat)
        with self.assertRaises(FeedParseError):  # html content-type with 200
            parse_feed_result(b"<p>nope</p>", content_type="text/html; charset=utf-8")

    def test_recovery_keeps_only_complete_entries_of_truncated_feed(self):
        for body in (TRUNC_TAG, TRUNC_CDATA):
            res = parse_feed_result(body, recover=True)
            self.assertTrue(res.recovered)
            self.assertEqual(res.category, "truncated")
            self.assertEqual([a.url for a in res.articles], ["https://cnbc.com/1", "https://cnbc.com/2"])

    def test_recovery_of_local_defect_and_nothing_recoverable(self):
        with self.assertRaises(FeedParseError) as cm:
            parse_feed_result(AMP)
        self.assertEqual(cm.exception.category, "malformed_xml")
        res = parse_feed_result(AMP, recover=True)
        self.assertEqual(sorted(a.url for a in res.articles), ["https://cnbc.com/1", "https://cnbc.com/2", "https://cnbc.com/9"])
        with self.assertRaises(FeedParseError):
            parse_feed_result(HEAD + b"<item><title>only partial", recover=True)

    def test_strict_parse_feed_still_raises(self):
        from news.feeds import parse_feed
        with self.assertRaises(FeedParseError):
            parse_feed(TRUNC_TAG)


class _H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def reply(self, status, body=b"", headers=None, declared=None):
        self.send_response(status)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body) if declared is None else declared))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?")[0]
        self.server.hits[path] += 1
        self.server.seen_headers.append(dict(self.headers))
        fn = self.server.routes.get(path)
        fn(self, self.server.hits[path]) if fn else self.reply(404)


class _QuietServer(ThreadingHTTPServer):
    def handle_error(self, request, client_address):  # client aborted on purpose in timeout tests
        pass


class LocalServer:
    def __enter__(self):
        self.srv = _QuietServer(("127.0.0.1", 0), _H)
        self.srv.daemon_threads = True
        self.srv.hits, self.srv.routes, self.srv.seen_headers = Counter(), {}, []
        threading.Thread(target=lambda: self.srv.serve_forever(poll_interval=0.02), daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        return self

    def __exit__(self, *a):
        self.srv.shutdown()
        self.srv.server_close()


def fetcher(**kw):
    sleeps = kw.pop("sleeps", [])

    async def sleep(d):
        sleeps.append(d)

    return HttpFetcher("TestBot/1.0 (+test@real.org)", timeout=1, total_timeout=3, backoff_base=1.0, sleep=sleep,
                       default_min_interval=0, host_min_interval={}, rng=lambda: 0.5, **kw)


class Http(unittest.IsolatedAsyncioTestCase):
    async def test_plain_gzip_deflate_and_large_body(self):
        big = rss([(f"Microsoft story {i}", f"https://cnbc.com/{i}", "x" * 200) for i in range(2000)])
        self.assertGreater(len(big), 400_000)  # far larger than one socket read chunk
        with LocalServer() as s:
            r = s.srv.routes
            r["/plain"] = lambda h, n: h.reply(200, FULL, {"Content-Type": "application/rss+xml"})
            r["/gzip"] = lambda h, n: h.reply(200, gzip.compress(FULL), {"Content-Encoding": "gzip"})
            r["/deflate"] = lambda h, n: h.reply(200, zlib.compress(FULL), {"Content-Encoding": "deflate"})
            r["/rawdeflate"] = lambda h, n: h.reply(200, zlib.compress(FULL)[2:-4], {"Content-Encoding": "deflate"})
            r["/big"] = lambda h, n: h.reply(200, gzip.compress(big), {"Content-Encoding": "gzip"})
            f = fetcher()
            for p in ("/plain", "/gzip", "/deflate", "/rawdeflate"):
                self.assertEqual((await f.fetch(s.url + p)).body, FULL, p)
            self.assertEqual((await f.fetch(s.url + "/big")).body, big)
            hdrs = s.srv.seen_headers[0]
            self.assertIn("TestBot/1.0", hdrs["User-Agent"])
            self.assertEqual(hdrs["Accept-Encoding"], "gzip, deflate")

    async def test_truncated_body_is_detected_retried_then_reported(self):
        with LocalServer() as s:
            s.srv.routes["/cut"] = lambda h, n: h.reply(200, FULL[:100], declared=len(FULL))
            sleeps = []
            with self.assertRaises(FetchError) as cm:
                await fetcher(sleeps=sleeps, retries=3).fetch(s.url + "/cut")
            self.assertEqual(cm.exception.category, "truncated")
            self.assertEqual(s.srv.hits["/cut"], 3)
            self.assertEqual(sleeps, [1.0, 2.0])  # exponential backoff (jitter fixed at x1.0 by rng=0.5)

    async def test_truncated_then_complete_succeeds(self):
        with LocalServer() as s:
            s.srv.routes["/f"] = lambda h, n: h.reply(200, FULL[:50], declared=len(FULL)) if n == 1 else h.reply(200, FULL)
            res = await fetcher().fetch(s.url + "/f")
            self.assertEqual((res.body, res.attempts), (FULL, 2))

    async def test_truncated_gzip_stream(self):
        gz = gzip.compress(FULL)
        with LocalServer() as s:
            s.srv.routes["/g"] = lambda h, n: h.reply(200, gz[: len(gz) // 2], {"Content-Encoding": "gzip"})
            with self.assertRaises(FetchError) as cm:
                await fetcher(retries=2).fetch(s.url + "/g")
            self.assertEqual(cm.exception.category, "truncated")

    async def test_status_handling(self):
        with LocalServer() as s:
            r = s.srv.routes
            r["/403"] = lambda h, n: h.reply(403, b"denied")
            r["/404"] = lambda h, n: h.reply(404)
            r["/500"] = lambda h, n: h.reply(500, b"oops")
            r["/500ok"] = lambda h, n: h.reply(500) if n < 3 else h.reply(200, FULL)
            r["/429"] = lambda h, n: h.reply(429, b"", {"Retry-After": "7"}) if n == 1 else h.reply(200, FULL)
            r["/429long"] = lambda h, n: h.reply(429, b"", {"Retry-After": "3600"})
            r["/empty"] = lambda h, n: h.reply(200, b"")
            sleeps = []
            f = fetcher(sleeps=sleeps)
            with self.assertRaises(FetchError) as cm:
                await f.fetch(s.url + "/403")
            self.assertEqual((cm.exception.category, cm.exception.status, s.srv.hits["/403"]), ("http_403", 403, 1))  # no retry
            with self.assertRaises(FetchError) as cm:
                await f.fetch(s.url + "/404")
            self.assertEqual((cm.exception.category, s.srv.hits["/404"]), ("http_4xx", 1))
            with self.assertRaises(FetchError) as cm:
                await f.fetch(s.url + "/500")
            self.assertEqual((cm.exception.category, cm.exception.status, s.srv.hits["/500"]), ("http_5xx", 500, 3))
            self.assertEqual((await f.fetch(s.url + "/500ok")).body, FULL)
            sleeps.clear()
            self.assertEqual((await f.fetch(s.url + "/429")).body, FULL)
            self.assertEqual(sleeps, [7.0])  # Retry-After honoured
            with self.assertRaises(FetchError) as cm:
                await f.fetch(s.url + "/429long")
            self.assertEqual((cm.exception.category, cm.exception.retry_after, s.srv.hits["/429long"]), ("rate_limited", 3600.0, 1))
            with self.assertRaises(FetchError) as cm:
                await f.fetch(s.url + "/empty")
            self.assertEqual(cm.exception.category, "empty")

    async def test_timeout_and_connection_failures(self):
        import time
        with LocalServer() as s:
            s.srv.routes["/slow"] = lambda h, n: (time.sleep(1.5), h.reply(200, FULL))
            f = HttpFetcher("T/1 (+t@r.org)", timeout=0.3, total_timeout=0.6, retries=1, default_min_interval=0, host_min_interval={})
            with self.assertRaises(FetchError) as cm:
                await f.fetch(s.url + "/slow")
            self.assertEqual(cm.exception.category, "timeout")
        with self.assertRaises(FetchError) as cm:  # nothing listening
            await fetcher(retries=2).fetch("http://127.0.0.1:9/x")
        self.assertIn(cm.exception.category, ("connection", "timeout"))  # Windows reports refused ports slowly
        calls = []

        def reset(url, headers, timeout, max_bytes):
            calls.append(1)
            if len(calls) < 3:
                raise TransportError("connection", "ConnectionResetError")
            return 200, {}, FULL

        res = await fetcher(transport=reset, retries=3).fetch("http://x.test/feed")
        self.assertEqual((res.body, len(calls)), (FULL, 3))

    async def test_conditional_request(self):
        with LocalServer() as s:
            def route(h, n):
                if h.headers.get("If-None-Match") == '"v1"':
                    h.send_response(304); h.end_headers()
                else:
                    h.reply(200, FULL, {"ETag": '"v1"', "Last-Modified": "Fri, 23 Oct 2026 06:00:00 GMT"})
            s.srv.routes["/c"] = route
            f = fetcher()
            first = await f.fetch(s.url + "/c")
            self.assertEqual(first.etag, '"v1"')
            second = await f.fetch(s.url + "/c", first.etag, first.last_modified)
            self.assertEqual((second.status, second.body), (304, b""))

    async def test_no_concurrent_requests_to_same_host(self):
        live, peak = [0], [0]

        def transport(url, headers, timeout, max_bytes):
            import time
            live[0] += 1
            peak[0] = max(peak[0], live[0])
            time.sleep(0.05)
            live[0] -= 1
            return 200, {}, FULL

        f = fetcher(transport=transport)
        await asyncio.gather(*(f.fetch(f"http://same.test/{i}") for i in range(4)))
        self.assertEqual(peak[0], 1)
        peak[0] = 0
        await asyncio.gather(*(f.fetch(f"http://host{i}.test/") for i in range(3)))
        self.assertGreaterEqual(peak[0], 1)


class SeqFetcher:
    """Scripted fetcher: url -> list of outcomes (FetchResult | Exception | bytes), last one repeats."""
    def __init__(self, default, script=None):
        self.default, self.script, self.calls = default, script or {}, []

    async def fetch(self, url, etag=None, last_modified=None, user_agent=None, accept=None):
        self.calls.append(url)
        seq = self.script.get(url)
        out = (seq.pop(0) if len(seq) > 1 else seq[0]) if seq else self.default
        if isinstance(out, Exception):
            raise out
        return out if isinstance(out, FetchResult) else FetchResult(200, out, content_type="application/rss+xml")


TOP = "https://www.cnbc.com/id/100003114/device/rss/rss.html"
BUSINESS = "https://www.cnbc.com/id/10001147/device/rss/rss.html"


def sched(fetcher, db=None, **kw):
    db = db or tmpdb()[0]
    db.apply_import([E("MSFT", "Microsoft Corporation")], [E("KO", "Coca-Cola Company")], now=NOW)
    sent = []

    async def send(a):
        sent.append(a["headline"])
        return "m"

    s = Scheduler(cfg(**WIDE, **kw), db, FakeAdapter(), fetcher, send, sleep=nosleep)
    s.sent = sent
    return s, db


def make_due(db):
    for st in db.source_states():
        db.source_ok(st["name"], st["etag"], st["last_modified"], NOW - timedelta(days=1))


class Resilience(unittest.IsolatedAsyncioTestCase):
    async def test_html_block_page_with_200_is_not_news_and_not_healthy(self):
        s, db = sched(SeqFetcher(b"<!DOCTYPE html><html>Access Denied - blocked</html>"))
        r = await s.run_news_cycle()
        self.assertEqual((r["stored"], r["failed"]), (0, r["polled"]))
        st = db.get_source_state("cnbc:top-news")
        self.assertEqual((st["last_error_category"], st["last_http_status"]), ("html_block", 200))
        self.assertEqual(source_status(st), "degraded")
        self.assertEqual(db.recent_articles(), [])

    async def test_empty_body_and_http_errors_recorded_with_category(self):
        f = SeqFetcher(FetchError("x", "http_5xx", 500), {TOP: [FetchError("rate limited", "rate_limited", 429, 900.0)],
                                                           BUSINESS: [b""]})
        s, db = sched(f)
        await s.run_news_cycle()
        st = db.get_source_state("cnbc:top-news")
        self.assertEqual((st["last_error_category"], st["last_http_status"]), ("rate_limited", 429))
        self.assertGreaterEqual(st["next_poll_at"] > "2000", True)
        self.assertEqual(db.get_source_state("cnbc:business")["last_error_category"], "empty")
        self.assertEqual(db.get_source_state("cnbc:finance")["last_error_category"], "http_5xx")

    async def test_truncated_is_refetched_and_duplicates_suppressed(self):
        f = SeqFetcher(FULL, {TOP: [TRUNC_TAG, FULL]})  # first response cut off, retry succeeds
        s, db = sched(f)
        await s.run_news_cycle()
        self.assertEqual(f.calls.count(TOP), 2)  # re-fetched
        st = db.get_source_state("cnbc:top-news")
        self.assertEqual((st["consecutive_failures"], st["degraded"], source_status(st)), (0, 0, "healthy"))
        await s.run_delivery()
        self.assertEqual(sorted(s.sent), sorted(["Microsoft raises quarterly outlook on cloud strength",
                                                  "Coca-Cola announces dividend increase",
                                                  "Microsoft to acquire AI startup in cash deal"]))
        make_due(db)
        await s.run_news_cycle()  # same articles again from every feed -> nothing new
        await s.run_delivery()
        self.assertEqual(len(s.sent), 3)

    async def test_persistently_truncated_feed_degrades_keeps_complete_entries_only(self):
        f = SeqFetcher(b"", {TOP: [TRUNC_CDATA]})
        f.default = FetchError("down", "http_5xx", 503)
        s, db = sched(f)
        await s.run_news_cycle()
        self.assertEqual(f.calls.count(TOP), 3)  # retried twice, then recovery
        st = db.get_source_state("cnbc:top-news")
        self.assertEqual((st["degraded"], st["last_error_category"], source_status(st)), (1, "truncated", "degraded"))
        self.assertEqual(st["consecutive_failures"], 0)
        self.assertIsNone(st["etag"])  # forces a full re-fetch next time
        urls = {a["url"] for a in db.recent_articles(limit=10)}
        self.assertEqual(urls, {"https://cnbc.com/1", "https://cnbc.com/2"})  # never the incomplete 3rd entry
        make_due(db)  # next poll returns the full feed: only the missing article is new
        f.script[TOP] = [FULL]
        await s.run_news_cycle()
        self.assertEqual(len(db.recent_articles(limit=10)), 3)
        self.assertEqual(source_status(db.get_source_state("cnbc:top-news")), "healthy")  # automatic recovery

    async def test_repeated_failures_then_recovery_no_permanent_disable(self):
        f = SeqFetcher(FetchError("x", "timeout", None), {TOP: [FetchError("boom", "timeout")]})
        s, db = sched(f)
        for i in range(1, 5):
            await s.run_news_cycle()
            self.assertEqual(db.get_source_state("cnbc:top-news")["consecutive_failures"], i)
            db._conn.execute("UPDATE source_state SET next_poll_at='2000-01-01T00:00:00+00:00'")  # backoff elapsed
        self.assertEqual(source_status(db.get_source_state("cnbc:top-news")), "unavailable")
        f.script[TOP] = [FULL]
        await s.run_news_cycle()
        st = db.get_source_state("cnbc:top-news")
        self.assertEqual((st["consecutive_failures"], source_status(st), st["last_error"]), (0, "healthy", None))
        self.assertIsNotNone(st["last_article_at"])

    async def test_one_failing_feed_does_not_interrupt_others(self):
        f = SeqFetcher(FULL, {TOP: [FetchError("blocked", "http_403", 403)], BUSINESS: [b"<rss><channel><item>"]})

        class Exploding(SeqFetcher):
            async def fetch(self, url, *a, **k):
                if "10000664" in url:  # finance feed raises an unexpected bug-type error
                    raise ValueError("boom")
                return await super().fetch(url, *a, **k)

        f2 = Exploding(FULL, f.script)
        s, db = sched(f2)
        r = await s.run_news_cycle()
        self.assertEqual(r["failed"], 3)  # top-news, business, finance
        self.assertEqual(r["stored"], 3)  # remaining feeds still ingested
        self.assertEqual(db.get_source_state("cnbc:finance")["last_error_category"], "error")
        self.assertEqual(source_status(db.get_source_state("cnbc:earnings")), "healthy")

    async def test_rss_adapter_conditional_validators_dropped_on_refetch(self):
        seen = []

        class F:
            async def fetch(self, url, etag=None, last_modified=None, user_agent=None):
                seen.append(etag)
                return FetchResult(200, TRUNC_TAG if len(seen) == 1 else FULL)

        from news.sources import Source
        pr = await RssAdapter(F(), sleep=nosleep).poll(Source("n", "http://x/feed", "P", 300), {"etag": "old"})
        self.assertEqual(seen, ["old", None])
        self.assertFalse(pr.degraded)
        self.assertEqual(len(pr.articles), 3)


SUBMISSIONS = json.dumps({"cik": "1045810", "name": "NVIDIA CORP", "filings": {"recent": {
    "accessionNumber": ["0001045810-26-000001", "0001045810-26-000002", "0001045810-26-000003"],
    "filingDate": ["2026-10-22", "2026-10-21", "2026-10-20"],
    "acceptanceDateTime": ["2026-10-22T20:15:00.000Z", "2026-10-21T10:00:00.000Z", "2026-10-20T10:00:00.000Z"],
    "form": ["8-K", "4", "8-K/A"], "primaryDocument": ["nv8k.htm", "form4.xml", "nv8ka.htm"],
    "items": ["2.02,9.01", "", "5.02"], "primaryDocDescription": ["8-K", "4", "8-K/A"]}}}).encode()
TICKERS = json.dumps({"0": {"cik_str": 1045810, "ticker": "NVDA", "title": "NVIDIA CORP"},
                      "1": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple Inc."}}).encode()


class Sec(unittest.IsolatedAsyncioTestCase):
    def test_parse_submissions(self):
        arts = parse_submissions(SUBMISSIONS, "NVDA", {"8-K", "8-K/A"}, 1045810)
        self.assertEqual(len(arts), 2)  # Form 4 filtered out
        a = arts[0]
        self.assertEqual(a.url, "https://www.sec.gov/Archives/edgar/data/1045810/000104581026000001/nv8k.htm")
        self.assertIn("Results of Operations", a.headline)
        self.assertEqual((a.explicit_tickers, a.category, a.published_at.isoformat()), (("NVDA",), "SEC Filing", "2026-10-22T20:15:00+00:00"))

    def test_parse_submissions_failures(self):
        for body, cat in ((SUBMISSIONS[:200], "truncated"), (b"<html>blocked</html>", "html_block"), (b"", "empty"),
                          (b'{"x": 1}', "not_feed"), (b'{"filings": nope}', "malformed_json")):
            with self.assertRaises(FeedParseError) as cm:
                parse_submissions(body, "NVDA", {"8-K"}, 1)
            self.assertEqual(cm.exception.category, cat, body[:20])

    async def test_cik_map_lookup_cache_and_stale_fallback(self):
        d = Path(tempfile.mkdtemp())
        f = SeqFetcher(TICKERS)
        m = SecCikMap(f, "Bot you@real.org", d / "t.json")
        self.assertEqual(await m.lookup("nvda"), (1045810, "NVIDIA CORP"))
        self.assertIsNone(await m.lookup("ZZZZ"))
        self.assertEqual(len(f.calls), 1)  # one download, then memory
        m2 = SecCikMap(SeqFetcher(FetchError("down", "http_5xx", 500)), "Bot you@real.org", d / "t.json")
        self.assertEqual(await m2.lookup("AAPL"), (320193, "Apple Inc."))  # fresh on-disk cache, no network
        (d / "bad.json").write_bytes(b"")
        with self.assertRaises(FetchError):
            await SecCikMap(SeqFetcher(FetchError("down", "http_5xx", 500)), "Bot you@real.org", d / "bad.json").lookup("X")

    async def test_sec_adapter_flow_and_guards(self):
        d = Path(tempfile.mkdtemp())
        from news.sources import Source
        c = replace(cfg(), sec_user_agent="Bot you@real.org")
        f = SeqFetcher(b"", {"https://www.sec.gov/files/company_tickers.json": [TICKERS],
                             "https://data.sec.gov/submissions/CIK0001045810.json": [SUBMISSIONS[:150], SUBMISSIONS]})
        rss_a = RssAdapter(f, sleep=nosleep)
        ad = SecAdapter(f, c, SecCikMap(f, c.sec_user_agent, d / "t.json"), rss_a, sleep=nosleep)
        src = Source("sec:NVDA", "x", "SEC EDGAR", 900, "SEC Filing", "NVDA", c.sec_user_agent, provider="sec")
        pr = await ad.poll(src, {})
        self.assertEqual((len(pr.articles), pr.degraded), (2, False))  # truncated JSON re-fetched
        with self.assertRaises(FetchError) as cm:
            await ad.poll(replace(src, explicit_ticker="NOPE"), {})
        self.assertEqual(cm.exception.category, "unknown_ticker")
        bad = SecAdapter(f, replace(c, sec_user_agent="Bot (your-email@example.com)"), ad.ciks, rss_a)
        with self.assertRaises(FetchError) as cm:
            await bad.poll(replace(src, user_agent="Bot (your-email@example.com)"), {})
        self.assertEqual(cm.exception.category, "config")


class Health(unittest.TestCase):
    def test_status_never_healthy_without_valid_parse(self):
        self.assertEqual(source_status({"consecutive_failures": 0}), "pending")
        self.assertEqual(source_status({"consecutive_failures": 0, "last_ok": "x"}), "healthy")
        self.assertEqual(source_status({"consecutive_failures": 0, "last_ok": "x", "degraded": 1}), "degraded")
        self.assertEqual(source_status({"consecutive_failures": 2, "last_ok": "x"}), "degraded")
        self.assertEqual(source_status({"consecutive_failures": 3}), "unavailable")

    def test_line_contains_required_fields(self):
        line = format_source_line("cnbc:finance", {
            "consecutive_failures": 4, "last_ok": "2026-10-23T05:00:00+00:00", "last_article_at": "2026-10-23T04:00:00+00:00",
            "last_error_category": "truncated", "last_http_status": 200, "next_poll_at": "2026-10-23T09:00:00+00:00"})
        for part in ("unavailable", "2026-10-23 08:00 AST", "2026-10-23 07:00 AST", "fails 4", "error truncated", "HTTP 200", "retry 2026-10-23 12:00 AST"):
            self.assertIn(part, line)

    def test_migration_from_v1_keeps_data(self):
        d = tempfile.mkdtemp()
        import sqlite3
        c = sqlite3.connect(f"{d}/o.db")
        c.executescript(MIGRATIONS[0] + "PRAGMA user_version=1;")
        c.execute("INSERT INTO source_state(name,consecutive_failures) VALUES('cnbc:top-news',2)")
        c.commit(); c.close()
        db = Database(f"{d}/o.db")
        st = db.get_source_state("cnbc:top-news")
        self.assertEqual((st["consecutive_failures"], st["degraded"], st["last_error_category"]), (2, 0, None))


if __name__ == "__main__":
    unittest.main()
