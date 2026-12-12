"""Scanner/exporter tests: a REAL Chromium against a LOCAL MOCK site (no internet). The mock is my guess at what such a site looks like;
it proves the tools behave safely and parse correctly, not that StockTrak's real pages match."""
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from config import Config
from database import Database
from stocktrak import scan
from stocktrak.__main__ import build_start_urls
from stocktrak.export import export_targets, finish_transactions, load_overrides
from tests.test_core import GOOD
from tests.test_resilience import LocalServer

TX_HEADER = "Symbol,TransactionType,CompanyName,Exchange,Quantity,FXRate,Currency,SecurityType,Price,Amount,CreateDate\r\n"
TX_CSV = (TX_HEADER + 'MU,Market - Buy,Micron Technology Inc.,US,10,1.00,USD,Equities,$100.5000,"-$1,005.0000",10/20/2026 - 10:00\r\n'
          'MU,Market - Sell,Micron Technology Inc.,US,-4,1.00,USD,Equities,$110.0000,$440.0000,10/21/2026 - 11:30\r\n')
RANK_CSV = ("UserName,Value,Rank,PctReturn,SharpeRatio,CreateDate,TradesMade,UserID,Alpha,Beta,IsActive\r\n"
            'Shisa26,"$1,050,000.00",3,5.0,1.2,11/03/2026 - 17:00,7,11,0.1,1.0,True\r\nOther School,"$1,078,000.00",1,7.8,1.9,11/03/2026 - 17:00,12,12,0.2,0.9,True\r\n')


def html(body, title="Page"):
    return f"<!doctype html><html><head><title>{title}</title></head><body>{body}</body></html>".encode()


DASH = html('<nav><a href="/account/transactionhistory">Transaction History</a><a href="/account/ranking">Ranking</a><a href="/account/logout">Log out</a>'
            '<a href="/trade/place-order">Place order</a><a href="/files/report.pdf">Statement</a><a href="https://evil.example/x">Partner</a><a href="#">Menu</a></nav>'
            '<h1>Welcome Shisa26</h1><h2>Account 1234567890</h2><input type="text" name="q" value="SECRET-VALUE-123" placeholder="Search">'
            '<a href="/user/101">Member one</a><a href="/user/202">Member two</a>'
            '<table id="pos"><thead><tr><th>Symbol</th><th>Quantity</th></tr></thead><tbody><tr><td>MU</td><td>10</td></tr></tbody></table>'
            "<script>fetch('/api/portfolio?acct=999').then(r=>r.json()).then(d=>{});</script>", "Dashboard - john@example.com")
TXPAGE = html('<h1>Transaction History</h1><label for="from">From</label><input type="date" id="from" name="fromDate"><input type="date" name="toDate">'
              '<select name="pageSize" aria-label="Rows per page"><option>10</option><option>25</option></select>'
              '<table><thead><tr><th>Symbol</th><th>TransactionType</th><th>CompanyName</th><th>Exchange</th><th>Quantity</th><th>FXRate</th><th>Currency</th><th>SecurityType</th><th>Price</th><th>Amount</th><th>CreateDate</th></tr></thead>'
              '<tbody><tr><td>MU</td><td>Market - Buy</td><td>Micron Technology Inc.</td><td>US</td><td>10</td><td>1.00</td><td>USD</td><td>Equities</td><td>$100.5000</td><td>-$1,005.0000</td><td>10/20/2026 - 10:00</td></tr>'
              '<tr><td>MU</td><td>Market - Sell</td><td>Micron Technology Inc.</td><td>US</td><td>-4</td><td>1.00</td><td>USD</td><td>Equities</td><td>$110.0000</td><td>$440.0000</td><td>10/21/2026 - 11:30</td></tr></tbody></table>'
              '<ul class="pagination"><li>Prev</li><li>1</li><li>2</li><li>Next</li></ul><a id="exportBtn" class="btn" href="/download/tx.csv" download>Export to Excel</a>')
RANKPAGE = html('<h1>Ranking</h1><table><thead><tr><th>UserName</th><th>Value</th><th>Rank</th></tr></thead><tbody><tr><td>Other School</td><td>$1,078,000.00</td><td>1</td></tr></tbody></table>'
                "<button id='rk' onclick=\"location.href='/download/rank.csv'\">Export</button>")
LOGIN = html('<form method="post" action="/login"><input type="text" name="user"><input type="password" name="pw"><button>Sign in</button></form>')


def csv_reply(h, body, name):
    h.reply(200, body.encode(), {"Content-Type": "text/csv", "Content-Disposition": f'attachment; filename="{name}"'})


