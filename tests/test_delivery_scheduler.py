import asyncio
import unittest
from dataclasses import replace
from datetime import timedelta

from config import Config
from database import Database
from delivery import deliver_batch
from news.fetch import FetchError, FetchResult
from scheduler import Scheduler
from stocktrak.base import AdapterError, ImportResult
from tests.helpers import E, NOW, rss, tmpdb
from tests.test_core import GOOD


def cfg(**kw):
    return replace(Config.load(GOOD, use_dotenv=False), enable_sec=False, delivery_delay=0, **kw)


async def _nosleep(_):
    return None


class FakeFetcher:
    """url -> bytes | Exception | 'etag' behaviour; records calls."""
    def __init__(self, default):
        self.default, self.calls, self.by_url = default, [], {}

    async def fetch(self, url, etag=None, last_modified=None, user_agent=None):
        self.calls.append((url, etag))
        r = self.by_url.get(url, self.default)
        if isinstance(r, Exception):
            raise r
        if etag == "v1":
            return FetchResult(304)
        return FetchResult(200, r, etag="v1")


class FakeAdapter:
    def __init__(self, result=None, error=None):
        self.result, self.error = result, error

    async def fetch(self):
        if self.error:
            raise self.error
        return self.result


ITEMS = [("Microsoft raises quarterly outlook on cloud strength", "https://cnbc.com/a", "Earnings beat"),
         ("Markets drift lower ahead of Fed", "https://cnbc.com/b", "Nothing specific")]


class DeliveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db, self.path = tmpdb()
        self.db.add_article(url="https://x/1", headline="h1", summary="", publisher="p", published_at=NOW,
                            tickers=["MSFT"], category=None, content_hash="h1", now=NOW)

    async def test_success_recorded_and_not_resent_after_restart(self):
        sent = []

        async def ok(a):
            sent.append(a["id"])
            return "msg-42"

        r = await deliver_batch(self.db, ok, delay=0, now=NOW)
        self.assertEqual((r["sent"], sent), (1, [1]))
        self.assertEqual(self.db.delivery_status(1)["message_id"], "msg-42")
        self.db.close()
        db2 = Database(self.path)
        r = await deliver_batch(db2, ok, delay=0, now=NOW)
        self.assertEqual((r["sent"], sent), (0, [1]))

    async def test_retry_with_backoff_then_abandon(self):
        async def boom(a):
            raise RuntimeError("discord down")

        t = NOW
        r = await deliver_batch(self.db, boom, delay=0, now=t)
        self.assertEqual(r["failed"], 1)
        st = self.db.delivery_status(1)
        self.assertEqual((st["status"], st["attempts"]), ("failed", 1))
        r = await deliver_batch(self.db, boom, delay=0, now=t)  # too early: backoff
        self.assertEqual(r, {"sent": 0, "failed": 0, "expired": 0})
        for _ in range(5):
            t += timedelta(hours=2)
            await deliver_batch(self.db, boom, delay=0, now=t, expire_hours=None)
        self.assertEqual(self.db.delivery_status(1)["status"], "abandoned")

    async def test_failure_then_recovery(self):
        calls = {"n": 0}

        async def flaky(a):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("x")
            return "m"

        await deliver_batch(self.db, flaky, delay=0, now=NOW)
        r = await deliver_batch(self.db, flaky, delay=0, now=NOW + timedelta(minutes=5))
        self.assertEqual((r["sent"], self.db.delivery_status(1)["status"]), (1, "sent"))

    async def test_backlog_batching_and_expiry(self):
        for i in range(2, 9):
            self.db.add_article(url=f"https://x/{i}", headline=f"h{i}", summary="", publisher="p",
                                published_at=NOW, tickers=["MSFT"], category=None, content_hash=f"h{i}", now=NOW)
        self.db.add_article(url="https://x/old", headline="old", summary="", publisher="p",
                            published_at=NOW - timedelta(days=9), tickers=["MSFT"], category=None,
                            content_hash="old", now=NOW)

        async def ok(a):
            return "m"

        r = await deliver_batch(self.db, ok, batch_size=5, delay=0, now=NOW)
        self.assertEqual(r["sent"], 5)  # controlled batch, not a flood
        r = await deliver_batch(self.db, ok, batch_size=5, delay=0, now=NOW)
        self.assertEqual((r["sent"], r["expired"]), (3, 1))


