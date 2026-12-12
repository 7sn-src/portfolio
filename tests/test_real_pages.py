"""Regression tests built from the real StockTrak page structure (headers/rows taken from saved pages, values trimmed)."""
import json
import unittest
from decimal import Decimal

from bs4 import BeautifulSoup

POSITIONS = """<table><tr><th>Symbol</th><th>Qty</th><th>Price Paid</th><th>Last Price</th><th>Day's Chg</th><th>P/L</th><th>P/L %</th>
<th>Market Value ()</th><th>Actions</th></tr>
<tr><td>NVDA</td><td>3,100.00</td><td>$196.20</td><td>162.85</td><td>-3.34</td><td>-103,381.00</td><td>-17.00%</td><td>$504,835.00</td><td></td></tr>
<tr></tr>
<tr><td>NEE</td><td>3,000.00</td><td>$83.72</td><td>85.12</td><td>-0.17</td><td>4,200.00</td><td>1.67%</td><td>$255,360.00</td><td></td></tr><tr></tr></table>"""
TX = """<table><tr><th>Trade Date</th><th>Type</th><th>Security Type</th><th>Symbol</th><th>Company Name</th><th>Qty</th><th>Price Paid</th>
<th>Commission</th><th>Amount</th><th>Curr./Exch</th><th>Comment</th><th>Actions</th></tr>
<tr><td>11/13/2026 00:00</td><td>Dividends</td><td>Equities</td><td>LLY</td><td>Lilly(Eli) &amp; Co</td><td>404</td><td>$1.73000</td><td>0</td><td>698.92</td><td>USD / 1.00000</td><td>Dividends</td><td></td></tr>
<tr><td>11/09/2026 15:35</td><td>Market - Buy</td><td>Equities</td><td>AAPL</td><td>Apple Inc</td><td>1000</td><td>$350.81000</td><td>-10</td><td>-350,810.00</td><td>USD / 1.00000</td><td>n/a</td><td></td></tr>
<tr><td>11/09/2026 14:14</td><td>Limit - Sell</td><td>Equities</td><td>SN</td><td>SharkNinja Inc.</td><td>-935</td><td>$229.75000</td><td>-10</td><td>214,816.25</td><td>USD / 1.00000</td><td>n/a</td><td></td></tr></table>"""
RANK = """<table><tr><th>Rank</th><th>User</th><th>Market Value</th><th>Portfolio Value</th><th>Trades Made</th><th>% Return</th></tr>
<tr><td>3</td><td>Shisa26</td><td>3,825,372.58</td><td>4,053,816.48</td><td>96</td><td>1.35%</td></tr></table>"""


def rows(html):
    t = BeautifulSoup(html, "html.parser").find("table")
    return [[c.get_text(" ", strip=True) for c in tr.find_all(["th", "td"])] for tr in t.find_all("tr")]


class RealPages(unittest.TestCase):
    def test_positions_have_cost_basis(self):
        from stocktrak.browser import extract_entries
        e = {x.ticker: x for x in extract_entries(POSITIONS)}
        self.assertEqual(e["NVDA"].avg_price, 196.20)
        self.assertEqual(e["NEE"].quantity, 3000.0)
        self.assertEqual(e["NVDA"].market_price, 162.85)

    def test_transactions_use_price_paid_and_skip_dividends(self):
        from stocktrak.transactions import parse_html
        r = parse_html(TX, "browser", "America/New_York")
        self.assertEqual([x["ticker"] for x in r.rows], ["SN", "AAPL"])
        self.assertEqual(r.rows[0]["type"], "sell")
        self.assertEqual(r.rows[0]["price"], Decimal("229.75"))
        self.assertEqual(r.rows[0]["fees"], Decimal(10))
        self.assertEqual(r.ignored_other, 1)
        self.assertFalse([i for i in r.issues if "derived" in i], r.issues)

    def test_ranking_page_parses_and_cash_is_value_minus_market_value(self):
        from competition.ranking import parse_rows
        from competition.report import cash_from_ranking_raw
        h, *body = rows(RANK)
        rec = parse_rows(h, body).records[0]
        self.assertEqual(rec["username"], "Shisa26")
        self.assertEqual(rec["value"], Decimal("4053816.48"))
        self.assertEqual(rec["market_value"], Decimal("3825372.58"))
        mv = cash_from_ranking_raw(rec["raw"])
        self.assertEqual(rec["value"] - mv, Decimal("228443.90"))  # equals the dashboard's Cash Balance
        self.assertIsNone(cash_from_ranking_raw(json.dumps({"Value": "1"})))

    def test_stocktrak_industry_names_classify(self):
        from risk.rules import normalize_sector
        self.assertEqual(normalize_sector("Electronic Technology").strategy, "aggressive")
        self.assertEqual(normalize_sector("Health Services").strategy, "conservative")
        self.assertEqual(normalize_sector("Utilities").strategy, "conservative")
        self.assertIsNone(normalize_sector("Retail Trade").strategy)  # ambiguous on purpose


