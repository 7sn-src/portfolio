"""Playwright adapter for StockTrak.

No StockTrak URLs or selectors are hard-coded for the portfolio/watchlist pages. You supply the
page URLs (copied from your own browser after logging in) and the parser looks for any <table>
that has a Symbol/Ticker column header. If StockTrak renders
those pages differently (e.g. non-table grids), use the CSV fallback or adjust
`extract_entries`. Passwords are never stored: you log in by hand (MFA/CAPTCHA included)
and the persistent browser profile keeps the session.
"""
from __future__ import annotations

import re

from bs4 import BeautifulSoup

from models import StockEntry
from stocktrak.base import AdapterError, AuthRequired, ImportResult
from stocktrak.parsing import find_columns, rows_to_entries

LOGIN_URL_HINT = re.compile(r"log-?in|sign-?in|auth", re.I)
EMPTY_HINT = re.compile(r"no (open )?(positions|holdings|stocks|securities)|(watchlist|portfolio) is empty", re.I)


def looks_like_login(url: str, html: str) -> bool:
    soup = BeautifulSoup(html, "html.parser")
    has_password = soup.find("input", attrs={"type": "password"}) is not None
    return has_password or bool(LOGIN_URL_HINT.search(url))


def extract_entries(html: str) -> list[StockEntry] | None:
    """Entries from the first table with a Symbol column. None => no suitable table found.
    [] => table found but empty (or an explicit 'no holdings' message)."""
    soup = BeautifulSoup(html, "html.parser")
    for table in soup.find_all("table"):
        rows = [[c.get_text(" ", strip=True) for c in tr.find_all(["th", "td"])] for tr in table.find_all("tr")]
        rows = [r for r in rows if r]
        for i, r in enumerate(rows[:3]):
            if find_columns(r):
                return rows_to_entries(r, rows[i + 1:])
    return [] if EMPTY_HINT.search(soup.get_text(" ", strip=True)) else None


async def settle(page, timeout_ms: int = 20000) -> None:
    """StockTrak never goes network-idle (ticker/ads/TradingView socket/auto-refresh timers), so wait for the data table
    that its own AJAX fills in instead. A login page has no table: that is fine, the caller checks for it."""
    try:
        await page.wait_for_selector("table tr td", timeout=timeout_ms)
    except Exception:  # noqa: BLE001
        pass


PAGE_OF = re.compile(r"Page\s+\d+\s+of\s+(\d+)", re.I)
# Endpoint seen in the real dashboard's own JavaScript (scan 2026-11-15). Parameter defaults are UNVERIFIED: failures are non-fatal.
POSITIONS_API = "/account/openpositionsbysecuritytypeV2"


def total_pages(html: str) -> int:
    """Highest 'Page x of N' shown on a page (1 when there is no pager)."""
    return max([int(n) for n in PAGE_OF.findall(BeautifulSoup(html, "html.parser").get_text(" ", strip=True))] or [1])


async def get_json(page, path: str, params: dict):
    """Same-origin GET through the logged-in page (keeps its cookies; no credentials ever touch Python)."""
    return await page.evaluate(
        """async ([p, q]) => { const u = new URL(p, location.origin);
             for (const [k, v] of Object.entries(q)) u.searchParams.set(k, v);
             const r = await fetch(u, {credentials: 'same-origin', headers: {'X-Requested-With': 'XMLHttpRequest'}});
             if (!r.ok) throw new Error('HTTP ' + r.status); return await r.json(); }""", [path, params])


async def fetch_all_positions(page, first: list[StockEntry], pages_seen: int) -> tuple[list[StockEntry], list[str]]:
    """The dashboard shows 5 positions per page. Ask the app's own JSON endpoint for every page and merge by ticker."""
    got = {e.ticker: e for e in first}
    try:
        for idx in range(1, pages_seen + 1):
            res = await get_json(page, POSITIONS_API, {"securityType": "Equities", "pageIndex": idx, "pageSize": 100,
                                                       "sortField": "Symbol", "sortDirection": "ASC", "isDashboardWidget": "true"})
            html = res.get("Html") or ""
            if "<table" not in html.lower():  # rows without a table wrapper: give the parser its header back
                html = "<table>" + html + "</table>"
            for e in extract_entries(html) or []:
                got.setdefault(e.ticker, e)
            if not res.get("ShowNext", idx < pages_seen) or idx >= int(res.get("TotalPages") or pages_seen):
                break
    except Exception as e:  # noqa: BLE001
        return list(got.values()), [f"positions are paginated ({pages_seen} pages) and the API fallback failed ({type(e).__name__}): "
                                    f"only {len(got)} position(s) were read - holdings are INCOMPLETE"]
    return list(got.values()), ([] if len(got) > len(first) or pages_seen <= 1 else
                                [f"positions page says {pages_seen} pages but no extra rows were found by the API fallback"])


