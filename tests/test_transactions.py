import asyncio
import os
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from database import MIGRATIONS, Database
from models import StockEntry
from risk.rules import map_finnhub_industry
from stocktrak.base import AdapterError, ImportResult
from stocktrak.csv_import import CsvAdapter
from stocktrak.ledger import reconstruct
from stocktrak.reconcile import build_positions
from stocktrak.transactions import TxnParseError, normalize_type, parse_csv, parse_html, parse_when
from tests.helpers import tmpdb
from tests.test_risk import LLY, MU, RH, T0

D = Decimal
HDR = "Date,Symbol,Type,Quantity,Price,Commission\n"


def rows(csv_body, header=HDR, **kw):
    return parse_csv(header + csv_body, **kw).rows


MU3 = rows("2026-10-20,MU,Buy,10,882.50,0\n2026-10-21,MU,Buy,5,909.00,0\n2026-10-22,MU,Buy,5,920.00,0\n")


class Parsing(unittest.TestCase):
    def test_columns_types_and_order(self):
        newest_first = "2026-10-22,MU,Buy,5,920,0\n2026-10-21,MU,buy,5,909,0\n2026-10-20,mu,BUY,10,882.50,0\n"
        got = rows(newest_first)
        self.assertEqual([(r["executed_at"].day, r["quantity"], r["price"]) for r in got], [(20, D(10), D("882.5")), (21, D(5), D(909)), (22, D(5), D(920))])
        self.assertEqual([r["seq"] for r in got], [0, 1, 2])  # normalised to chronological regardless of page order
        self.assertEqual(str(got[2]["price"]), "920")  # no exponent notation
        self.assertEqual(rows("2026-10-20,MU,Buy,10,882.50,0\n2026-10-21,MU,Buy,5,909,0\n")[0]["price"], D("882.5"))

    def test_type_normalisation(self):
        for raw, expect in (("Buy", "buy"), ("BUY", "buy"), ("Purchase", "buy"), ("Bought", "buy"), ("Market Buy", "buy"), ("Sell", "sell"),
                            ("Sold", "sell"), ("Limit Sell", "sell"), ("Sell Short", "short"), ("Short", "short"),
                            ("Buy to Cover", "cover"), ("Cover", "cover"), ("Dividend", "other"), ("Deposit", "other"), ("", "other")):
            self.assertEqual(normalize_type(raw), expect, raw)

    def test_ids_are_stable_unique_and_identical_fills_are_both_kept(self):
        body = "2026-10-20,MU,Buy,10,882.50,0\n2026-10-20,MU,Buy,10,882.50,0\n"
        a, b = rows(body), rows(body)
        self.assertEqual([r["id"] for r in a], [r["id"] for r in b])  # deterministic across imports
        self.assertEqual(len({r["id"] for r in a}), 2)  # two identical executions are two transactions
        self.assertTrue(all(r["id_synthetic"] for r in a))
        withid = rows("2026-10-20,MU,Buy,10,882.50,0,T-1001\n", header=HDR.strip() + ",Transaction ID\n")
        self.assertEqual((withid[0]["id"], withid[0]["id_synthetic"]), ("st:T-1001", False))

    def test_dates_timezones_and_formats(self):
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("America/New_York")
        self.assertEqual(parse_when("10/22/2026 10:30 AM", tz).isoformat(), "2026-10-22T14:30:00+00:00")  # EDT -> UTC
        self.assertEqual(parse_when("2026-12-01 10:30:00", tz).isoformat(), "2026-12-01T15:30:00+00:00")  # EST
        self.assertEqual(parse_when("Oct 22, 2026 10:30 AM", tz).day, 22)
        self.assertEqual(parse_when("25/10/2026", tz).month, 10)  # day-first only when month-first is impossible
        self.assertEqual(parse_when("03/04/2026", tz).month, 3)  # ambiguous: US month-first
        self.assertIsNone(parse_when("garbage", tz))

    def test_fees_negatives_derived_price_and_bad_rows(self):
        p = parse_csv("Date,Symbol,Type,Quantity,Price,Fees,Total\n2026-10-20,MU,Buy,10,,(4.95),\"$8,825.00\"\n"
                      "2026-10-21,MU,Sell,-5,950,1,\n2026-10-22,???,Buy,1,1,0,\n2026-10-23,MU,Buy,0,5,0,\n2026-10-24,MU,Dividend,,,,2\n")
        self.assertEqual([(r["type"], r["quantity"], r["price"], r["fees"]) for r in p.rows],
                         [("buy", D(10), D("882.5"), D("4.95")), ("sell", D(5), D(950), D(1))])
        self.assertEqual(p.ignored_other, 1)
        self.assertEqual(len(p.issues), 3)  # derived price noted, unreadable symbol, zero quantity: nothing silently invented
        self.assertTrue(any("derived" in i for i in p.issues))

    def test_missing_columns_raise_clearly(self):
        with self.assertRaises(TxnParseError) as cm:
            parse_csv("Foo,Bar\n1,2\n")
        self.assertIn("no header row", str(cm.exception))
        with self.assertRaises(TxnParseError):
            parse_csv("Date,Symbol,Quantity\n2026-10-20,MU,5\n")  # no Type

    def test_html_table(self):
        html = ("<table><tr><th>Date</th><th>Symbol</th><th>Action</th><th>Shares</th><th>Execution Price</th></tr>"
                "<tr><td>10/21/2026</td><td>MU</td><td>Buy</td><td>5</td><td>$909.00</td></tr></table>")
        (r,) = parse_html(html).rows
        self.assertEqual((r["ticker"], r["quantity"], r["price"], r["source"]), ("MU", D(5), D(909), "browser"))
        self.assertIsNone(parse_html("<div>no table here</div>"))