if __name__ == "__main__":
    unittest.main()


class Pagination(unittest.IsolatedAsyncioTestCase):
    async def test_second_page_is_merged_and_failure_is_reported(self):
        from stocktrak.browser import extract_entries, fetch_all_positions, total_pages

        self.assertEqual(total_pages("<nav>Page 1 of 2 Next</nav>"), 2)
        self.assertEqual(total_pages("<p>nothing</p>"), 1)
        first = extract_entries(POSITIONS)

        class Page:  # stands in for a Playwright page
            def __init__(self, fail=False): self.fail = fail
            async def evaluate(self, js, args):
                if self.fail:
                    raise RuntimeError("boom")
                idx = args[1]["pageIndex"]
                body = POSITIONS if idx == 1 else POSITIONS.replace("NVDA", "MU").replace("NEE", "HCA")
                return {"Html": body, "TotalPages": 2, "ShowNext": idx < 2}

        merged, issues = await fetch_all_positions(Page(), first, 2)
        self.assertEqual(sorted(e.ticker for e in merged), ["HCA", "MU", "NEE", "NVDA"])
        self.assertEqual(issues, [])
        part, issues = await fetch_all_positions(Page(fail=True), first, 2)
        self.assertEqual(len(part), 2)
        self.assertIn("INCOMPLETE", issues[0])


class Snapshot(unittest.TestCase):
    def test_account_snapshot(self):
        from stocktrak.parsing import parse_account_snapshot
        s = parse_account_snapshot("<div>Portfolio Value $4,053,816.48 Portfolio Return 1.35% Cash Balance $228,443.90 "
                                   "Buying Power $228,443.90 Trades Made 96 / 400 Open Positions</div>")
        self.assertEqual(s["cash"], 228443.90)
        self.assertEqual((s["trades_used"], s["trades_limit"]), (96, 400))
        self.assertEqual(parse_account_snapshot("<p>nothing</p>"), {})


class TxPagination(unittest.IsolatedAsyncioTestCase):
    async def test_all_pages_are_combined(self):
        from types import SimpleNamespace
        from stocktrak.browser import BrowserAdapter

        older = TX.replace("11/13/2026", "11/02/2026").replace("11/09/2026", "11/01/2026")

        class Page:
            fail = False
            async def evaluate(self, js, args=None):
                if args is None:
                    return {"from": "10/20/2026", "to": "11/15/2026", "account": "1", "type": "All"}
                if self.fail:
                    raise RuntimeError("x")
                return {"Html": older}

        cfg = SimpleNamespace(stocktrak_timezone="America/New_York")
        full = await BrowserAdapter(cfg)._all_transaction_pages(Page(), TX, 2)
        self.assertEqual(len(full.rows), 4)
        self.assertEqual([r["ticker"] for r in full.rows][0], "SN")  # chronological, oldest first
        p = Page(); p.fail = True
        part = await BrowserAdapter(cfg)._all_transaction_pages(p, TX, 2)
        self.assertEqual(len(part.rows), 2)
        self.assertTrue(any("MISSING" in i for i in part.issues))
