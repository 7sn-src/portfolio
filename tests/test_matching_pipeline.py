import unittest
from datetime import timedelta

from models import RawArticle
from news.feeds import FeedParseError, parse_feed
from news.matching import Matcher, company_aliases
from news.pipeline import ingest
from tests.helpers import NOW, STOCKS, rss, tmpdb


def tickers(h, s="", **kw):
    return [m.ticker for m in Matcher(STOCKS, **kw).match(h, s)]


class Matching(unittest.TestCase):
    def test_relevant_headline(self):
        self.assertEqual(tickers("Microsoft raises quarterly outlook after strong cloud earnings"), ["MSFT"])
        self.assertEqual(tickers("Alphabet to acquire cybersecurity startup"), ["GOOGL"])
        self.assertEqual(tickers("Shares jump", "Apple Inc. (NASDAQ: AAPL) reported results"), ["AAPL"])

    def test_cashtag_and_parenthesised(self):
        self.assertEqual(tickers("Why $KO is rallying today"), ["KO"])
        self.assertEqual(tickers("Coca-Cola (KO) stock hits record"), ["KO"])

    def test_common_word_ticker_false_positives(self):
        self.assertEqual(tickers("We are ALL going to need to pay attention to inflation"), [])
        self.assertEqual(tickers("All eyes on the Fed as stocks wobble"), [])
        self.assertEqual(tickers("Allstate raises auto rates", ""), ["ALL"])  # real company name still works

    def test_substring_rejected(self):
        self.assertEqual(tickers("KOSPI falls as Korea tech sells off", "AAPLX fund AAPL2 MSFTY"), [])
        self.assertEqual(tickers("Pineapple prices rise", "applesauce and Pineapple"), [])

    def test_ambiguous_names(self):
        self.assertEqual(tickers("Investors target rate cuts", "the target date is near"), [])
        self.assertEqual(tickers("Target reports earnings beat"), ["TGT"])

    def test_incidental_and_general_market_news_rejected(self):
        self.assertEqual(tickers("Stock market today: Dow slips as Treasury yields climb",
                                 "Tech names including Apple and Microsoft moved little."), [])
        self.assertEqual(tickers("Wall Street ends flat", "Traders weighed the Fed. Microsoft was mentioned."), [])

    def test_roundup_with_many_summary_only_mentions_dropped(self):
        s = "Earnings roundup: Microsoft, Apple, Target Corporation and Coca-Cola all reported; Microsoft Apple Target Coca-Cola"
        self.assertEqual(tickers("Earnings roundup: busy week", s), [])

    def test_multiple_tickers_one_result(self):
        self.assertEqual(sorted(tickers("Apple and Microsoft sued over AI patents")), ["AAPL", "MSFT"])

    def test_threshold_configurable(self):
        self.assertEqual(tickers("Microsoft event", threshold=6), [])

    def test_alias_cleaning(self):
        self.assertEqual(company_aliases("Alphabet Inc. Class A")[0], ["Alphabet"])
        self.assertEqual(company_aliases("The Coca-Cola Company")[0], ["Coca-Cola"])
        self.assertEqual(company_aliases("United States Steel Corp")[0], ["United States Steel"])
        self.assertEqual(company_aliases("Global Inc")[0], [])  # too generic


class Feeds(unittest.TestCase):
    def test_parse(self):
        (a,) = parse_feed(rss([("Apple <b>rises</b>", "https://x.com/a", "<p>Hello &amp; bye</p>")]), "CNBC")
        self.assertEqual((a.headline, a.summary, a.publisher), ("Apple rises", "Hello & bye", "CNBC"))
        self.assertEqual(a.published_at.isoformat(), "2026-10-23T06:00:00+00:00")

    def test_malformed(self):
        for bad in (b"", b"<rss><channel><item>", b"<html><body>hi</body></html>",
                    b'<!DOCTYPE x [<!ENTITY a "b">]><rss></rss>'):
            with self.assertRaises(FeedParseError):
                parse_feed(bad)

    def test_atom_and_skips_invalid_items(self):
        atom = (b'<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>8-K</title>'
                b'<link href="https://sec.gov/x"/><updated>2026-10-22T10:00:00Z</updated></entry>'
                b'<entry><title>no link</title></entry></feed>')
        items = parse_feed(atom, "SEC")
        self.assertEqual([i.url for i in items], ["https://sec.gov/x"])


class Pipeline(unittest.TestCase):
    def setUp(self):
        self.db, self.path = tmpdb()
        self.m = Matcher(STOCKS)

    def art(self, h, url, **kw):
        return RawArticle(url=url, headline=h, summary=kw.pop("summary", ""), publisher=kw.pop("pub", "CNBC"),
                          published_at=kw.pop("at", NOW - timedelta(hours=1)), **kw)

    def test_dedup_across_cycles_and_publishers(self):
        base = "Microsoft raises full-year cloud outlook after strong quarterly earnings"
        a = [self.art(base, "https://cnbc.com/1?utm_source=x")]
        self.assertEqual(ingest(self.db, self.m, a, now=NOW).stored, 1)
        self.assertEqual(ingest(self.db, self.m, a, now=NOW).duplicate, 1)  # same URL next poll
        syn = [self.art(base + " - Reuters", "https://reuters.com/z", pub="Reuters"),
               self.art(base + ", shares rise", "https://other.com/q")]  # near-duplicate wording
        st = ingest(self.db, self.m, syn, now=NOW)
        self.assertEqual((st.stored, st.duplicate), (0, 2))
        self.assertEqual(len(self.db.recent_articles()), 1)

    def test_dedup_survives_restart(self):
        a = [self.art("Apple unveils new chip", "https://x.com/apple")]
        ingest(self.db, self.m, a, now=NOW)
        self.db.close()
        from database import Database
        db2 = Database(self.path)
        self.assertEqual(ingest(db2, self.m, a, now=NOW).stored, 0)

    def test_grouping_irrelevant_stale_invalid(self):
        arts = [self.art("Apple and Microsoft sued over AI patents", "https://x.com/1"),
                self.art("Stocks wobble as yields rise", "https://x.com/2"),
                self.art("Microsoft earnings preview", "https://x.com/3", at=NOW - timedelta(days=5)),
                self.art("Microsoft thing", "ftp://bad")]
        st = ingest(self.db, self.m, arts, now=NOW)
        self.assertEqual((st.stored, st.irrelevant, st.stale, st.invalid), (1, 1, 1, 1))
        (row,) = self.db.recent_articles()
        self.assertEqual(row["tickers"], ["AAPL", "MSFT"])
        self.assertEqual(self.db.delivery_counts(), {"pending": 1})

    def test_sec_explicit_ticker_and_category(self):
        a = [self.art("8-K - Current report", "https://sec.gov/f1", explicit_tickers=("KO",), category="SEC Filing")]
        self.assertEqual(ingest(self.db, self.m, a, now=NOW).stored, 1)
        self.assertEqual(self.db.recent_articles("KO")[0]["category"], "SEC Filing")


if __name__ == "__main__":
    unittest.main()