class RealExportFormat(unittest.TestCase):
    """Mirrors the column names/formats of a real StockTrak 'TransactionHistory_*.csv' export (values are synthetic)."""
    HEADER = "Symbol,TransactionType,CompanyName,Exchange,Quantity,FXRate,Currency,SecurityType,Price,Amount,CreateDate\r\n"
    BODY = ('MU,Market - Buy,Micron Technology Inc.,US,10,1.00,USD,Equities,$100.5000,"-$1,005.0000",11/02/2026 - 13:01\r\n'
            'MSFT,Market - Sell,Microsoft Corporation,US,-4,1.00,USD,Equities,$500.0000,"$2,000.0000",11/02/2026 - 12:51\r\n'
            'MSFT,Limit - Buy,Microsoft Corporation,US,10,1.00,USD,Equities,"$1,400.2500","-$14,002.5000",11/01/2026 - 09:45\r\n'
            'KO,Stop - Buy,Coca-Cola Co,US,5,1.00,USD,Equities,$60.0000,-$300.0000,10/31/2026 - 15:59\r\n'
            'KO,Limit - Sell,Coca-Cola Co,US,-5,1.00,USD,Equities,$61.0000,$305.0000,10/31/2026 - 16:00\r\n')

    def test_real_headers_dates_and_order_types_parse(self):
        p = parse_csv(self.HEADER + self.BODY)
        self.assertEqual((len(p.rows), p.issues, p.ignored_other), (5, [], 0))
        self.assertEqual([(r["ticker"], r["type"], r["quantity"]) for r in p.rows],
                         [("KO", "buy", D(5)), ("KO", "sell", D(5)), ("MSFT", "buy", D(10)), ("MSFT", "sell", D(4)), ("MU", "buy", D(10))])  # newest-first page -> chronological
        mu = [r for r in p.rows if r["ticker"] == "MU"][0]
        self.assertEqual((mu["price"], mu["company"], mu["total"]), (D("100.5"), "Micron Technology Inc.", D(1005)))
        self.assertEqual(mu["executed_at"].isoformat(), "2026-11-02T18:01:00+00:00")  # 13:01 America/New_York (EST) -> UTC
        self.assertEqual([r["price"] for r in p.rows if r["ticker"] == "MSFT"][0], D("1400.25"))  # "$1,400.2500" thousands separator
        L = reconstruct(p.rows)
        self.assertEqual((L["MSFT"].quantity, L["MSFT"].avg_entry, L["KO"].is_open), (D(6), D("1400.25"), False))

    def test_parser_rejects_the_real_format_only_when_columns_are_really_missing(self):
        with self.assertRaises(TxnParseError):
            parse_csv("Symbol,CompanyName,Quantity,Price\nMU,Micron,10,5\n")