def mock_site(srv):
    ok = lambda body: (lambda h, n: h.reply(200, body, {"Content-Type": "text/html; charset=utf-8", "Set-Cookie": "session=SUPERSECRETCOOKIE; Path=/"}))  # noqa: E731
    r = srv.routes
    r["/dashboard/standard"], r["/account/transactionhistory"], r["/account/ranking"], r["/login"] = ok(DASH), ok(TXPAGE), ok(RANKPAGE), ok(LOGIN)
    for p in ("/account/logout", "/trade/place-order", "/files/report.pdf", "/user/101", "/user/202"):
        r[p] = ok(html(f"<h1>{p}</h1>"))
    r["/api/portfolio"] = lambda h, n: h.reply(200, json.dumps({"positions": [{"symbol": "MU", "qty": 10, "price": "$882.50", "asOf": "2026-11-03T10:00:00"}], "cash": "1,234.00"}).encode(), {"Content-Type": "application/json"})
    r["/download/tx.csv"] = lambda h, n: csv_reply(h, TX_CSV, "TransactionHistory_2026-11-03.csv")
    r["/download/rank.csv"] = lambda h, n: csv_reply(h, RANK_CSV, "Ranking_2026-11-03.csv")


def make_cfg(base: Path, server_url: str):
    c = Config.load(GOOD, use_dotenv=False)
    return replace(c, db_path=str(base / "bot.db"), csv_dir=base / "import", stocktrak_profile_dir=base / "profile", stocktrak_headless=True,
                   stocktrak_portfolio_url=f"{server_url}/dashboard/standard", stocktrak_transactions_url=f"{server_url}/account/transactionhistory",
                   competition=replace(c.competition, ranking_url=f"{server_url}/account/ranking"))


class Helpers(unittest.TestCase):
    def test_navigation_safety(self):
        hosts = {"app.test"}
        for url, text, ok in (("https://app.test/account/ranking", "Ranking", True), ("https://app.test/account/logout", "x", False), ("https://app.test/a", "Log out", False),
                              ("https://app.test/trade/place-order", "x", False), ("https://app.test/watch?action=delete&id=1", "x", False),
                              ("https://app.test/files/x.pdf", "Statement", False), ("https://other.test/x", "x", False), ("mailto:a@b.c", "x", False),
                              ("https://app.test/x", "Buy shares", False), ("https://app.test/positions", "Positions", True), ("https://app.test/account/transactionhistory", "History", True)):
            self.assertEqual(scan.is_safe_navigation(url, text, hosts)[0], ok, (url, text))

    def test_masks_redaction_templates_and_schema(self):
        self.assertEqual(scan.mask_cell("$1,405.1000"), "$9,999.9999")
        self.assertEqual(scan.mask_cell("Micron Inc."), "Aaaaaa Aaa.")
        self.assertEqual(scan.mask_cell("x" * 100), "a" * 40)
        self.assertEqual(scan.redact("mail a.b@c.com acct 123456789 Shisa26 ok", ("shisa26",)), "mail <email> acct <num> <redacted> ok")
        self.assertEqual(scan.page_key("https://a.test/user/12?id=5&x=1"), scan.page_key("https://a.test/user/987?x=2&id=9"))
        self.assertEqual(scan.display_url("https://a.test/p?token=SECRET&id=7"), "a.test/p?id,token=…")  # parameter NAMES only
        self.assertEqual(scan.json_schema({"a": [{"d": "2026-10-20", "m": "$1,000.00", "n": 5, "f": 1.5, "s": "hello", "b": True, "z": None}]}),
                         {"a": {"_list_of": {"d": "str(date-like)", "m": "str(money/number-like)", "n": "int", "f": "float", "s": "str", "b": "bool", "z": "null"}, "_length": 1}})


