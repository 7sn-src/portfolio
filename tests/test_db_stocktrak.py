import asyncio
import tempfile
import unittest
from pathlib import Path

from database import MIGRATIONS, Database, EmptyImportError
from stocktrak.base import AdapterError
from stocktrak.browser import extract_entries, looks_like_login
from stocktrak.csv_import import CsvAdapter, parse_csv_text, parse_ticker_text
from tests.helpers import E, NOW, tmpdb


class Importing(unittest.TestCase):
    def test_csv_with_preamble_and_dedup(self):
        txt = ("My Portfolio,,\nSymbol,Description,Quantity,Average Price\n"
               "msft,Microsoft Corp,10,$310.50\nMSFT,,5,\naapl,Apple Inc,2,150\n,,,\nNOT A TICKER!!,x,1,1\n")
        r = {e.ticker: e for e in parse_csv_text(txt)}
        self.assertEqual(set(r), {"MSFT", "AAPL"})
        # duplicate rows are separate lots: quantities add up; a lot without a cost makes the combined cost UNKNOWN
        self.assertEqual((r["MSFT"].name, r["MSFT"].quantity, r["MSFT"].avg_price), ("Microsoft Corp", 15.0, None))

    def test_duplicate_lots_are_aggregated_with_weighted_cost(self):
        txt = "Symbol,Quantity,Average Price,Sector,Current Price,Gain/Loss %\nMU,10,100,Technology,110,10\nmu,30,120,,110,5\n"
        (e,) = parse_csv_text(txt)
        self.assertEqual((e.quantity, e.avg_price, e.sector, e.market_price, e.reported_return_pct), (40.0, 115.0, "Technology", 110.0, None))
        (f,) = parse_csv_text(txt.split("\n")[0] + "\nKO,5,60,Consumer Staples,63,5\n")
        self.assertEqual((f.sector, f.market_price, f.reported_return_pct), ("Consumer Staples", 63.0, 5.0))

    def test_ticker_list_and_csv_without_symbol(self):
        self.assertEqual([e.ticker for e in parse_ticker_text("msft, AAPL\nmsft $KO")], ["MSFT", "AAPL", "KO"])
        with self.assertRaises(AdapterError):
            parse_csv_text("a,b\n1,2\n")

    def test_html_fixture(self):
        html = ("<html><body><table><tr><th>Symbol</th><th>Company</th><th>Shares</th></tr>"
                "<tr><td>NVDA</td><td>NVIDIA Corp</td><td>3</td></tr></table></body></html>")
        (e,) = extract_entries(html)
        self.assertEqual((e.ticker, e.name, e.quantity), ("NVDA", "NVIDIA Corp", 3.0))
        self.assertEqual(extract_entries("<p>You have no holdings.</p>"), [])
        self.assertIsNone(extract_entries("<div>layout changed</div>"))
        self.assertTrue(looks_like_login("https://x/y", '<input type="password">'))

    def test_adapter_reads_files_and_requires_one(self):
        d = Path(tempfile.mkdtemp())
        with self.assertRaises(AdapterError):
            asyncio.run(CsvAdapter(d).fetch())
        (d / "portfolio.csv").write_text("Symbol,Name\nMSFT,Microsoft\n")
        (d / "watchlist.txt").write_text("AAPL KO")
        res = asyncio.run(CsvAdapter(d).fetch())
        self.assertEqual(([e.ticker for e in res.holdings], [e.ticker for e in res.watchlist]), (["MSFT"], ["AAPL", "KO"]))


class Persistence(unittest.TestCase):
    def test_overlap_classification_and_restart(self):
        db, path = tmpdb()
        db.apply_import([E("MSFT", "Microsoft", 1, 2.0), E("AAPL")], [E("aapl".upper(), "Apple Inc"), E("KO")], now=NOW)
        db.close()
        db = Database(path)  # simulated restart
        rows = {r["ticker"]: r for r in db.list_stocks()}
        self.assertEqual(set(rows), {"MSFT", "AAPL", "KO"})
        self.assertEqual((rows["AAPL"]["in_portfolio"], rows["AAPL"]["in_watchlist"]), (1, 1))
        self.assertEqual(rows["AAPL"]["company_name"], "Apple Inc")
        self.assertEqual((rows["KO"]["in_portfolio"], rows["KO"]["in_watchlist"]), (0, 1))

    def test_manual_survives_sync_and_is_distinguishable(self):
        db, _ = tmpdb()
        db.add_manual("tsla", "Tesla")
        db.apply_import([E("MSFT")], [], now=NOW)
        db.apply_import([E("AAPL")], [], now=NOW)
        rows = {r["ticker"]: r for r in db.list_stocks()}
        self.assertEqual(set(rows), {"TSLA", "AAPL"})  # MSFT left StockTrak -> untracked, TSLA kept
        self.assertEqual((rows["TSLA"]["manual"], rows["TSLA"]["imported"]), (1, 0))
        self.assertEqual((rows["AAPL"]["manual"], rows["AAPL"]["imported"]), (0, 1))
        self.assertIn("MSFT", {r["ticker"] for r in db.list_stocks(tracked_only=False)})  # never deleted

    def test_remove_semantics(self):
        db, _ = tmpdb()
        db.apply_import([E("MSFT")], [], now=NOW)
        db.add_manual("TSLA")
        self.assertEqual(db.remove_stock("TSLA"), "removed")
        self.assertEqual(db.remove_stock("MSFT"), "disabled")
        self.assertEqual(db.remove_stock("ZZZZ"), "unknown")
        db.apply_import([E("MSFT")], [], now=NOW)  # still disabled after re-sync
        self.assertEqual(db.list_stocks(), [])
        with self.assertRaises(ValueError):
            db.add_manual("<bad>")

    def test_failed_or_empty_import_never_wipes(self):
        db, _ = tmpdb()
        db.apply_import([E("MSFT")], [E("KO")], now=NOW)
        with self.assertRaises(EmptyImportError):
            db.apply_import([], [])
        self.assertEqual({r["ticker"] for r in db.list_stocks()}, {"MSFT", "KO"})
        db.apply_import([], [], allow_empty=True)
        self.assertEqual(db.list_stocks(), [])

    def test_migration_version(self):
        db, path = tmpdb()
        self.assertEqual(db._one("PRAGMA user_version")[0], len(MIGRATIONS))
        db.close()
        self.assertEqual(Database(path)._one("PRAGMA user_version")[0], len(MIGRATIONS))  # idempotent re-open


if __name__ == "__main__":
    unittest.main()