class Ledger(unittest.TestCase):
    def test_weighted_average_entry_of_the_spec_example(self):
        L = reconstruct(MU3)["MU"]
        self.assertEqual((L.quantity, L.cost, L.avg_entry), (D(20), D(17970), D("898.5")))
        self.assertEqual(D(17970) / D(20), D("898.5"))  # (10*882.50 + 5*909 + 5*920) / 20

    def test_fees_in_cost_basis(self):
        L = reconstruct(rows("2026-10-20,MU,Buy,10,100,2\n2026-10-21,MU,Buy,10,120,2\n"))["MU"]
        self.assertEqual((L.avg_entry, L.cost_basis(True), L.cost_basis(False)), (D(110), D("110.2"), D(110)))

    def test_partial_sale_average_cost(self):
        t = rows("2026-10-20,MU,Buy,10,100,0\n2026-10-21,MU,Buy,10,120,0\n2026-10-22,MU,Sell,5,130,1\n2026-10-23,MU,Buy,5,140,0\n")
        mid = reconstruct(t[:3])["MU"]
        self.assertEqual((mid.quantity, mid.avg_entry, mid.realized_pnl), (D(15), D(110), D(99)))  # (130-110)*5 - 1 fee
        end = reconstruct(t)["MU"]
        self.assertEqual((end.quantity, end.avg_entry), (D(20), D("117.5")))  # (15*110 + 5*140) / 20

    def test_partial_sale_fifo(self):
        t = rows("2026-10-20,MU,Buy,10,100,0\n2026-10-21,MU,Buy,10,120,0\n2026-10-22,MU,Sell,5,130,0\n")
        L = reconstruct(t, "fifo")["MU"]
        self.assertEqual((L.quantity, L.realized_pnl, L.avg_entry), (D(15), D(150), D("113.333333")))  # oldest lot consumed first
        self.assertEqual(reconstruct(t, "average")["MU"].avg_entry, D(110))  # the two methods genuinely differ

    def test_full_closure_and_reopening_start_clean(self):
        t = rows("2026-10-20,MU,Buy,10,100,0\n2026-10-21,MU,Sell,10,110,0\n2026-10-22,MU,Buy,5,200,0\n")
        closed = reconstruct(t[:2])["MU"]
        self.assertEqual((closed.is_open, closed.avg_entry, closed.realized_pnl), (False, None, D(100)))
        for method in ("average", "fifo"):
            L = reconstruct(t, method)["MU"]
            self.assertEqual((L.quantity, L.avg_entry, L.realized_pnl), (D(5), D(200), D(100)), method)  # not blended with the old lot

    def test_closing_leaves_no_decimal_residue(self):
        # 1 @ 333.33 + 2 @ 333.335 = 1000.00 over 3 shares: 1000/3*3 is not exactly 1000 in decimal arithmetic
        t = rows("2026-10-20,MU,Buy,1,333.33,0.01\n2026-10-20,MU,Buy,2,333.335,0.02\n2026-10-21,MU,Sell,3,340,0\n")
        for method in ("average", "fifo"):
            L = reconstruct(t, method)["MU"]
            self.assertEqual((L.quantity, L.cost, L.fees, L.is_open), (D(0), D(0), D(0), False), method)

    def test_anomalies_oversell_and_shorts_are_reported_not_hidden(self):
        L = reconstruct(rows("2026-10-20,MU,Buy,5,100,0\n2026-10-21,MU,Sell,8,110,0\n"))["MU"]
        self.assertEqual((L.quantity, len(L.anomalies)), (D(0), 1))
        S = reconstruct(rows("2026-10-20,XYZ,Sell Short,10,50,0\n"))["XYZ"]
        self.assertEqual((S.is_open, S.short_qty), (False, D(10)))
        self.assertTrue(any("SHORT" in a for a in S.anomalies))

    def test_tickers_are_independent(self):
        ls = reconstruct(rows("2026-10-20,MU,Buy,10,100,0\n2026-10-20,LLY,Buy,2,800,0\n2026-10-21,MU,Sell,10,120,0\n"))
        self.assertEqual((ls["MU"].is_open, ls["LLY"].is_open, ls["LLY"].avg_entry), (False, True, D(800)))


def shown(t, qty, avg, **kw):
    return StockEntry(t, kw.pop("name", None), qty, avg, **kw)


