"""Simple exporter: download the files the bot needs from your logged-in StockTrak session and validate them with the project's own parsers.

  python -m stocktrak export                      # transactions + ranking
  python -m stocktrak export transactions         # only the transaction history -> data/import/transactions.csv
  python -m stocktrak export ranking --import     # also store the ranking snapshot in the database

Optional data/stocktrak_export.json pins the exact clicks per page once `python -m stocktrak scan` has shown the real controls:
  {"transactions": {"url": "https://app.stocktrak.com/account/transactionhistory", "steps": ["text=Export", "text=Excel"]},
   "ranking": {"steps": ["css=#exportButton"]}}
(each step is a Playwright selector; the last one must trigger the download).
"""
from __future__ import annotations

import csv
import json
import shutil
from pathlib import Path

from stocktrak.base import AuthRequired

DEFAULT_URLS = {"transactions": "https://app.stocktrak.com/account/transactionhistory", "ranking": "https://app.stocktrak.com/account/ranking",
                "portfolio": "https://app.stocktrak.com/dashboard/standard"}


def load_overrides(path: Path) -> dict:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def target_url(cfg, name: str, overrides: dict) -> str:
    if overrides.get(name, {}).get("url"):
        return overrides[name]["url"]
    return {"transactions": cfg.stocktrak_transactions_url, "ranking": cfg.competition.ranking_url, "portfolio": cfg.stocktrak_portfolio_url}[name] or DEFAULT_URLS[name]


def finish_transactions(cfg, downloaded: Path, out=print) -> Path:
    """Validate with the real parser and publish as data/import/transactions.csv (xlsx is converted)."""
    from stocktrak.transactions import parse_csv, parse_xlsx, xlsx_rows

    dest = Path(cfg.csv_dir) / "transactions.csv"
    dest.parent.mkdir(parents=True, exist_ok=True)
    if downloaded.suffix.lower() in (".xlsx", ".xlsm"):
        parsed = parse_xlsx(downloaded, "xlsx", cfg.stocktrak_timezone)
        with dest.open("w", newline="", encoding="utf-8") as fh:
            csv.writer(fh).writerows(xlsx_rows(downloaded))
    else:
        parsed = parse_csv(downloaded.read_text(encoding="utf-8-sig"), "csv", cfg.stocktrak_timezone)
        shutil.copy2(downloaded, dest)
    if parsed.rows:
        out(f"  transactions: {len(parsed.rows)} trade rows, {parsed.rows[0]['executed_at']:%Y-%m-%d} to {parsed.rows[-1]['executed_at']:%Y-%m-%d}, {len(parsed.issues)} issue(s) -> {dest}")
    else:
        out(f"  transactions: the file parsed but contains no trades -> {dest}")
    return dest


async def export_targets(cfg, names: list[str], do_import: bool = False, headed: bool = False, out=print) -> dict[str, object]:
    from playwright.async_api import async_playwright

    from competition import ranking as rk
    from competition.collect import download_from_page

    results: dict[str, object] = {}
    overrides = load_overrides(Path(cfg.db_path).parent / "stocktrak_export.json")
    root = Path(cfg.db_path).parent
    async with async_playwright() as p:
        ctx = await p.chromium.launch_persistent_context(str(cfg.stocktrak_profile_dir), headless=not headed and cfg.stocktrak_headless, accept_downloads=True)
        try:
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()
            for name in names:
                out(f"Exporting {name} ...")
                try:
                    path = await download_from_page(page, target_url(cfg, name, overrides), root / "stocktrak_exports", name, overrides.get(name, {}).get("steps"))
                    out(f"  downloaded {path.name}")
                    if name == "transactions":
                        finish_transactions(cfg, path, out)
                    elif name == "ranking":
                        parsed, _ = rk.parse_file(path)
                        us = [r for r in parsed.records if r["username"].strip().lower() == cfg.competition.us_name.lower()]
                        out(f"  ranking: {len(parsed.records)} rows; columns {list(parsed.columns.values())}; {cfg.competition.us_name}: {'found' if us else 'NOT FOUND'}")
                    results[name] = path
                    if do_import:
                        from competition.cli import import_ranking, import_transactions
                        from database import Database
                        db = Database(cfg.db_path)
                        if name == "transactions":
                            import_transactions(db, cfg, Path(cfg.csv_dir) / "transactions.csv", lambda m: out("  " + m))
                        elif name == "ranking":
                            import_ranking(db, cfg, path, None, lambda m: out("  " + m))
                except AuthRequired as e:
                    out(f"  {e}")
                    results[name] = e
                    break  # every later page would fail the same way
                except Exception as e:  # noqa: BLE001
                    out(f"  FAILED: {type(e).__name__}: {e}")
                    results[name] = e
        finally:
            await ctx.close()
    return results