class SchedulerTests(unittest.IsolatedAsyncioTestCase):
    def make(self, fetcher, db=None):
        db = db or tmpdb()[0]
        db.apply_import([E("MSFT", "Microsoft Corporation")], [E("KO", "Coca-Cola Company")], now=NOW)
        self.sent = []

        async def send(a):
            self.sent.append(a["headline"])
            return "m"

        return Scheduler(cfg(), db, FakeAdapter(), fetcher, send, sleep=_nosleep), db

    async def test_cycle_posts_only_relevant_once(self):
        # NOTE: ITEMS carry a fixed 2026-10-23 06:00 UTC date; real clock is later, so widen the age limit
        s, db = self.make(FakeFetcher(rss(ITEMS)))
        s.cfg = replace(s.cfg, max_article_age_hours=24 * 365 * 5)
        r = await s.run_news_cycle()
        self.assertEqual(r["stored"], 1)  # identical items from 7 general feeds are deduplicated
        await s.run_delivery()
        self.assertEqual(self.sent, ["Microsoft raises quarterly outlook on cloud strength"])
        # next cycle: sources not due yet -> nothing polled; force due and re-poll -> still no duplicates
        for st in db.source_states():
            db.source_ok(st["name"], None, None, NOW - timedelta(days=1))
        await s.run_news_cycle()
        await s.run_delivery()
        self.assertEqual(len(self.sent), 1)

    async def test_conditional_requests_use_etag(self):
        f = FakeFetcher(rss(ITEMS))
        s, db = self.make(f)
        s.cfg = replace(s.cfg, max_article_age_hours=24 * 365 * 5)
        await s.run_news_cycle()
        for st in db.source_states():
            db.source_ok(st["name"], st["etag"], st["last_modified"], NOW - timedelta(days=1))
        f.calls.clear()
        r = await s.run_news_cycle()
        self.assertTrue(f.calls and all(e == "v1" for _, e in f.calls))
        self.assertEqual((r["failed"], r["seen"]), (0, 0))  # 304 -> nothing to parse

    async def test_http_failure_and_malformed_feed_are_contained(self):
        f = FakeFetcher(FetchError("HTTP 500"))
        f.by_url["https://www.cnbc.com/id/100003114/device/rss/rss.html"] = b"<rss><channel><item>"
        s, db = self.make(f)
        r = await s.run_news_cycle()  # must not raise
        self.assertEqual(r["failed"], r["polled"])
        st = db.get_source_state("cnbc:top-news")
        self.assertIn("truncated", st["last_error"])
        self.assertEqual(st["last_error_category"], "truncated")
        self.assertEqual(st["consecutive_failures"], 1)
        self.assertGreater(st["next_poll_at"], "2000")  # exponential backoff scheduled
        again = await s.run_news_cycle()
        self.assertEqual(again["polled"], 0)  # backed off, not hammered

    async def test_no_overlapping_cycles(self):
        gate = asyncio.Event()

        class Slow(FakeFetcher):
            async def fetch(self, *a, **k):
                await gate.wait()
                return FetchResult(200, rss([]))

        s, _ = self.make(Slow(b""))
        t = asyncio.create_task(s.run_news_cycle())
        await asyncio.sleep(0.05)
        self.assertIsNone(await s.run_news_cycle())  # skipped while running
        gate.set()
        self.assertIsNotNone(await t)

    async def test_sync_success_failure_and_history(self):
        db = tmpdb()[0]
        s = Scheduler(cfg(), db, FakeAdapter(ImportResult([E("MSFT")], [E("KO")], "csv")), None, None)
        out = await s.run_sync()
        self.assertTrue(out.ok)
        self.assertIsNotNone(db.last_sync("stocktrak"))
        s.adapter = FakeAdapter(error=AdapterError("StockTrak session expired"))
        out = await s.run_sync()
        self.assertFalse(out.ok)
        self.assertEqual({r["ticker"] for r in db.list_stocks()}, {"MSFT", "KO"})  # data kept
        self.assertEqual(db.last_sync("stocktrak", ok_only=False)["ok"], 0)
        s.adapter = FakeAdapter(ImportResult([], [], "browser"))  # suspicious empty scrape
        self.assertFalse((await s.run_sync()).ok)
        self.assertEqual(len(db.list_stocks()), 2)

    async def test_no_tracked_stocks_is_a_noop(self):
        s = Scheduler(cfg(), tmpdb()[0], FakeAdapter(), FakeFetcher(b""), None)
        self.assertEqual((await s.run_news_cycle())["polled"], 0)


if __name__ == "__main__":
    unittest.main()