class Reconcile(unittest.TestCase):
    PARTIAL = rows("2026-10-20,MU,Buy,10,100,0\n2026-10-21,MU,Buy,10,120,0\n2026-10-22,MU,Sell,5,130,0\n")  # avg 110, fifo 113.33

    def test_matching_display_reconciles_and_uses_transactions(self):
        entries, meta, recon = build_positions([shown("MU", 15.0, 110.0)], self.PARTIAL)
        self.assertEqual((entries[0].avg_price, entries[0].quantity), (110.0, 15.0))
        self.assertEqual((meta["MU"]["cost_source"], meta["MU"]["recon_status"], recon[0]["status"]), ("transactions", "reconciled", "reconciled"))

    def test_displayed_average_that_is_not_the_entry_price_is_overridden_and_explained(self):
        entries, meta, recon = build_positions([shown("MU", 15.0, 113.333333)], self.PARTIAL, method="average")
        self.assertEqual(entries[0].avg_price, 110.0)  # the ACTUAL entry price from the transactions drives the risk rules
        self.assertEqual(meta["MU"]["recon_status"], "cost_differs")
        self.assertIn("fifo cost", meta["MU"]["recon_detail"])  # cause identified: StockTrak's figure equals FIFO
        _, m2, _ = build_positions([shown("MU", 15.0, 113.333333)], self.PARTIAL, method="fifo")
        self.assertEqual(m2["MU"]["recon_status"], "reconciled")
        e3, m3, _ = build_positions([shown("MU", 15.0, 113.333333)], self.PARTIAL, preference="stocktrak")
        self.assertEqual((e3[0].avg_price, m3["MU"]["cost_source"]), (113.333333, "stocktrak_display"))  # explicit preference honoured

    def test_unexplained_difference_is_flagged_unresolved(self):
        _, meta, _ = build_positions([shown("MU", 15.0, 50.0)], self.PARTIAL)
        self.assertEqual(meta["MU"]["recon_status"], "cost_differs")
        self.assertIn("unresolved", meta["MU"]["recon_detail"])

    def test_quantity_mismatch_uses_stocktrak_and_flags(self):
        entries, meta, recon = build_positions([shown("MU", 40.0, 95.0)], self.PARTIAL)
        self.assertEqual((entries[0].quantity, entries[0].avg_price, meta["MU"]["recon_status"], meta["MU"]["cost_source"]),
                         (40.0, 95.0, "qty_mismatch", "stocktrak_display"))
        self.assertIn("incomplete", recon[0]["detail"])

    def test_no_transactions_is_unverified_and_closed_or_undisplayed_are_not_monitored(self):
        e, m, r = build_positions([shown("LLY", 5.0, 800.0)], self.PARTIAL)
        self.assertEqual(sorted(x.ticker for x in e), ["LLY"])  # MU is open per transactions but not displayed: not monitored
        self.assertEqual((m["LLY"]["recon_status"], m["LLY"]["cost_source"]), ("no_transactions", "stocktrak_display"))
        self.assertIn("not_displayed", {x["status"] for x in r})
        closed = rows("2026-10-20,MU,Buy,10,100,0\n2026-10-21,MU,Sell,10,110,0\n")
        self.assertEqual(build_positions([], closed)[0], [])  # fully sold: nothing to monitor

    def test_holdings_unavailable_falls_back_to_transactions_only(self):
        e, m, _ = build_positions(None, MU3)
        self.assertEqual((e[0].ticker, e[0].quantity, e[0].avg_price, m["MU"]["recon_status"]), ("MU", 20.0, 898.5, "transactions_only"))


class Adapters(unittest.TestCase):
    def test_csv_adapter_transactions_with_and_without_portfolio(self):
        d = Path(tempfile.mkdtemp())
        (d / "transactions.csv").write_text(HDR + "2026-10-20,MU,Buy,10,882.50,0\n2026-10-21,MU,Buy,10,914.50,0\n2026-10-22,KO,Dividend,,,\n")
        res = asyncio.run(CsvAdapter(d).fetch())  # transactions only: holdings derived from the history
        self.assertEqual((len(res.transactions), res.holdings_known, [(h.ticker, h.quantity, h.avg_price) for h in res.holdings]),
                         (2, False, [("MU", 20.0, 898.5)]))
        self.assertTrue(any("non-trade" in i for i in res.issues))
        (d / "portfolio.csv").write_text("Symbol,Quantity,Average Price\nMU,20,700\n")
        res = asyncio.run(CsvAdapter(d).fetch())
        self.assertEqual((res.holdings_known, res.holdings[0].avg_price, len(res.transactions)), (True, 700.0, 2))
        (d / "transactions.csv").write_text("Foo,Bar\n1,2\n")
        with self.assertRaises(AdapterError):
            asyncio.run(CsvAdapter(d).fetch())