class ScanTests(unittest.IsolatedAsyncioTestCase):
    async def run_scan(self, start_path="/dashboard/standard", **kw):
        with LocalServer() as s:
            mock_site(s.srv)
            base = Path(tempfile.mkdtemp())
            cfg = make_cfg(base, s.url)
            opts = scan.ScanOptions(start_urls=[s.url + start_path], delay=0.05, max_pages=12, redact_names=("Shisa26",), **kw)
            report = await scan.run_scan(cfg, opts, out=lambda m: None)
            return report, s.srv.hits, base, cfg

    async def test_scan_follows_only_safe_navigation_and_never_opens_dangerous_links(self):
        report, hits, _, _ = await self.run_scan()
        paths = [p["url"].split("/", 1)[1] for p in report["pages"]]
        self.assertIn("dashboard/standard", paths)
        self.assertIn("account/transactionhistory", paths)
        self.assertIn("account/ranking", paths)
        for bad in ("/account/logout", "/trade/place-order", "/files/report.pdf"):
            self.assertEqual(hits[bad], 0, bad)  # never requested at all
        self.assertEqual(hits["/user/101"] + hits["/user/202"], 1)  # one page per URL template
        reasons = {s["url"].split("/", 1)[-1]: s["reason"] for s in report["skipped"]}
        self.assertIn("do-not-follow", reasons["account/logout"])
        self.assertIn("do-not-follow", reasons["trade/place-order"])
        self.assertIn("file/asset", reasons["files/report.pdf"])
        self.assertEqual(reasons["x"], "other site")  # evil.example/x

    async def test_structure_tables_filters_pagination_and_export_controls_are_found(self):
        report, _, _, _ = await self.run_scan()
        tx = next(p for p in report["pages"] if p["url"].endswith("/account/transactionhistory"))
        t = tx["tables"][0]
        self.assertEqual(t["headers"], ["Symbol", "TransactionType", "CompanyName", "Exchange", "Quantity", "FXRate", "Currency", "SecurityType", "Price", "Amount", "CreateDate"])
        self.assertEqual(t["row_count"], 2)
        self.assertEqual(t["sample_rows"][0][8], "$999.9999")  # price masked but its FORMAT is visible
        self.assertEqual(t["sample_rows"][0][10], "99/99/9999 - 99:99")  # and so is the date format
        exp = [e for e in tx["export_controls"] if "Export" in e["text"]]
        self.assertTrue(exp and exp[0]["href"].endswith("/download/tx.csv") and exp[0]["download"] is True and exp[0]["id"] == "exportBtn")
        self.assertEqual({i["name"] for i in tx["inputs"]}, {"fromDate", "toDate"})
        self.assertEqual(tx["selects"][0]["options"], ["10", "25"])
        self.assertEqual(tx["pagination"][0]["items"], ["Prev", "1", "2", "Next"])
        rk = next(p for p in report["pages"] if p["url"].endswith("/account/ranking"))
        self.assertTrue(any(e["text"] == "Export" and e["tag"] == "button" for e in rk["export_controls"]))

    async def test_nothing_sensitive_leaks_into_the_report(self):
        report, _, base, _ = await self.run_scan()
        blob = json.dumps(report, default=list)
        for secret in ("SECRET-VALUE-123", "SUPERSECRETCOOKIE", "Shisa26", "john@example.com", "1234567890", "Micron", "882.50", "1,234.00", "MU"):
            self.assertNotIn(secret, blob, secret)
        self.assertIn("<email>", blob)
        self.assertIn("<num>", blob)
        self.assertIn("<redacted>", blob)

    async def test_raw_samples_are_opt_in_and_still_redacted(self):
        report, _, _, _ = await self.run_scan(raw_samples=True)
        tx = next(p for p in report["pages"] if p["url"].endswith("/account/transactionhistory"))
        self.assertEqual(tx["tables"][0]["sample_rows"][0][0], "MU")

    async def test_network_capture_records_structure_not_values(self):
        report, _, _, _ = await self.run_scan()
        (e,) = [x for x in report["network"] if x["path"] == "/api/portfolio"]
        self.assertEqual((e["method"], e["params"], e["statuses"]), ("GET", ["acct"], {"200": 1} if "200" in e["statuses"] else {200: 1}))
        self.assertEqual(e["schema"]["positions"]["_list_of"], {"symbol": "str", "qty": "int", "price": "str(money/number-like)", "asOf": "str(date-like)"})
        self.assertEqual(e["schema"]["cash"], "str(money/number-like)")
        self.assertNotIn("882", json.dumps(e))

    async def test_login_page_stops_the_scan_with_instructions(self):
        report, _, _, _ = await self.run_scan(start_path="/login")
        self.assertEqual(report["pages"], [])
        self.assertIn("not logged in", report["stopped"])

    async def test_report_files_and_bundle(self):
        report, _, base, _ = await self.run_scan()
        files = scan.write_report(report, base / "out" / "20261103-120000")
        md = files["markdown"].read_text(encoding="utf-8")
        for need in ("# StockTrak site scan", "Export/download controls", "Transaction History" if False else "account/transactionhistory", "/api/portfolio", "Pages not opened"):
            self.assertIn(need, md)
        import zipfile
        self.assertEqual(sorted(zipfile.ZipFile(files["zip"]).namelist()), ["scan.json", "scan_report.md"])
        self.assertEqual(json.loads(files["json"].read_text())["pages"][0]["url"].split("/")[0].startswith("127.0.0.1"), True)

    async def test_max_pages_is_respected(self):
        with LocalServer() as s:
            mock_site(s.srv)
            cfg = make_cfg(Path(tempfile.mkdtemp()), s.url)
            report = await scan.run_scan(cfg, scan.ScanOptions(start_urls=[s.url + "/dashboard/standard"], delay=0.05, max_pages=2), out=lambda m: None)
            self.assertEqual(len(report["pages"]), 2)

    def test_default_start_urls_cover_the_pages_we_need(self):
        cfg = make_cfg(Path(tempfile.mkdtemp()), "http://127.0.0.1:1")
        urls = build_start_urls(cfg, [])
        self.assertEqual(len(urls), 3)
        self.assertEqual(build_start_urls(cfg, ["http://x/y"]), ["http://x/y"])