class BrowserAdapter:
    def __init__(self, cfg):
        self.cfg = cfg
        self.page_issues: list[str] = []

    async def _load(self, page, url: str, what: str) -> list[StockEntry]:
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=45000)
            await settle(page)
            html = await page.content()
            current = page.url
        except Exception as e:  # noqa: BLE001
            raise AdapterError(f"Could not load the {what} page ({type(e).__name__})") from e
        if looks_like_login(current, html):
            raise AuthRequired("StockTrak session expired or not logged in. Run: python bot.py --stocktrak-login")
        entries = extract_entries(html)
        if entries is None:
            raise AdapterError(f"Could not find a table with a Symbol column on the {what} page; "
                               "the page layout may differ from what the parser expects (see README).")
        pages = total_pages(html)
        if entries and pages > 1:  # real StockTrak pages show 5 rows per page: reading only page 1 silently drops holdings
            entries, extra = await fetch_all_positions(page, entries, pages)
            self.page_issues += extra
        return entries

    async def _load_transactions(self, page, url: str):
        """Transaction-history page -> TxnParse. Non-auth problems are returned as issues by the caller."""
        from stocktrak.transactions import TxnParseError, parse_html

        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=45000)
            await settle(page)
            html, current = await page.content(), page.url
        except Exception as e:  # noqa: BLE001
            raise AdapterError(f"Could not load the transactions page ({type(e).__name__})") from e
        if looks_like_login(current, html):
            raise AuthRequired("StockTrak session expired or not logged in. Run: python bot.py --stocktrak-login")
        try:
            pages = total_pages(html)
            if pages > 1:  # 30 rows per page: page 1 alone is only the newest slice of the history
                parsed = await self._all_transaction_pages(page, html, pages)
            else:
                parsed = parse_html(html, "browser", self.cfg.stocktrak_timezone)
        except TxnParseError as e:
            raise AdapterError(f"transactions page: {e}") from e
        if parsed is None:
            raise AdapterError("no transaction table found on the transactions page (layout differs: run "
                               "python bot.py --inspect-stocktrak, or use transactions.csv)")
        return parsed

    async def _all_transaction_pages(self, page, html: str, pages: int):
        """Page 1 came with the HTML; pages 2..N come from the app's own /account/gettransactions JSON (UNVERIFIED parameters)."""
        from stocktrak.transactions import parse_html, parse_rows, table_rows

        first = table_rows(html)
        if first is None:
            return None
        header, rows = first
        try:
            ctl = await page.evaluate("""() => ({from: (document.querySelector('#date-from')||{}).value || '',
                  to: (document.querySelector('#date-to')||{}).value || '',
                  account: (document.querySelector('.accounts-ddl')||{}).value || '',
                  type: (document.querySelector('#ddlTransactionHistory')||{}).value || ''})""")
            for idx in range(2, pages + 1):
                res = await get_json(page, "/account/gettransactions", {
                    "pageIndex": idx, "pageSize": 30, "startDate": ctl["from"], "endDate": ctl["to"], "sortField": "CreateDate",
                    "sortDirection": "DESC", "accountID": ctl["account"], "transactionType": ctl["type"], "v2": "true"})
                got = table_rows(res.get("Html") or "")
                if got is None:
                    raise ValueError(f"page {idx} had no transaction rows")
                rows += [r for r in got[1] if r != header]
        except Exception as e:  # noqa: BLE001
            out = parse_rows(header, rows, "browser", self.cfg.stocktrak_timezone)
            out.issues.append(f"transaction history has {pages} pages but only page 1 could be read ({type(e).__name__}): "
                              "older trades are MISSING, so entry prices/cost basis may be wrong")
            return out
        return parse_rows(header, rows, "browser", self.cfg.stocktrak_timezone)

    async def fetch(self) -> ImportResult:
        c = self.cfg
        if not (c.stocktrak_portfolio_url or c.stocktrak_watchlist_url or c.stocktrak_transactions_url):
            raise AdapterError("Set STOCKTRAK_PORTFOLIO_URL / STOCKTRAK_WATCHLIST_URL / STOCKTRAK_TRANSACTIONS_URL.")
        from playwright.async_api import async_playwright

        from stocktrak.ledger import entries_from_ledgers, reconstruct

        issues: list[str] = []
        txns = None
        async with async_playwright() as p:
            ctx = await p.chromium.launch_persistent_context(str(c.stocktrak_profile_dir), headless=c.stocktrak_headless)
            try:
                page = ctx.pages[0] if ctx.pages else await ctx.new_page()
                holdings = await self._load(page, c.stocktrak_portfolio_url, "portfolio") if c.stocktrak_portfolio_url else None
                watch = await self._load(page, c.stocktrak_watchlist_url, "watchlist") if c.stocktrak_watchlist_url else []
                if c.stocktrak_transactions_url:
                    try:
                        parsed = await self._load_transactions(page, c.stocktrak_transactions_url)
                        txns = parsed.rows
                        issues += parsed.issues
                        if parsed.ignored_other:
                            issues.append(f"{parsed.ignored_other} non-trade rows ignored")
                    except AuthRequired:
                        raise
                    except AdapterError as e:  # holdings still usable; stored history is kept
                        issues.append(str(e))
            finally:
                await ctx.close()
        issues += self.page_issues
        self.page_issues = []
        known = holdings is not None
        if holdings is None:
            holdings = entries_from_ledgers(reconstruct(txns or [], "average"), True) if txns else []
        return ImportResult(holdings, watch, source="browser", transactions=txns, holdings_known=known, issues=issues)