class Database_(unittest.TestCase):
    def test_idempotent_import_and_conflicts_never_overwrite(self):
        db, path = tmpdb()
        self.assertEqual(db.txn_save(MU3), {"new": 3, "unchanged": 0, "conflicts": 0})
        self.assertEqual(db.txn_save(MU3), {"new": 0, "unchanged": 3, "conflicts": 0})
        edited = [dict(MU3[0], price=D("1"))] + MU3[1:]  # same id, different content
        self.assertEqual(db.txn_save(edited)["conflicts"], 1)
        self.assertEqual(db.txn_list("MU")[0]["price"], "882.5")  # original history kept
        self.assertEqual(db.issues_recent(1)[0]["kind"], "transaction_conflict")
        db.close()
        self.assertEqual(Database(path).txn_count(), 3)  # persisted

    def test_migration_from_v4(self):
        import sqlite3
        d = tempfile.mkdtemp()
        c = sqlite3.connect(f"{d}/o.db")
        c.executescript("".join(MIGRATIONS[:4]) + "PRAGMA user_version=4;")
        c.execute("INSERT INTO risk_positions(position_key,ticker,first_seen,last_seen,updated_at) VALUES('default:MU','MU','x','x','x')")
        c.commit(); c.close()
        db = Database(f"{d}/o.db")
        self.assertEqual(db._one("PRAGMA user_version")[0], len(MIGRATIONS))
        self.assertEqual(db.risk_positions()[0]["cost_source"], None)  # old rows survive with the new columns


class EndToEnd(unittest.IsolatedAsyncioTestCase):
    async def sync(self, h, displayed, txns=None, **kw):
        h.sched.adapter = type("A", (), {"fetch": lambda self_: asyncio.sleep(0, ImportResult(displayed, [], "test", txns, **kw))})()
        return await h.mon.sync()

    async def test_alerts_use_actual_transaction_cost_not_the_displayed_average(self):
        h = RH()
        await self.sync(h, [StockEntry("MU", "Micron Technology", 20.0, 700.0, sector="Technology")], MU3)  # displayed avg is misleading
        pos = h.db.risk_positions()[0]
        self.assertEqual((pos["avg_cost"], pos["cost_source"], pos["recon_status"]), ("898.5", "transactions", "cost_differs"))
        await h.tick("997.34")  # +11.0% vs the REAL entry (it would be +42% vs the displayed 700)
        (a,) = h.alerts()
        self.assertEqual((a["kind"], a["side"], a["avg_cost"]), ("threshold", "take_profit", "898.5"))
        self.assertEqual(Decimal(a["return_pct"]).quantize(D("0.01")), D("11.00"))
        self.assertEqual(D(a["pnl"]), (D("997.34") - D("898.5")) * 20)  # unrealized P/L = (price - cost) * quantity
        self.assertIn("transactions", a["cost_source"])
        self.assertEqual(a["price_source"], "Fake Feed")

    async def test_partial_sale_then_alert_uses_remaining_quantity_and_unchanged_average(self):
        h = RH()
        txns = rows("2026-10-20,MU,Buy,10,100,0\n2026-10-21,MU,Buy,10,120,0\n2026-10-22,MU,Sell,5,130,0\n")
        await self.sync(h, [StockEntry("MU", "Micron", 15.0, 110.0, sector="Technology")], txns)
        pos = h.db.risk_positions()[0]
        self.assertEqual((pos["quantity"], pos["avg_cost"], pos["recon_status"]), ("15.0", "110.0", "reconciled"))
        await h.tick("122")  # +10.9% vs 110 -> assessment (aggressive 8..11)
        (a,) = h.alerts()
        self.assertEqual((a["kind"], a["quantity"]), ("assessment", "15.0"))
        self.assertEqual(D(a["pnl"]), D(12) * 15)

    async def test_closed_then_reopened_position(self):
        h = RH()
        buy, sell = "2026-10-20,MU,Buy,10,100,0\n", "2026-10-21,MU,Sell,10,110,0\n"
        await self.sync(h, [StockEntry("MU", "Micron", 10.0, 100.0, sector="Technology")], rows(buy))
        await h.tick("109")
        self.assertEqual(len(h.alerts()), 1)
        await self.sync(h, [StockEntry("OTHER", "x", 1.0, 1.0, sector="Energy")], rows(buy + sell))  # MU sold out
        self.assertEqual([p["ticker"] for p in h.db.risk_positions()], ["OTHER"])
        self.assertEqual(h.db.risk_state("default:MU")["status"], "closed")
        reopen = "2026-10-22,MU,Buy,5,200,0\n"
        await self.sync(h, [StockEntry("MU", "Micron", 5.0, 200.0, sector="Technology")], rows(buy + sell + reopen))
        self.assertEqual(h.db.risk_positions()[-1]["avg_cost"], "200.0")  # fresh position at its own price
        await h.tick("218", off=60)  # +9% vs 200 -> a NEW assessment (state was cleared on closure)
        self.assertEqual(len(h.alerts()), 2)

    async def test_resync_is_idempotent_and_records_import_issues(self):
        h = RH()
        for _ in range(2):
            await self.sync(h, [StockEntry("MU", "Micron", 20.0, 898.5, sector="Technology")], MU3, issues=["row 7: unreadable"])
        self.assertEqual(h.db.txn_count(), 3)
        self.assertEqual(h.db.recon_all()[0]["status"], "reconciled")
        self.assertTrue(any("unreadable" in i["detail"] for i in h.db.issues_recent()))

    async def test_failed_transaction_page_does_not_lose_stored_history(self):
        h = RH()
        await self.sync(h, [StockEntry("MU", "Micron", 20.0, 898.5, sector="Technology")], MU3)
        await self.sync(h, [StockEntry("MU", "Micron", 20.0, 898.5, sector="Technology")], None, issues=["transactions page: layout differs"])
        self.assertEqual((h.db.txn_count(), h.db.risk_positions()[0]["cost_source"]), (3, "transactions"))  # history from earlier syncs still used