class ExportTests(unittest.IsolatedAsyncioTestCase):
    async def run_export(self, names, setup=None, do_import=False):
        with LocalServer() as s:
            mock_site(s.srv)
            base = Path(tempfile.mkdtemp())
            cfg = make_cfg(base, s.url)
            if setup:
                setup(base, s.url)
            log = []
            res = await export_targets(cfg, names, do_import, False, log.append)
            return res, log, base, cfg

    async def test_heuristic_export_downloads_validates_and_imports(self):
        res, log, base, cfg = await self.run_export(["transactions", "ranking"], do_import=True)
        self.assertTrue(all(isinstance(v, Path) and v.exists() for v in res.values()), log)
        tx = base / "import" / "transactions.csv"
        self.assertEqual(tx.read_text(encoding="utf-8-sig").splitlines()[0], TX_HEADER.strip())
        db = Database(cfg.db_path)
        self.assertEqual(db.txn_count(), 2)
        self.assertEqual({r["username"] for r in db.ranking_rows()}, {"Shisa26", "Other School"})
        self.assertTrue(any("2 trade rows" in l for l in log) and any("Shisa26: found" in l for l in log))
        self.assertTrue(any(p.name.startswith("transactions_") for p in (base / "stocktrak_exports").iterdir()))  # the original download is kept

    async def test_export_without_import_stores_nothing_in_the_database(self):
        res, _, base, cfg = await self.run_export(["transactions"])
        self.assertTrue(isinstance(res["transactions"], Path))
        self.assertEqual(Database(cfg.db_path).txn_count(), 0)

    async def test_explicit_steps_override_the_heuristics(self):
        def setup(base, url):
            (base / "stocktrak_export.json").write_text(json.dumps({"transactions": {"steps": ["css=#exportBtn"]}, "ranking": {"steps": ["css=#rk"]}}))
        res, log, _, _ = await self.run_export(["transactions", "ranking"], setup)
        self.assertTrue(all(isinstance(v, Path) for v in res.values()), log)

    async def test_bad_steps_fail_with_an_actionable_message(self):
        def setup(base, url):
            (base / "stocktrak_export.json").write_text(json.dumps({"transactions": {"steps": ["css=#doesNotExist"]}}))
        res, log, _, _ = await self.run_export(["transactions"], setup)
        self.assertNotIsInstance(res["transactions"], Path)
        self.assertTrue(any("matched nothing" in l and "scan" in l for l in log))

    async def test_expired_session_is_reported_not_worked_around(self):
        def setup(base, url):
            (base / "stocktrak_export.json").write_text(json.dumps({"transactions": {"url": url + "/login"}}))
        res, log, _, _ = await self.run_export(["transactions", "ranking"], setup)
        self.assertTrue(any("--stocktrak-login" in l for l in log))
        self.assertNotIn("ranking", res)  # stops at the first login wall instead of trying every page

    def test_override_file_handling(self):
        d = Path(tempfile.mkdtemp())
        self.assertEqual(load_overrides(d / "nope.json"), {})
        (d / "x.json").write_text("not json")
        self.assertEqual(load_overrides(d / "x.json"), {})

    def test_xlsx_transaction_export_is_converted_to_csv(self):
        try:
            import openpyxl
        except ImportError:
            self.skipTest("openpyxl not installed")
        from datetime import datetime
        d = Path(tempfile.mkdtemp())
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(TX_HEADER.strip().split(","))
        ws.append(["MU", "Market - Buy", "Micron", "US", 10, 1.0, "USD", "Equities", 100.5, -1005.0, datetime(2026, 10, 20, 10, 0)])
        path = d / "TransactionHistory.xlsx"
        wb.save(path)
        cfg = make_cfg(d, "http://127.0.0.1:1")
        out = []
        dest = finish_transactions(cfg, path, out.append)
        self.assertTrue(dest.exists() and "1 trade rows" in out[0])


if __name__ == "__main__":
    unittest.main()