async def inspect_pages(cfg) -> None:
    """Print the table structure (headers + row counts, NOT row contents) of each configured page and save the HTML
    under data/stocktrak_pages/ so the parser can be adapted to the real layout."""
    from pathlib import Path

    from playwright.async_api import async_playwright

    pages = [("portfolio", cfg.stocktrak_portfolio_url), ("watchlist", cfg.stocktrak_watchlist_url),
             ("transactions", cfg.stocktrak_transactions_url), ("ranking", cfg.competition.ranking_url)]
    out = Path("data/stocktrak_pages")
    out.mkdir(parents=True, exist_ok=True)
    async with async_playwright() as p:
        ctx = await p.chromium.launch_persistent_context(str(cfg.stocktrak_profile_dir), headless=cfg.stocktrak_headless)
        try:
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()
            for name, url in pages:
                if not url:
                    continue
                print(f"== {name}: {url.split('?')[0]}")
                try:
                    await page.goto(url, wait_until="domcontentloaded", timeout=45000)
                    html = await page.content()
                except Exception as e:  # noqa: BLE001
                    print(f"   could not load ({type(e).__name__})")
                    continue
                (out / f"{name}.html").write_text(html, encoding="utf-8")
                print(f"   login page: {looks_like_login(page.url, html)} | saved {len(html)} chars to {out / (name + '.html')}")
                from bs4 import BeautifulSoup
                tables = BeautifulSoup(html, "html.parser").find_all("table")
                print(f"   tables found: {len(tables)}")
                for i, t in enumerate(tables[:6]):
                    rows = [[c.get_text(' ', strip=True) for c in tr.find_all(['th', 'td'])] for tr in t.find_all('tr')]
                    rows = [r for r in rows if r]
                    print(f"   table {i}: {len(rows)} rows, header: {rows[0] if rows else []}")
        finally:
            await ctx.close()


async def interactive_login(cfg) -> None:
    """Open a visible browser on the persistent profile so YOU can log in (incl. MFA/CAPTCHA)."""
    import asyncio

    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        ctx = await p.chromium.launch_persistent_context(str(cfg.stocktrak_profile_dir), headless=False)
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        await page.goto("https://www.stocktrak.com/", timeout=60000)
        print("Log in to StockTrak in the opened browser window (complete any MFA/CAPTCHA yourself).")
        print("When you can see your account, come back here and press Enter.")
        await asyncio.to_thread(input)
        await ctx.close()


def build_adapter(cfg):
    from stocktrak.csv_import import CsvAdapter

    mode = cfg.stocktrak_mode
    if mode == "csv":
        return CsvAdapter(cfg.csv_dir, cfg.stocktrak_timezone, cfg.risk.cost_method, cfg.risk.include_fees)
    if mode == "browser" or (cfg.stocktrak_portfolio_url or cfg.stocktrak_watchlist_url or cfg.stocktrak_transactions_url):
        return BrowserAdapter(cfg)
    return CsvAdapter(cfg.csv_dir, cfg.stocktrak_timezone, cfg.risk.cost_method, cfg.risk.include_fees)