class SectorFromFinnhub(unittest.IsolatedAsyncioTestCase):
    async def test_profile_industry_mapping_priority_and_unambiguity(self):
        self.assertEqual(map_finnhub_industry("Semiconductors").sector, "Technology")
        self.assertEqual(map_finnhub_industry("Banking").strategy, "aggressive")
        self.assertEqual(map_finnhub_industry("Pharmaceuticals").strategy, "conservative")
        self.assertEqual(map_finnhub_industry("Utilities").strategy, "conservative")  # conservative per the current spec
        for amb in ("Retail", "Media", "Real Estate", "Consumer products", "Beverages", "Food Products", "", None, "Space Tourism"):
            self.assertIsNone(map_finnhub_industry(amb).strategy, amb)  # never guessed (Beverages = Consumer Staples: not configured)
        h = RH()
        calls = []

        async def profile(sym):
            calls.append(sym)
            return {"name": sym, "exchange": "NASDAQ", "industry": {"MU": "Semiconductors", "WMT": "Retail"}[sym]}

        h.prov.profile = profile
        # profile is stored by the real provider; emulate that persistence here
        h.mon.provider = h.prov
        await h.load(MU(sector=None), StockEntry("WMT", "Walmart", 5.0, 100.0))
        h.prov.prices.update({"MU": D("112"), "WMT": D("112")})
        orig = h.prov.profile

        async def saving(sym):
            p = await orig(sym)
            h.db.save_profile(sym, p)
            return p

        h.prov.profile = saving
        r = await h.tick(None)
        self.assertEqual(sorted(calls), ["MU", "WMT"])
        self.assertEqual([a["ticker"] for a in h.alerts()], ["MU"])  # MU classified via Finnhub; WMT ('Retail') stays unclassified
        self.assertEqual(h.db.risk_state("default:WMT")["status"], "unclassified")
        pos = next(p for p in h.db.risk_positions() if p["ticker"] == "MU")
        cls = h.mon.classify(pos, {}, {}, {"MU": h.db.get_profile_any_age("MU")})
        self.assertIn("Finnhub industry", cls["source"])
        ov = h.mon.classify(pos, {"MU": {"strategy": "conservative", "sector": None}}, {}, {"MU": {"industry": "Semiconductors"}})
        self.assertEqual(ov["source"], "manual override")  # manual override beats API metadata
        calls.clear()
        await h.tick(None, off=60)
        self.assertNotIn("MU", calls)  # MU's profile is cached in SQLite, not re-requested


if __name__ == "__main__":
    unittest.main()
