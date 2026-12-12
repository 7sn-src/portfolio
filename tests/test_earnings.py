"""Earnings routing: earnings headlines and 8-K Item 2.02 filings go to EARNINGS_CHANNEL_ID, other news stays put."""
import unittest
from datetime import timedelta
from types import SimpleNamespace

from config import Config, ConfigError
from news.matching import Matcher, is_earnings
from news.pipeline import ingest
from models import RawArticle
from tests.helpers import NOW, tmpdb
from tests.test_core import GOOD
from tests.test_matching_pipeline import STOCKS

SEC_SUMMARY = "Item 2.02: Results of Operations and Financial Condition; Item 9.01: Financial Statements and Exhibits; 8-K"


class Detection(unittest.TestCase):
    def test_is_earnings(self):
        self.assertTrue(is_earnings("Earnings"))
        self.assertTrue(is_earnings("SEC Filing", "Coca-Cola (KO) files Form 8-K - Item 2.02: Results of Operations", ""))
        self.assertTrue(is_earnings("SEC Filing", "KO files Form 8-K - Item 7.01: Regulation FD Disclosure", SEC_SUMMARY))  # 2.02 not first
        self.assertTrue(is_earnings(None, "x", "item 2.02 results"))
        for cat, head, summ in (("SEC Filing", "KO files Form 8-K - Item 5.02: Departure of Officers", "Item 5.02; Item 9.01"),
                                ("SEC Filing", "KO files Form 8-K", "Item 8.01: Other Events"),
                                ("Acquisition", "Apple acquires startup", ""), (None, "Item 12.02 something", ""), (None, "", None)):
            self.assertFalse(is_earnings(cat, head, summ), head)


class Pipeline(unittest.TestCase):
    def setUp(self):
        self.db, _ = tmpdb()
        self.m = Matcher(STOCKS)

    def art(self, h, url, **kw):
        return RawArticle(url=url, headline=h, summary=kw.pop("summary", ""), publisher="X",
                          published_at=NOW - timedelta(hours=1), **kw)

    def test_item_202_8k_is_stored_as_earnings_and_other_filings_are_not(self):
        arts = [self.art("Coca-Cola (KO) files Form 8-K - Item 2.02: Results of Operations and Financial Condition",
                         "https://sec.gov/a", summary=SEC_SUMMARY, explicit_tickers=("KO",), category="SEC Filing"),
                self.art("Coca-Cola (KO) files Form 8-K - Item 5.02: Departure of Directors", "https://sec.gov/b",
                         summary="Item 5.02: Departure or Election of Directors or Officers", explicit_tickers=("KO",), category="SEC Filing"),
                self.art("Microsoft quarterly results beat estimates", "https://cnbc.com/c")]
        self.assertEqual(ingest(self.db, self.m, arts, now=NOW).stored, 3)
        cats = {r["url"]: r["category"] for r in self.db.recent_articles()}
        self.assertEqual(cats["https://sec.gov/a"], "Earnings")
        self.assertEqual(cats["https://sec.gov/b"], "SEC Filing")
        self.assertEqual(cats["https://cnbc.com/c"], "Earnings")


class ConfigTests(unittest.TestCase):
    def test_setting(self):
        self.assertEqual(Config.load(GOOD, use_dotenv=False).earnings_channel_id, 0)  # default: same channel as news
        self.assertEqual(Config.load({**GOOD, "EARNINGS_CHANNEL_ID": "1567896223355109416"}, use_dotenv=False).earnings_channel_id,
                         1567896223355109416)
        for bad in ("abc", "-5", "0"):
            with self.assertRaises(ConfigError, msg=bad):
                Config.load({**GOOD, "EARNINGS_CHANNEL_ID": bad}, use_dotenv=False)


class Routing(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        try:
            import discord  # noqa: F401
        except ImportError:
            self.skipTest("discord.py not installed")

    def sender(self, earnings_id, usable=(111, 222, 333)):
        from discord_app.sender import DiscordSender
        posts = []

        class Ch:
            def __init__(s, cid):
                s.id, s.guild = cid, SimpleNamespace(id=99 if cid == 333 else 5, me=None)  # 333 = a channel in another server

            def permissions_for(s, me):
                return SimpleNamespace(view_channel=True, send_messages=True, embed_links=True)

            async def send(s, **kw):
                posts.append(s.id)
                return SimpleNamespace(id=900 + len(posts))

        client = SimpleNamespace(get_channel=lambda cid: Ch(cid) if cid in usable else None)
        cfg = SimpleNamespace(channel_id=111, earnings_channel_id=earnings_id, guild_id=5)
        s = DiscordSender(client, cfg, SimpleNamespace(names_for=lambda t: {}))
        s.client.loop = SimpleNamespace(run_in_executor=self._exec)
        return s, posts

    async def _exec(self, _, fn, *a):
        return fn(*a)

    def art(self, **kw):
        return {"id": 1, "headline": "KO files Form 8-K - Item 2.02: Results of Operations", "summary": SEC_SUMMARY,
                "publisher": "SEC EDGAR", "tickers": ["KO"], "category": "Earnings", "url": "https://sec.gov/a", **kw}

    async def test_earnings_go_to_earnings_channel_and_news_stays(self):
        s, posts = self.sender(222)
        await s.send(self.art())
        await s.send(self.art(category="SEC Filing", headline="KO files Form 8-K - Item 7.01", summary=SEC_SUMMARY))  # 2.02 in summary
        await s.send(self.art(category="Leadership", headline="KO CEO steps down", summary="x"))
        await s.send(self.art(), test=True)  # test messages never leave the news channel
        self.assertEqual(posts, [222, 222, 111, 111])

    async def test_not_configured_or_unusable_falls_back_to_news_channel(self):
        s, posts = self.sender(0)
        await s.send(self.art())
        s2, posts2 = self.sender(333)  # unusable: belongs to another server
        await s2.send(self.art())
        self.assertEqual((posts, posts2), ([111], [111]))
